import logging
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.api.shared import (
    create_record,
    envelope,
    get_record,
    iso,
    list_records,
    notify_user,
    public_photo_url,
    update_record,
    user_can_finance,
)
from app.core.config import settings
from app.db.session import SessionLocal, get_db
from app.models.resource import Resource
from app.models.user import User
from app.services.anonymity import (
    is_record_owner,
    public_content_payload,
    resolve_anonymous_owner,
)
from app.services.email import send_email
from app.services.events import normalize_event_payload
from app.services.notice_schedule import _parse_publish_at, is_notice_visible
from app.services.organization import (
    DEPARTMENT_ALIASES,
    build_user_member_id_map,
    find_directory_member,
    find_explicit_users_for_member,
    get_public_user_id,
    get_user_by_public_id,
    get_user_proposal_scopes,
    is_admin_account,
    normalize_department_name,
    removed_organization_member_ids,
    validate_department_name,
)
from app.services.security import hash_password

router = APIRouter()
UPLOAD_DIR = Path(__file__).resolve().parents[2] / "uploads"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ASSIGNABLE_ROLES = {"Admin", "Leader", "FA", "Member", "PM", "Founder"}
logger = logging.getLogger(__name__)


class SignupRejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class SignupApproveRequest(BaseModel):
    member_id: str | None = Field(default=None, alias="memberId")
    temporary_password: str | None = Field(default=None, alias="temporaryPassword")

    model_config = ConfigDict(populate_by_name=True)


class UserRolesPatch(BaseModel):
    roles: list[str] = Field(min_length=1, max_length=1)


class AdminUserPatch(BaseModel):
    active: bool | None = None
    dept: str | None = Field(default=None, max_length=100)
    member_id: str | None = Field(default=None, alias="memberId")

    model_config = ConfigDict(populate_by_name=True)


class AdminUserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    dept: str | None = Field(default=None, max_length=100)
    roles: list[str] = Field(min_length=1, max_length=1)


class AdminPostPinPatch(BaseModel):
    pinned: bool


def _is_admin(user: User) -> bool:
    return "admin" in {str(role).strip().casefold() for role in (user.roles or [])}


def _user_departments(db: Session, user: User) -> set[str]:
    departments: set[str] = set()
    direct = normalize_department_name(user.department)
    if direct:
        departments.add(direct)
    profile = db.scalar(
        select(Resource).where(
            Resource.resource_type == "profile", Resource.owner_id == user.id
        )
    )
    if profile and profile.payload:
        profile_dept = normalize_department_name(profile.payload.get("dept"))
        if profile_dept:
            departments.add(profile_dept)
    return departments


def _department_query_values(canonical_dept: str) -> set[str]:
    values = {canonical_dept}
    for alias, target in DEPARTMENT_ALIASES.items():
        if target == canonical_dept:
            values.add(alias)
            values.add(alias.upper())
            values.add(alias.title())
    return values


def _send_signup_approved_email(email: str, name: str) -> None:
    try:
        send_email(
            to_email=email,
            subject="TeamSpace 계정 요청 승인 안내",
            text_body=(
                f"{name}님, TeamSpace 계정 요청이 승인되었습니다.\n"
                f"로그인: {settings.frontend_base_url}/inhouse/login"
            ),
        )
    except Exception:
        logger.exception("Could not send account approval email to %s", email)


def _upload_reference_ids(value: Any) -> set[str]:
    if isinstance(value, (list, tuple)):
        return (
            set().union(*(_upload_reference_ids(item) for item in value))
            if value
            else set()
        )
    if isinstance(value, dict):
        result = set()
        for key in ("id", "uploadId", "fileId", "url", "downloadUrl"):
            if key in value:
                result.update(_upload_reference_ids(value[key]))
        return result
    text = str(value or "")
    if "/uploads/" in text:
        text = text.split("/uploads/", 1)[1].split("?", 1)[0].split("/", 1)[0]
    return {text} if text.isdigit() else set()


def _can_download_upload(db: Session, upload: Resource, user: User) -> bool:
    if is_record_owner(upload, user):
        return True
    user_depts = _user_departments(db, user)
    for record in db.scalars(
        select(Resource).where(
            Resource.resource_type.in_(
                {
                    "post",
                    "approval",
                    "doc",
                    "notice",
                    "event",
                    "inquiry",
                    "finance_contract",
                    "payout_request",
                }
            )
        )
    ):
        data = record.payload or {}
        refs = _upload_reference_ids(
            [
                data.get("files", []),
                data.get("paidFiles", []),
                data.get("attachments", []),
                data.get("fileId"),
                data.get("contractFile"),
            ]
        )
        if str(upload.id) not in refs:
            continue
        if record.resource_type == "post":
            if data.get("status", "published") == "published":
                return True
        elif record.resource_type == "approval":
            if record.owner_id == user.id or any(
                str(step.get("userId")) == str(user.id) for step in data.get("line", [])
            ):
                return True
        elif record.resource_type == "doc":
            if (
                str(data.get("type", "")).upper() != "FINANCE"
                and str(data.get("category", "")).upper() != "FINANCE"
            ) or user_can_finance(user):
                return True
        elif record.resource_type == "notice":
            return is_notice_visible(data)
        elif record.resource_type == "event":
            return True
        elif record.resource_type == "inquiry":
            target_dept = normalize_department_name(data.get("dept"))
            if (
                is_record_owner(record, user)
                or _is_admin(user)
                or (target_dept and target_dept in user_depts)
            ):
                return True
        elif record.resource_type == "finance_contract" and user_can_finance(user):
            return True
        elif record.resource_type == "payout_request":
            roles = {str(role).strip().casefold() for role in user.roles or []}
            if roles.intersection({"fa", "admin", "founder"}):
                return True
    return False


def require_admin(user: User) -> None:
    if not _is_admin(user):
        raise HTTPException(403, "관리자 권한이 필요합니다.")


def _validated_roles(roles: list[str]) -> list[str]:
    normalized = list(dict.fromkeys(str(role).strip() for role in roles))
    if not normalized or any(role not in ASSIGNABLE_ROLES for role in normalized):
        raise HTTPException(
            422,
            "역할은 Admin, Leader, FA, Founder, Member, PM 중에서 선택해주세요.",
        )
    return normalized


def _validated_single_role(roles: list[str]) -> list[str]:
    normalized = _validated_roles(roles)
    if len(normalized) != 1:
        raise HTTPException(422, "역할은 한 개만 지정해주세요.")
    if normalized[0] == "FA":
        raise HTTPException(422, "FA 권한은 재정 권한 API에서 설정해주세요.")
    return normalized


def require_notice_writer(user: User) -> None:
    if not set(user.roles or []).intersection({"Admin", "FA", "Leader"}):
        raise HTTPException(403, "공지 작성 권한이 필요합니다.")


def _notice_author_role(user: User) -> str:
    roles = user.roles or []
    return next(
        (role for role in ("Admin", "FA", "Leader") if role in roles),
        roles[0] if roles else "Member",
    )


def require_inquiry_access(db: Session, user: User, inquiry: Resource) -> None:
    if _is_admin(user):
        return
    target_dept = normalize_department_name(inquiry.payload.get("dept"))
    if not target_dept or target_dept not in _user_departments(db, user):
        raise HTTPException(403, "해당 부서 문의를 처리할 권한이 없습니다.")


def require_proposal_access(db: Session, user: User, proposal: Resource) -> None:
    if _is_admin(user):
        return
    target_dept = normalize_department_name(proposal.payload.get("dept"))
    allowed_targets = _user_departments(db, user) | get_user_proposal_scopes(db, user)
    if not target_dept or target_dept not in allowed_targets:
        raise HTTPException(403, "제안을 처리할 담당 부서 권한이 없습니다.")


def _announce_all_users(
    kind: str,
    title: str,
    href: str,
    message: str | None = None,
    notification_type: str | None = None,
    effective_at: str | datetime | None = None,
) -> None:
    with SessionLocal() as db:
        user_ids = list(db.scalars(select(User.id)))
        for user_id in user_ids:
            try:
                notify_user(
                    db,
                    user_id,
                    kind,
                    title,
                    href,
                    message=message,
                    notification_type=notification_type,
                    effective_at=effective_at,
                )
            except Exception:
                logger.exception(
                    "Could not notify user %s about an announcement", user_id
                )


def _announce(
    background_tasks: BackgroundTasks,
    kind: str,
    title: str,
    href: str,
    enabled: bool = True,
    *,
    message: str | None = None,
    notification_type: str | None = None,
    effective_at: str | datetime | None = None,
) -> None:
    if enabled:
        background_tasks.add_task(
            _announce_all_users,
            kind,
            title,
            href,
            message,
            notification_type,
            effective_at,
        )


@router.patch("/admin/posts/{post_id}", summary="게시글 상단 고정 및 해제")
def patch_admin_post_pin(
    post_id: str,
    payload: AdminPostPinPatch,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    post = get_record(db, "post", post_id)
    if post.payload.get("status", "published") in {"hidden", "deleted"}:
        raise HTTPException(409, "숨김 또는 삭제 처리된 게시글은 고정할 수 없습니다.")
    post.payload = {**post.payload, "pinned": payload.pinned}
    db.commit()
    db.refresh(post)
    message = (
        "게시글을 상단에 고정했습니다."
        if payload.pinned
        else "게시글 상단 고정을 해제했습니다."
    )
    return envelope(
        {"id": str(post.id), "pinned": bool(post.payload.get("pinned", False))},
        message,
    )


@router.post("/admin/projects", status_code=201, summary="프로젝트 등록")
def create_project(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    if not payload.get("name"):
        raise HTTPException(400, "프로젝트 이름은 필수입니다.")
    pm_id = payload.get("pmId")
    if pm_id is None and payload.get("pm"):
        matches = list(db.scalars(select(User).where(User.name == payload["pm"])))
        pm_id = matches[0].id if len(matches) == 1 else None
    if pm_id is not None and db.get(User, int(pm_id)) is None:
        raise HTTPException(422, "pmId에 해당하는 사용자가 없습니다.")
    slug = payload.get("slug")
    if slug and db.scalar(
        select(Resource.id).where(
            Resource.resource_type == "project",
            Resource.payload["slug"].as_string() == slug,
        )
    ):
        raise HTTPException(409, "이미 사용 중인 프로젝트 slug입니다.")
    data = {
        "memberIds": [],
        "members": [],
        "openings": [],
        "progress": 0,
        "status": "진행 중",
        **payload,
        "pmId": int(pm_id) if pm_id is not None else None,
    }
    record = create_record(db, "project", data, user)
    return envelope(
        {"id": str(record.id), "slug": data.get("slug", str(record.id))},
        "프로젝트를 등록했습니다.",
        201,
    )


@router.patch("/admin/projects/{project_id}", summary="프로젝트 수정")
def patch_project(
    project_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    project = None
    try:
        project = db.scalar(
            select(Resource).where(
                Resource.resource_type == "project", Resource.id == int(project_id)
            )
        )
    except ValueError:
        pass
    if project is None:
        project = db.scalar(
            select(Resource).where(
                Resource.resource_type == "project",
                Resource.payload["slug"].as_string() == project_id,
            )
        )
    if project is None:
        raise HTTPException(404, "프로젝트를 찾을 수 없습니다.")
    updated = update_record(db, project, {**project.payload, **payload})
    return envelope(
        {"id": str(updated.id), **updated.payload}, "프로젝트를 수정했습니다."
    )


@router.post("/uploads", status_code=201, summary="10MB 이하 파일 업로드")
async def upload_file(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "파일은 10MB 이하만 업로드할 수 있습니다.")
    content_type = file.content_type or "application/octet-stream"
    if content_type == "image/jpeg" and not data.startswith(b"\xff\xd8\xff"):
        raise HTTPException(415, "JPG 파일 형식이 올바르지 않습니다.")
    if content_type == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(415, "PNG 파일 형식이 올바르지 않습니다.")
    suffix = Path(Path(file.filename or "file").name).suffix[:16]
    file_id = uuid.uuid4().hex
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = UPLOAD_DIR / f"{file_id}{suffix}"
    path.write_bytes(data)
    record = create_record(
        db,
        "upload",
        {
            "filename": Path(file.filename or "file").name,
            "path": str(path),
            "contentType": content_type,
            "size": len(data),
        },
        user,
    )
    return envelope(
        {
            "id": str(record.id),
            "url": f"/uploads/{record.id}",
            "filename": record.payload["filename"],
            "size": len(data),
        },
        "파일을 업로드했습니다.",
        201,
    )


@router.get("/uploads/{upload_id}", summary="업로드 파일 다운로드")
def download_file(
    upload_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = get_record(db, "upload", upload_id)
    if not _can_download_upload(db, record, user):
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    path = Path(record.payload["path"])
    if not path.is_file():
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    return FileResponse(
        path,
        filename=record.payload.get("filename", path.name),
        media_type=record.payload.get("contentType"),
    )


class NoticeCreate(BaseModel):
    kind: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=200)
    body: str = ""
    status: Literal["PUBLISHED", "SCHEDULED", "DRAFT"] = "PUBLISHED"
    publishAt: datetime | None = None
    sendPush: bool = True
    attachments: list[Any] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


def _notice_attachments(db: Session, values: list[Any], user: User) -> list[dict]:
    attachments = []
    seen_ids = set()
    for value in values:
        if isinstance(value, dict):
            upload_id = value.get("id", value.get("uploadId", value.get("fileId")))
            if upload_id is None:
                upload_id = value.get("url", "")
        else:
            upload_id = value
        upload_id = str(upload_id or "").split("/uploads/")[-1].split("?")[0]
        if not upload_id.isdigit():
            raise HTTPException(422, "공지 첨부 파일 ID가 올바르지 않습니다.")
        upload = get_record(db, "upload", upload_id)
        if not is_record_owner(upload, user):
            raise HTTPException(
                403, "본인이 업로드한 파일만 공지에 첨부할 수 있습니다."
            )
        if upload.id in seen_ids:
            continue
        if int(upload.payload.get("size", 0)) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "파일은 10MB 이하만 첨부할 수 있습니다.")
        attachments.append(
            {
                "id": str(upload.id),
                "url": f"/uploads/{upload.id}",
                "filename": upload.payload.get("filename", "file"),
                "size": int(upload.payload.get("size", 0)),
                "contentType": upload.payload.get("contentType", ""),
            }
        )
        seen_ids.add(upload.id)
    return attachments


@router.post("/admin/notices", status_code=201, summary="공지 작성")
def create_notice(
    payload: NoticeCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_notice_writer(user)
    if not payload.kind.strip() or not payload.title.strip():
        raise HTTPException(400, "공지 종류와 제목은 필수입니다.")
    if payload.status != "DRAFT" and not payload.body.strip():
        raise HTTPException(400, "공개 공지 내용은 필수입니다.")
    publish_at = payload.publishAt
    if payload.status == "SCHEDULED" and publish_at is None:
        raise HTTPException(422, "예약 공지는 publishAt을 입력해야 합니다.")
    if publish_at is not None:
        if publish_at.tzinfo is None or publish_at.utcoffset() is None:
            raise HTTPException(
                422, "publishAt에는 시간대가 포함된 ISO8601 시각이 필요합니다."
            )
        publish_at = publish_at.astimezone(timezone.utc)
    data = payload.model_dump()
    data["kind"] = payload.kind.strip()
    data["title"] = payload.title.strip()
    data["body"] = payload.body
    data["publishAt"] = publish_at.isoformat() if publish_at else None
    data["attachments"] = _notice_attachments(db, payload.attachments, user)
    for server_field in (
        "id",
        "audience",
        "author",
        "authorRole",
        "createdAt",
        "updatedAt",
        "publishedAt",
        "confirmed",
        "confirmedAt",
        "confirmedByMe",
        "total",
        "views",
        "announcementSent",
    ):
        data.pop(server_field, None)
    if payload.status == "PUBLISHED":
        data["publishedAt"] = iso(datetime.now(timezone.utc))
    data = {
        **data,
        "createdAt": iso(datetime.now().astimezone()),
        "author": user.name,
        "authorRole": _notice_author_role(user),
        "pinned": bool(data.get("pinned", False)),
        "mustRead": bool(data.get("mustRead", False)),
        "confirmed": 0,
        "total": db.query(User).count(),
    }
    record = create_record(db, "notice", data, user)
    if payload.status == "PUBLISHED" and payload.sendPush:
        _announce(
            background_tasks,
            "공지",
            f"새 공지: {payload.title}",
            f"/inhouse/community/notices/{record.id}",
        )
    return envelope(
        {"id": str(record.id), **record.payload}, "공지를 등록했습니다.", 201
    )


@router.patch("/admin/notices/{notice_id}", summary="공지 수정 및 고정")
def patch_notice(
    notice_id: str,
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_notice_writer(user)
    notice = get_record(db, "notice", notice_id)
    if "sendPush" in payload and not isinstance(payload["sendPush"], bool):
        raise HTTPException(422, "sendPush는 true 또는 false여야 합니다.")
    if "status" in payload and payload["status"] not in {
        "PUBLISHED",
        "SCHEDULED",
        "DRAFT",
    }:
        raise HTTPException(422, "공지 상태가 올바르지 않습니다.")
    changes = {
        key: value
        for key, value in payload.items()
        if key
        not in {
            "id",
            "audience",
            "author",
            "authorRole",
            "createdAt",
            "updatedAt",
            "publishedAt",
            "confirmed",
            "confirmedAt",
            "confirmedByMe",
            "total",
            "views",
            "announcementSent",
        }
    }
    if "attachments" in changes:
        if not isinstance(changes["attachments"], list):
            raise HTTPException(422, "attachments는 파일 ID 목록이어야 합니다.")
        changes["attachments"] = _notice_attachments(db, changes["attachments"], user)
    merged = {**notice.payload, **changes}
    merged.pop("audience", None)
    if merged.get("status", "PUBLISHED") == "SCHEDULED":
        publish_at = _parse_publish_at(merged.get("publishAt"))
        if publish_at is None:
            raise HTTPException(
                422, "예약 공지는 시간대가 포함된 publishAt이 필요합니다."
            )
        merged["publishAt"] = publish_at.isoformat()
    if (
        merged.get("status", "PUBLISHED") != "DRAFT"
        and not str(merged.get("body", "")).strip()
    ):
        raise HTTPException(422, "공개 공지 내용은 필수입니다.")
    if (
        merged.get("status", "PUBLISHED") == "PUBLISHED"
        and notice.payload.get("status") != "PUBLISHED"
    ):
        merged["publishedAt"] = iso(datetime.now(timezone.utc))
    updated = update_record(
        db,
        notice,
        {**merged, "updatedAt": iso(datetime.now().astimezone())},
    )
    if any(key in changes for key in ("title", "body", "pinned", "mustRead", "status")):
        _announce(
            background_tasks,
            "공지",
            f"공지 업데이트: {updated.payload.get('title', '')}",
            f"/inhouse/community/notices/{notice_id}",
            enabled=(
                updated.payload.get("status", "PUBLISHED") == "PUBLISHED"
                and updated.payload.get("sendPush", True) is not False
            ),
        )
    return envelope({"id": notice_id, **updated.payload}, "공지를 수정했습니다.")


@router.delete("/admin/notices/{notice_id}", summary="공지 삭제")
def delete_notice(
    notice_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    notice = get_record(db, "notice", notice_id)
    for confirmation in db.scalars(
        select(Resource).where(
            Resource.resource_type == "notice_confirmation",
            Resource.payload["noticeId"].as_string() == str(notice.id),
        )
    ):
        db.delete(confirmation)
    db.delete(notice)
    db.commit()
    return envelope({"id": notice_id, "deleted": True}, "공지를 삭제했습니다.")


@router.get("/admin/notices/{notice_id}/unconfirmed", summary="공지 미확인자")
def unconfirmed_notice(
    notice_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    get_record(db, "notice", notice_id)
    read_ids = {
        r.owner_id
        for r in db.scalars(
            select(Resource).where(
                Resource.resource_type == "notice_confirmation",
                Resource.payload["noticeId"].as_string() == notice_id,
            )
        )
    }
    people = [
        {"id": str(p.id), "name": p.name, "email": p.email}
        for p in db.scalars(select(User))
        if p.id not in read_ids
    ]
    return envelope({"items": people, "nextCursor": None})


@router.post("/admin/events", status_code=201, summary="일정 등록")
def create_event(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    if not str(payload.get("title", "")).strip():
        raise HTTPException(400, "일정 제목을 입력해주세요.")
    data = normalize_event_payload(payload)
    data["title"] = str(data["title"]).strip()
    data["history"] = [
        {
            "action": "created",
            "who": user.name,
            "at": iso(datetime.now().astimezone()),
        }
    ]
    data["rsvpByUser"] = {}
    record = create_record(db, "event", data, user)
    _announce(
        background_tasks,
        "일정",
        f"새 일정: {data['title']}",
        "/inhouse/my/calendar",
    )
    return envelope({"id": str(record.id)}, "일정을 등록했습니다.", 201)


@router.patch("/admin/events/{event_id}", summary="일정 수정")
def patch_event(
    event_id: str,
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    event = get_record(db, "event", event_id)
    previous = dict(event.payload)
    changes = {
        key: value
        for key, value in payload.items()
        if key not in {"history", "rsvpByUser", "id", "createdAt", "updatedAt"}
    }
    normalized = normalize_event_payload(changes, previous)
    if "title" in changes:
        normalized["title"] = str(normalized.get("title", "")).strip()
        if not normalized["title"]:
            raise HTTPException(422, "일정 제목을 입력해주세요.")
    changed_fields = {
        key: {"before": previous.get(key), "after": normalized.get(key)}
        for key in changes
        if previous.get(key) != normalized.get(key)
    }
    if changed_fields:
        existing_history = previous.get("history", [])
        history = list(existing_history) if isinstance(existing_history, list) else []
        history.append(
            {
                "action": "updated",
                "who": user.name,
                "at": iso(datetime.now().astimezone()),
                "changes": changed_fields,
            }
        )
        normalized["history"] = history
    updated = update_record(db, event, normalized)
    if changed_fields:
        _announce(
            background_tasks,
            "일정",
            f"일정이 변경됐어요: {updated.payload.get('title', previous.get('title', ''))}",
            "/inhouse/my/calendar",
        )
    return envelope({"id": event_id, **updated.payload}, "일정을 수정했습니다.")


@router.delete("/admin/events/{event_id}", summary="일정 삭제")
def delete_event(
    event_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    event = get_record(db, "event", event_id)
    for reminder in db.scalars(
        select(Resource).where(
            Resource.resource_type == "event_reminder",
            Resource.payload["eventId"].as_string() == str(event.id),
        )
    ):
        db.delete(reminder)
    db.delete(event)
    db.commit()
    return envelope({"id": event_id, "deleted": True}, "일정을 삭제했습니다.")


@router.post("/admin/docs", status_code=201, summary="문서 등록 또는 개정")
def create_or_revise_doc(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    slug = payload.get("slug")
    if not slug or not payload.get("title"):
        raise HTTPException(400, "문서 slug와 제목은 필수입니다.")
    existing = db.scalar(
        select(Resource).where(
            Resource.resource_type == "doc",
            Resource.payload["slug"].as_string() == slug,
        )
    )
    if existing is None:
        doc = create_record(
            db,
            "doc",
            {
                **payload,
                "owner": user.name,
                "date": payload.get("date", iso(datetime.now().astimezone())),
            },
            user,
        )
        create_record(
            db,
            "doc_revision",
            {
                "slug": slug,
                "version": payload.get("version", "v1.0"),
                "ver": payload.get("version", "v1.0"),
                "date": doc.payload.get("date"),
                "who": user.name,
                "note": payload.get("note", "최초 등록"),
                "document": doc.payload,
            },
            user,
        )
        return envelope({"slug": slug, "id": str(doc.id)}, "문서를 등록했습니다.", 201)
    old_version = existing.payload.get("version", "v1.0")
    old_doc = dict(existing.payload)
    version = payload.get("version") or _next_version(old_version)
    revision = create_record(
        db,
        "doc_revision",
        {
            "slug": slug,
            "version": old_version,
            "ver": old_version,
            "date": old_doc.get("date", iso(datetime.now().astimezone())),
            "who": user.name,
            "note": payload.get("note", "문서 개정"),
            "document": old_doc,
        },
        user,
    )
    effective_at = payload.get("effectiveAt", payload.get("effective"))
    revised = {
        **existing.payload,
        **payload,
        "version": version,
        "date": iso(datetime.now().astimezone()),
        "effective": effective_at,
        "effectiveAt": effective_at,
        "owner": user.name,
        "revised": True,
    }
    update_record(db, existing, revised)
    if payload.get("notify", True):
        document_type = str(revised.get("type", "")).upper()
        category = str(revised.get("category", ""))
        notification_type = (
            "RULE"
            if document_type in {"RULE", "REGULATION"}
            or "규정" in category
            or "규칙" in category
            else "DOCUMENT"
        )
        _announce(
            background_tasks,
            "규칙 (제도 변경)" if notification_type == "RULE" else "공지",
            f"문서가 개정됐어요: {revised['title']}",
            f"/inhouse/documents/{slug}",
            message=(
                f"{revised['title']} · 시행일 {effective_at}"
                if effective_at
                else f"문서가 개정됐어요: {revised['title']}"
            ),
            notification_type=notification_type,
            effective_at=effective_at,
        )
    return envelope(
        {"slug": slug, "version": version, "revisionId": str(revision.id)},
        "문서를 개정했습니다.",
    )


def _next_version(version: str) -> str:
    import re

    match = re.fullmatch(r"v(\d+)\.(\d+)", str(version))
    if not match:
        return "v1.1"
    return f"v{match.group(1)}.{int(match.group(2)) + 1}"


@router.get("/admin/inquiries", summary="관리자 문의 목록")
def admin_inquiries(
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    is_admin = _is_admin(user)
    user_depts = _user_departments(db, user)
    if not is_admin and not user_depts:
        raise HTTPException(403, "관리자 또는 담당 부서 권한이 필요합니다.")
    stmt = select(Resource).where(Resource.resource_type == "inquiry")
    if not is_admin:
        allowed_dept_values = set().union(
            *(_department_query_values(dept) for dept in user_depts)
        )
        stmt = stmt.where(Resource.payload["dept"].as_string().in_(allowed_dept_values))
    if status:
        stmt = stmt.where(Resource.payload["status"].as_string() == status)
    if cursor:
        try:
            stmt = stmt.where(Resource.id < int(cursor))
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
    records = list(db.scalars(stmt.order_by(Resource.id.desc()).limit(limit + 1)))
    page = records[:limit]
    return envelope(
        {
            "items": [
                {"id": str(record.id), **public_content_payload(record.payload)}
                for record in page
            ],
            "nextCursor": str(page[-1].id) if len(records) > limit and page else None,
        }
    )


@router.post("/admin/inquiries/{inquiry_id}/answer", summary="문의 답변 작성")
def answer_inquiry(
    inquiry_id: str,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    inquiry = get_record(db, "inquiry", inquiry_id)
    require_inquiry_access(db, user, inquiry)
    text = payload.get("text", "").strip()
    if not text:
        raise HTTPException(400, "답변을 입력해주세요.")
    answer = {
        "who": user.name,
        "whoId": str(user.id),
        "at": iso(datetime.now().astimezone()),
        "text": text,
    }
    data = {
        **inquiry.payload,
        "status": "답변 완료",
        "answer": answer,
        "steps": [*inquiry.payload.get("steps", [])[:2], answer["at"]],
    }
    update_record(db, inquiry, data)
    recipient = (
        db.get(User, inquiry.owner_id)
        if inquiry.owner_id
        else resolve_anonymous_owner(db, inquiry.payload.get("anonymousOwnerKey"))
    )
    notify_user(
        db,
        recipient.id if recipient else None,
        "내 업무",
        "문의에 답변이 등록됐어요.",
        f"/inhouse/community/inquiry?id={inquiry.id}",
        message=f"문의 답변 · {text}",
        notification_type="INQUIRY_ANSWER",
    )
    return envelope(
        {"id": inquiry_id, "status": "답변 완료", "answer": answer},
        "답변을 등록했습니다.",
    )


@router.patch("/admin/inquiries/{inquiry_id}", summary="문의 상태 변경")
def patch_inquiry(
    inquiry_id: str,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    inquiry = get_record(db, "inquiry", inquiry_id)
    require_inquiry_access(db, user, inquiry)
    state = payload.get("status")
    if state not in {"접수", "검토 중", "답변 완료", "해결됨"}:
        raise HTTPException(422, "문의 상태가 올바르지 않습니다.")
    data = {**inquiry.payload, "status": state}
    update_record(db, inquiry, data)
    recipient = (
        db.get(User, inquiry.owner_id)
        if inquiry.owner_id
        else resolve_anonymous_owner(db, inquiry.payload.get("anonymousOwnerKey"))
    )
    if recipient:
        notify_user(
            db,
            recipient.id,
            "내 업무",
            f"문의 처리 상태가 변경됐어요: {state}",
            f"/inhouse/community/inquiry?id={inquiry_id}",
        )
    return envelope({"id": inquiry_id, "status": state}, "문의 상태를 변경했습니다.")


@router.get("/admin/reports", summary="신고 목록")
def get_reports(
    status: str | None = "PENDING",
    cursor: str | None = None,
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    stmt = select(Resource).where(Resource.resource_type == "report")
    if status:
        stmt = stmt.where(Resource.payload["status"].as_string() == status)
    if cursor:
        try:
            stmt = stmt.where(Resource.id < int(cursor))
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
    records = list(db.scalars(stmt.order_by(Resource.id.desc()).limit(limit + 1)))
    page = records[:limit]
    return envelope(
        {
            "items": [{"id": str(record.id), **record.payload} for record in page],
            "nextCursor": str(page[-1].id) if len(records) > limit and page else None,
        }
    )


@router.post("/admin/reports/{report_id}/decision", summary="신고 처리")
def decide_report(
    report_id: str,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    report = get_record(db, "report", report_id)
    decision = payload.get("decision")
    if decision not in {"숨김", "삭제", "반려"}:
        raise HTTPException(422, "처리 결과는 숨김, 삭제, 반려 중 하나여야 합니다.")
    post = get_record(db, "post", report.payload["postId"])
    if decision in {"숨김", "삭제"}:
        post.payload = {
            **post.payload,
            "status": "hidden" if decision == "숨김" else "deleted",
        }
    update_record(
        db,
        report,
        {
            **report.payload,
            "status": decision,
            "handledBy": user.name,
            "handledAt": iso(datetime.now().astimezone()),
            "note": payload.get("note", ""),
        },
    )
    db.commit()
    return envelope({"id": report_id, "status": decision}, "신고를 처리했습니다.")


@router.get("/admin/proposals", summary="관리자 운영 제안 목록")
def admin_proposals(
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    is_admin = _is_admin(user)
    user_targets = _user_departments(db, user) | get_user_proposal_scopes(db, user)
    if not is_admin and not user_targets:
        raise HTTPException(403, "관리자 또는 담당 부서 권한이 필요합니다.")
    stmt = select(Resource).where(Resource.resource_type == "proposal")
    if not is_admin:
        allowed_dept_values = set().union(
            *(_department_query_values(dept) for dept in user_targets)
        )
        stmt = stmt.where(Resource.payload["dept"].as_string().in_(allowed_dept_values))
    if status and status not in {"전체", "all"}:
        status_expr = func.coalesce(Resource.payload["status"].as_string(), "접수")
        stmt = stmt.where(status_expr == status)
    if cursor:
        try:
            stmt = stmt.where(Resource.id < int(cursor))
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
    records = list(db.scalars(stmt.order_by(Resource.id.desc()).limit(limit + 1)))
    page = records[:limit]
    owner_ids = {
        record.owner_id
        for record in page
        if record.owner_id and not (record.payload or {}).get("anonymous")
    }
    member_id_map = build_user_member_id_map(db) if owner_ids else {}
    profiles = (
        {
            profile.owner_id: (profile.payload or {})
            for profile in db.scalars(
                select(Resource).where(
                    Resource.resource_type == "profile",
                    Resource.owner_id.in_(owner_ids),
                )
            )
        }
        if owner_ids
        else {}
    )
    items = []
    for record in page:
        data = public_content_payload(record.payload)
        if data.get("anonymous") or not record.owner_id:
            data["authorId"] = ""
            data["authorPhoto"] = ""
        else:
            public_id = member_id_map.get(record.owner_id, str(record.owner_id))
            raw_photo = profiles.get(record.owner_id, {}).get("photo")
            data["authorId"] = public_id
            data["authorPhoto"] = public_photo_url(raw_photo, public_id)
        items.append({"id": str(record.id), **data})
    return envelope(
        {
            "items": items,
            "nextCursor": str(page[-1].id) if len(records) > limit and page else None,
        }
    )


@router.patch(
    "/admin/proposals/{proposal_id}", summary="운영 제안 검토 상태 및 답변 수정"
)
def patch_proposal(
    proposal_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    proposal = get_record(db, "proposal", proposal_id)
    require_proposal_access(db, user, proposal)
    allowed_states = {"접수", "검토 중", "협업 중", "답변 완료", "반려"}
    status = payload.get("status", proposal.payload.get("status", "접수"))
    if status not in allowed_states:
        raise HTTPException(422, "운영 제안 상태가 올바르지 않습니다.")
    data = {**proposal.payload, "status": status}
    history = list(data.get("history", []))
    if status != proposal.payload.get("status"):
        history.append(
            {
                "status": status,
                "who": user.name,
                "at": iso(datetime.now().astimezone()),
                "note": payload.get("note", ""),
            }
        )
    data["history"] = history
    answer_text = payload.get("answer", payload.get("text"))
    answer_added = False
    if answer_text is not None:
        if not str(answer_text).strip():
            raise HTTPException(422, "공식 답변을 입력해주세요.")
        answer_added = True
        data["answer"] = {
            "who": user.name,
            "at": iso(datetime.now().astimezone()),
            "text": str(answer_text).strip(),
        }
        if status not in {"반려"}:
            data["status"] = "답변 완료"
            history.append(
                {
                    "status": "답변 완료",
                    "who": user.name,
                    "at": data["answer"]["at"],
                }
            )
    update_record(db, proposal, data)
    recipient = (
        db.get(User, proposal.owner_id)
        if proposal.owner_id
        else resolve_anonymous_owner(db, proposal.payload.get("anonymousOwnerKey"))
    )
    if recipient:
        proposal_title = data.get("title", "운영 제안")
        if answer_added:
            notify_user(
                db,
                recipient.id,
                "내 업무",
                "운영 제안에 공식 답변이 등록됐어요.",
                f"/inhouse/community/proposals/{proposal_id}",
                message=f"{proposal_title} · {data['answer']['text']}",
                notification_type="PROPOSAL_ANSWER",
            )
        else:
            notify_user(
                db,
                recipient.id,
                "내 업무",
                f"운영 제안 상태가 변경됐어요: {data['status']}",
                f"/inhouse/community/proposals/{proposal_id}",
                message=proposal_title,
                notification_type="PROPOSAL",
            )
    return envelope(
        {"id": proposal_id, "status": data["status"], "answer": data.get("answer")},
        "운영 제안을 갱신했습니다.",
    )


@router.get("/admin/finance/permissions", summary="재정 권한 조회")
def finance_permissions(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    require_admin(user)
    return envelope(
        {
            "items": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "email": p.email,
                    "roles": p.roles or [],
                    "canViewFinance": bool(
                        set(p.roles or []).intersection({"Admin", "FA", "Leader"})
                    ),
                }
                for p in db.scalars(select(User))
            ],
            "nextCursor": None,
        }
    )


@router.patch(
    "/admin/finance/permissions/{user_id}", summary="재정 열람 권한 부여·회수"
)
def change_finance_permission(
    user_id: int,
    payload: dict[str, bool],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    roles = list(target.roles or [])
    if payload.get("canViewFinance"):
        if not set(roles).intersection({"Leader", "Admin"}):
            roles = ["FA"]
        else:
            roles = roles[:1]
    else:
        roles = [role for role in roles if role != "FA"]
        if not roles:
            roles = ["Member"]
        else:
            roles = roles[:1]
    target.roles = roles
    db.commit()
    return envelope(
        {
            "id": str(target.id),
            "roles": target.roles,
            "canViewFinance": bool(set(roles).intersection({"FA", "Leader", "Admin"})),
        },
        "재정 권한을 갱신했습니다.",
    )


@router.get("/admin/signup-requests", summary="가입 요청 목록")
def signup_requests(
    cursor: str | None = None,
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    records, next_cursor = list_records(db, "signup_request", cursor, limit)
    items = []
    for record in records:
        data = dict(record.payload)
        data.pop("passwordHash", None)
        items.append({"id": str(record.id), **data})
    return envelope(
        {
            "items": items,
            "nextCursor": next_cursor,
        }
    )


@router.post("/admin/signup-requests/{request_id}/approve", summary="가입 요청 승인")
def approve_signup(
    request_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    payload: SignupApproveRequest | None = Body(default=None),
):
    require_admin(user)
    request = get_record(db, "signup_request", request_id)
    if request.payload.get("status") != "PENDING":
        raise HTTPException(409, "대기 중인 가입 요청만 승인할 수 있습니다.")
    email = request.payload.get("email", "")
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "이메일이 이미 등록되었습니다.")
    approval = payload or SignupApproveRequest()
    member_id = approval.member_id
    directory_member = find_directory_member(member_id) if member_id else None
    if member_id and directory_member is None:
        raise HTTPException(422, "조직도에서 해당 memberId를 찾을 수 없습니다.")
    if member_id and member_id in removed_organization_member_ids(db):
        raise HTTPException(409, "삭제된 조직도 구성원은 가입 승인에 연결할 수 없습니다.")
    if member_id and find_explicit_users_for_member(db, directory_member):
        raise HTTPException(409, "이미 계정이 연결된 조직도 멤버입니다.")

    password_hash = request.payload.get("passwordHash")
    temporary_password = approval.temporary_password or ""
    if temporary_password:
        if len(temporary_password) < 8:
            raise HTTPException(400, "초기 비밀번호는 8자 이상이어야 합니다.")
        password_hash = hash_password(temporary_password)
    if not password_hash:
        raise HTTPException(
            400, "가입 요청에 비밀번호가 없으므로 초기 비밀번호가 필요합니다."
        )

    normalized_dept = validate_department_name(request.payload.get("dept"))
    member = User(
        email=email,
        name=request.payload["name"],
        department=normalized_dept or None,
        password_hash=password_hash,
        roles=["Member"],
    )
    db.add(member)
    db.flush()
    if member_id:
        db.add(
            Resource(
                resource_type="profile",
                owner_id=member.id,
                payload={"organizationMemberId": member_id},
            )
        )
        assigned_member_id = member_id
    else:
        db.commit()
        db.refresh(member)
        member_map = build_user_member_id_map(db)
        assigned_member_id = member_map.get(member.id)

    request.payload = {
        **request.payload,
        "status": "APPROVED",
        "approvedBy": user.name,
        "userId": member.id,
        "memberId": assigned_member_id,
    }
    db.commit()
    notify_user(
        db,
        member.id,
        "내 업무",
        "인하우스 계정 요청이 승인되었습니다.",
        "/inhouse/login",
    )
    background_tasks.add_task(_send_signup_approved_email, member.email, member.name)
    return envelope(
        {
            "userId": str(member.id),
            "memberId": assigned_member_id,
            "status": "APPROVED",
        },
        "가입 요청을 승인했습니다.",
    )


@router.post("/admin/signup-requests/{request_id}/reject", summary="가입 요청 반려")
def reject_signup(
    request_id: str,
    payload: SignupRejectRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(422, "반려 사유를 입력해주세요.")
    request = get_record(db, "signup_request", request_id)
    if request.payload.get("status") != "PENDING":
        raise HTTPException(409, "대기 중인 가입 요청만 반려할 수 있습니다.")
    data = {
        **request.payload,
        "status": "REJECTED",
        "rejectionReason": reason,
        "rejectedBy": user.name,
        "rejectedAt": iso(datetime.now(timezone.utc)),
    }
    data.pop("passwordHash", None)
    update_record(db, request, data)
    return envelope(
        {"id": request_id, "status": "REJECTED"}, "가입 요청을 반려했습니다."
    )


@router.get("/admin/users", summary="관리자 전체 계정 목록")
def list_admin_users(
    q: str | None = None,
    active: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    users = list(db.scalars(select(User).order_by(User.id)))
    profiles = {
        profile.owner_id: (profile.payload or {})
        for profile in db.scalars(
            select(Resource).where(Resource.resource_type == "profile")
        )
    }
    member_id_map = build_user_member_id_map(db)

    items: list[dict[str, Any]] = []
    for account in users:
        if active is not None and account.active is not active:
            continue
        profile = profiles.get(account.id, {})
        explicit_member_id = profile.get("organizationMemberId")
        in_organization = bool(
            explicit_member_id and find_directory_member(str(explicit_member_id))
        )
        public_id = (
            str(account.id)
            if is_admin_account(account)
            else member_id_map.get(account.id, str(account.id))
        )
        dept = normalize_department_name(
            account.department or profile.get("dept") or ""
        )
        entry = {
            "id": public_id,
            "userId": str(account.id),
            "memberId": explicit_member_id or member_id_map.get(account.id),
            "name": account.name,
            "email": account.email,
            "dept": dept,
            "roles": account.roles or [],
            "active": account.active,
            "inOrganization": in_organization,
            "isAdmin": is_admin_account(account),
            "createdAt": iso(account.created_at),
        }
        if q:
            needle = q.strip().casefold()
            if not any(
                needle in str(entry.get(field) or "").casefold()
                for field in ("name", "email", "dept", "memberId")
            ):
                continue
        items.append(entry)

    if cursor:
        cursor_index = next(
            (idx for idx, item in enumerate(items) if item["userId"] == cursor),
            None,
        )
        if cursor_index is None:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.")
        items = items[cursor_index + 1 :]

    page = items[:limit]
    next_cursor = page[-1]["userId"] if len(items) > limit and page else None
    return envelope({"items": page, "nextCursor": next_cursor})


@router.patch("/admin/users/{user_id}/roles", summary="사용자 역할 변경")
def patch_user_roles(
    user_id: str,
    payload: UserRolesPatch,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    target = get_user_by_public_id(db, user_id)
    if target is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    roles = _validated_single_role(payload.roles)
    existing_admins = [
        candidate
        for candidate in db.scalars(select(User))
        if "admin" in {str(role).strip().casefold() for role in candidate.roles or []}
    ]
    target_is_admin = "admin" in {
        str(role).strip().casefold() for role in target.roles or []
    }
    if target_is_admin and "Admin" not in roles and len(existing_admins) <= 1:
        raise HTTPException(409, "마지막 관리자 역할은 해제할 수 없습니다.")
    target.roles = roles
    db.commit()
    return envelope({"id": user_id, "roles": target.roles})


@router.patch("/admin/users/{user_id}", summary="사용자 상태 및 부서 수정")
def patch_admin_user(
    user_id: str,
    payload: AdminUserPatch,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    target = get_user_by_public_id(db, user_id)
    if target is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "active, dept 또는 memberId 값을 입력해주세요.")
    profile_data = {}
    if "dept" in changes:
        dept = changes["dept"]
        if dept is not None:
            if not dept.strip():
                raise HTTPException(422, "부서명은 비워둘 수 없습니다.")
            target.department = validate_department_name(dept)
        else:
            target.department = None
        profile_data["dept"] = target.department or ""
    if "member_id" in changes:
        member_id = changes["member_id"]
        if member_id is not None:
            directory_member = find_directory_member(member_id)
            if directory_member is None:
                raise HTTPException(422, "조직도에서 해당 memberId를 찾을 수 없습니다.")
            if member_id in removed_organization_member_ids(db):
                raise HTTPException(409, "삭제된 조직도 구성원은 계정에 연결할 수 없습니다.")
            linked_users = find_explicit_users_for_member(db, directory_member)
            if linked_users and linked_users[0].id != target.id:
                raise HTTPException(409, "이미 다른 계정이 연결된 조직도 멤버입니다.")
            profile_data["organizationMemberId"] = member_id
        else:
            profile_data["organizationMemberId"] = None
    if "dept" in changes or "member_id" in changes:
        profile = db.scalar(
            select(Resource).where(
                Resource.resource_type == "profile", Resource.owner_id == target.id
            )
        )
        if profile:
            updated_profile = {**profile.payload}
            for key, value in profile_data.items():
                if key == "organizationMemberId" and value is None:
                    updated_profile.pop(key, None)
                else:
                    updated_profile[key] = value
            profile.payload = updated_profile
        elif profile_data:
            db.add(
                Resource(
                    resource_type="profile",
                    owner_id=target.id,
                    payload={
                        key: value
                        for key, value in profile_data.items()
                        if value is not None
                    },
                )
            )
    if "active" in changes:
        if changes["active"] is None:
            raise HTTPException(422, "active는 true 또는 false여야 합니다.")
        target.active = changes["active"]
    db.commit()
    return envelope(
        {
            "id": user_id,
            "active": target.active,
            "dept": target.department or "",
        }
    )


@router.post("/admin/users", status_code=201, summary="관리자 사용자 추가")
def create_admin_user(
    payload: AdminUserCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    email = str(payload.email).strip().casefold()
    if db.scalar(select(User.id).where(func.lower(User.email) == email)):
        raise HTTPException(409, "이미 등록된 이메일입니다.")
    roles = _validated_single_role(payload.roles)
    normalized_dept = (
        validate_department_name(payload.dept)
        if payload.dept and payload.dept.strip()
        else None
    )
    temporary_password = secrets.token_urlsafe(18)
    member = User(
        email=email,
        name=payload.name.strip(),
        department=normalized_dept,
        password_hash=hash_password(temporary_password),
        roles=roles,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return envelope(
        {
            "id": get_public_user_id(db, member),
            "name": member.name,
            "email": member.email,
            "dept": member.department,
            "roles": member.roles,
            "temporaryPassword": temporary_password,
        },
        "사용자를 추가했습니다. 임시 비밀번호는 이번 응답에서만 확인할 수 있습니다.",
        201,
    )


@router.delete("/admin/users/{user_id}", summary="관리자 사용자 삭제")
def delete_admin_user(
    user_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_admin(user)
    target = get_user_by_public_id(db, user_id)
    if target is None:
        directory_member = find_directory_member(user_id)
        if directory_member is None:
            raise HTTPException(404, "사용자를 찾을 수 없습니다.")
        linked_users = find_explicit_users_for_member(db, directory_member)
        if linked_users:
            raise HTTPException(
                409,
                "조직도 구성원에 연결된 계정이 있습니다. 먼저 해당 계정을 삭제해주세요.",
            )
        if user_id in removed_organization_member_ids(db):
            return envelope({"id": user_id, "deleted": True})

        db.add(
            Resource(
                resource_type="organization_member_removal",
                owner_id=user.id,
                payload={"memberId": user_id},
            )
        )
        for project in db.scalars(
            select(Resource).where(Resource.resource_type == "project")
        ):
            data = dict(project.payload or {})
            member_ids = data.get("memberIds")
            if isinstance(member_ids, list):
                data["memberIds"] = [
                    member_id
                    for member_id in member_ids
                    if str(member_id) != user_id
                ]
            project_members = data.get("members")
            if isinstance(project_members, list):
                data["members"] = [
                    member
                    for member in project_members
                    if not isinstance(member, dict)
                    or str(member.get("memberId", member.get("id", ""))) != user_id
                ]
            leader = data.get("leader")
            if isinstance(leader, dict) and str(leader.get("memberId")) == user_id:
                data["leader"] = None
            if data != project.payload:
                project.payload = data
        db.commit()
        return envelope({"id": user_id, "deleted": True})
    if target.id == user.id:
        raise HTTPException(409, "현재 로그인한 관리자 계정은 삭제할 수 없습니다.")
    target_is_admin = "admin" in {
        str(role).strip().casefold() for role in target.roles or []
    }
    if target_is_admin:
        admin_count = sum(
            1
            for candidate in db.scalars(select(User))
            if "admin"
            in {str(role).strip().casefold() for role in candidate.roles or []}
        )
        if admin_count <= 1:
            raise HTTPException(409, "마지막 관리자 계정은 삭제할 수 없습니다.")
    private_resource_types = {
        "profile",
        "notification",
        "notification_settings",
        "password_reset",
        "push_token",
        "push_subscription",
        "event_reminder",
    }
    for record in db.scalars(select(Resource).where(Resource.owner_id == target.id)):
        if record.resource_type in private_resource_types:
            db.delete(record)
        else:
            record.owner_id = None
    db.delete(target)
    db.commit()
    return envelope({"id": user_id, "deleted": True})
