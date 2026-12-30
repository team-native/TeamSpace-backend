import secrets
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.api.shared import (
    create_record,
    envelope,
    get_record,
    iso,
    notify_user,
    require_finance,
    update_record,
    user_can_finance,
)
from app.core.config import settings
from app.db.session import get_db
from app.models.bank import BankSyncRun
from app.models.resource import Resource
from app.models.user import User
from app.services.anonymity import is_record_owner
from app.services.finance_pools import allocate_to_pools, normalize_pools
from app.services.money import parse_money

router = APIRouter()


def _name(db: Session, user_id: int | None) -> str:
    user = db.get(User, user_id) if user_id else None
    return user.name if user else "알 수 없음"


def _approval_item(record: Resource, db: Session, viewer: User) -> dict[str, Any]:
    payload = record.payload
    result = {"id": str(record.id), **payload}
    result.setdefault("author", _name(db, record.owner_id))
    result.setdefault("authorId", str(record.owner_id or ""))
    result.setdefault("date", iso(record.created_at))
    result.setdefault("comments", [])
    result.setdefault("files", [])
    result.setdefault("line", [])
    result["received"] = any(
        int(step.get("userId", 0) or 0) == viewer.id
        and step.get("state") in {"now", "wait"}
        for step in result["line"]
    )
    # Keep internal workflow identifiers out of the public response.
    result.pop("approverIds", None)
    return result


def _is_fa(user: User) -> bool:
    return "fa" in {str(role).strip().casefold() for role in (user.roles or [])}


def _approvers(
    db: Session,
    kind: str,
    amount: int,
    author_id: int | None = None,
    project_id: int | None = None,
) -> list[User]:
    fa_users = [
        candidate
        for candidate in db.scalars(
            select(User).where(User.active.is_(True)).order_by(User.id)
        )
        if _is_fa(candidate)
    ]
    other_fa_users = [candidate for candidate in fa_users if candidate.id != author_id]
    return (other_fa_users or fa_users)[:1]


def _notify_approval(
    db: Session, record: Resource, user_id: int | None, title: str, action: bool = True
):
    approval_kind = record.payload.get("kind", record.payload.get("type", "결재"))
    amount = record.payload.get("amount")
    message = f"{approval_kind} · {amount}" if amount else str(approval_kind)
    notify_user(
        db,
        user_id,
        "내 업무",
        title,
        f"/inhouse/requests/{record.id}",
        action,
        message=message,
        notification_type="APPROVAL",
    )


def _file_reference_id(value: Any) -> str:
    if isinstance(value, dict):
        file_id = value.get("id", value.get("uploadId", value.get("fileId")))
        if not file_id:
            file_id = value.get("url") or value.get("downloadUrl")
    else:
        file_id = value
    return str(file_id or "").split("/uploads/")[-1].split("?")[0]


def _approval_files(
    db: Session,
    files: list[Any],
    user: User,
    allowed_upload_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    normalized = []
    for value in files:
        file_id = _file_reference_id(value)
        if not file_id or not str(file_id).isdigit():
            raise HTTPException(422, "결재 첨부 파일 ID가 올바르지 않습니다.")
        upload = get_record(db, "upload", str(file_id))
        if not is_record_owner(upload, user) and str(upload.id) not in (
            allowed_upload_ids or set()
        ):
            raise HTTPException(
                403, "본인 또는 연결된 결재에 첨부된 파일만 사용할 수 있습니다."
            )
        normalized.append(
            {
                "id": str(upload.id),
                "url": f"/uploads/{upload.id}",
                "filename": upload.payload.get("filename", "file"),
                "size": int(upload.payload.get("size", 0)),
                "contentType": upload.payload.get("contentType", ""),
            }
        )
    return normalized


@router.get("/approvals", summary="결재 목록")
def get_approvals(
    box: str = "mine",
    status_filter: str | None = Query(None, alias="status"),
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if box not in {"mine", "received", "handled"}:
        raise HTTPException(400, "box는 mine, received, handled 중 하나여야 합니다.")
    stmt = select(Resource).where(Resource.resource_type == "approval")
    if box == "mine":
        stmt = stmt.where(Resource.owner_id == user.id)
    else:
        line = cast(Resource.payload["line"], JSONB)
        if box == "received":
            stmt = stmt.where(
                or_(
                    line.contains([{"userId": user.id, "state": "now"}]),
                    line.contains([{"userId": user.id, "state": "wait"}]),
                )
            )
        else:
            stmt = stmt.where(line.contains([{"userId": user.id, "state": "done"}]))
    if status_filter:
        stmt = stmt.where(Resource.payload["status"].as_string() == status_filter)
    if cursor:
        try:
            stmt = stmt.where(Resource.id < int(cursor))
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
    records = list(db.scalars(stmt.order_by(Resource.id.desc()).limit(limit + 1)))
    page = records[:limit]
    return envelope(
        {
            "items": [_approval_item(record, db, user) for record in page],
            "nextCursor": str(page[-1].id) if len(records) > limit and page else None,
        }
    )


@router.get("/approvals/{approval_id}", summary="결재 상세")
def get_approval(
    approval_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = get_record(db, "approval", approval_id)
    allowed = record.owner_id == user.id or any(
        int(step.get("userId", 0) or 0) == user.id
        for step in record.payload.get("line", [])
    )
    if not allowed:
        raise HTTPException(404, "결재를 찾을 수 없습니다.")
    return envelope(_approval_item(record, db, user))


class ApprovalCreate(BaseModel):
    kind: str
    type: str = ""
    title: str = Field(default="", max_length=200)
    amount: int | str = 0
    status: str = "결재 대기"
    project: str = ""
    projectId: int | None = None
    useDate: str = ""
    reason: str = ""
    files: list[Any] = Field(default_factory=list)
    staff: dict[str, int] = Field(default_factory=dict)
    period: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    schedule: dict[str, Any] = Field(default_factory=dict)
    budget: dict[str, Any] = Field(default_factory=dict)
    personnel: list[dict[str, Any]] = Field(default_factory=list)
    costType: str = ""
    templateSlug: str | None = None

    model_config = ConfigDict(extra="allow")


class ApprovalPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    type: str | None = None
    amount: int | str | None = None
    status: str | None = None
    project: str | None = None
    projectId: int | None = None
    useDate: str | None = None
    reason: str | None = None
    files: list[Any] | None = None
    staff: dict[str, int] | None = None
    period: str | None = None
    details: dict[str, Any] | None = None
    schedule: dict[str, Any] | None = None
    budget: dict[str, Any] | None = None
    personnel: list[dict[str, Any]] | None = None
    costType: str | None = None
    templateSlug: str | None = None

    model_config = ConfigDict(extra="forbid")


def _parse_amount(value: Any) -> int:
    try:
        amount = parse_money(value)
    except ValueError:
        raise HTTPException(422, "금액 형식이 올바르지 않습니다.") from None
    if amount < 0:
        raise HTTPException(422, "금액은 0 이상의 유효한 숫자여야 합니다.")
    return amount


def _nonnegative_money(value: Any, field: str) -> int:
    try:
        amount = parse_money(value)
    except ValueError:
        raise HTTPException(422, f"{field} 금액 형식이 올바르지 않습니다.") from None
    if amount < 0:
        raise HTTPException(422, f"{field} 금액은 0 이상이어야 합니다.")
    return amount


def _validate_template_link(db: Session, template_slug: str, kind: str) -> str:
    slug = template_slug.strip()
    if not slug:
        raise HTTPException(422, "templateSlug를 입력해주세요.")
    template = db.scalar(
        select(Resource).where(
            Resource.resource_type == "doc",
            Resource.payload["slug"].as_string() == slug,
        )
    )
    if template is None or str(template.payload.get("type", "")).upper() != "TEMPLATE":
        raise HTTPException(422, "선택한 결재 양식 템플릿을 찾을 수 없습니다.")
    linked_types = template.payload.get("approvalTypes", [])
    if linked_types and kind not in linked_types:
        raise HTTPException(422, "해당 템플릿에 연결되지 않은 결재 종류입니다.")
    return slug


@router.post("/approvals", status_code=201, summary="결재 작성 또는 임시 저장")
def create_approval(
    payload: ApprovalCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    kind_aliases = {
        "cost": "비용 승인",
        "expense": "비용 승인",
        "비용": "비용 승인",
        "비용 승인 요청": "비용 승인",
        "비용 승인": "비용 승인",
        "project": "인력 지원",
        "staff": "인력 지원",
        "project_staffing": "인력 지원",
        "프로젝트 인력 지원": "인력 지원",
        "인력 지원": "인력 지원",
        "project_request": "프로젝트 요청",
        "project-request": "프로젝트 요청",
        "프로젝트 요청": "프로젝트 요청",
        "프로젝트 관련 요청서": "프로젝트 요청",
        "프로젝트 승인": "프로젝트 승인",
        "operating": "운영 요청",
        "operations": "운영 요청",
        "운영 요청": "운영 요청",
        "운영 관련 요청서": "운영 요청",
        "internal": "기타 내부 문서",
        "기타 내부 문서": "기타 내부 문서",
    }
    kind = kind_aliases.get(payload.kind)
    if kind is None:
        raise HTTPException(422, "지원하지 않는 결재 문서 유형입니다.")
    template_slug = (
        _validate_template_link(db, payload.templateSlug, kind)
        if payload.templateSlug
        else None
    )
    draft = payload.status in {"작성 중", "draft", "DRAFT"}
    if not draft and not payload.title.strip():
        raise HTTPException(422, "결재 제목을 입력해주세요.")
    if (
        not draft
        and kind == "인력 지원"
        and not payload.staff
        and not payload.personnel
    ):
        raise HTTPException(422, "지원할 직군과 인원을 입력해주세요.")
    if (
        not draft
        and kind in {"프로젝트 요청", "프로젝트 승인", "운영 요청", "기타 내부 문서"}
        and not payload.reason.strip()
    ):
        raise HTTPException(422, "요청 사유를 입력해주세요.")
    amount_source = payload.amount or payload.budget.get("amount", 0)
    amount = _parse_amount(amount_source)
    line = [
        {
            "who": user.name,
            "userId": user.id,
            "role": "기안",
            "state": "done",
            "at": iso(datetime.now().astimezone()),
        }
    ]
    approvers = (
        []
        if draft
        else _approvers(db, kind, amount, user.id, payload.projectId)
    )
    if not draft and not approvers:
        raise HTTPException(
            409,
            "결재를 제출하려면 활성화된 FA 계정이 필요합니다.",
        )
    project_record = None
    if payload.projectId:
        project_record = db.scalar(
            select(Resource).where(
                Resource.resource_type == "project", Resource.id == payload.projectId
            )
        )
        if project_record is None:
            raise HTTPException(404, "projectId에 해당하는 프로젝트가 없습니다.")
    for index, approver in enumerate(approvers):
        line.append(
            {
                "who": approver.name,
                "userId": approver.id,
                "role": "승인",
                "state": "now",
                "at": "대기",
            }
        )
    status_value = "작성 중" if draft else "결재 대기"
    record = create_record(
        db,
        "approval",
        {
            **{
                key: value
                for key, value in payload.model_dump().items()
                if key not in {"line", "approverIds", "author", "authorId", "received"}
            },
            "kind": kind,
            "type": payload.type
            or (
                ", ".join(f"{role} {count}명" for role, count in payload.staff.items())
                if kind == "인력 지원"
                else "기타"
            ),
            "title": payload.title,
            "amount": payload.period if kind == "인력 지원" else f"{amount:,}원",
            "amountValue": amount,
            "status": status_value,
            "project": payload.project,
            "projectId": payload.projectId,
            "useDate": payload.useDate,
            "reason": payload.reason,
            "line": line,
            "files": _approval_files(db, payload.files, user),
            "comments": [],
            "approverIds": [u.id for u in approvers],
            "staff": payload.staff,
            "period": payload.period,
            "templateSlug": template_slug,
        },
        user,
    )
    if approvers:
        _notify_approval(db, record, approvers[0].id, f"새 결재 요청: {payload.title}")
    return envelope(
        {"id": str(record.id), "status": status_value}, "결재를 저장했습니다.", 201
    )


@router.patch("/approvals/{approval_id}", summary="결재 수정")
def patch_approval(
    approval_id: str,
    payload: ApprovalPatch,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = get_record(db, "approval", approval_id)
    if record.owner_id != user.id or record.payload.get("status") not in {
        "작성 중",
        "반려",
    }:
        raise HTTPException(403, "작성 중이거나 반려된 본인 결재만 수정할 수 있습니다.")
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("templateSlug"):
        changes["templateSlug"] = _validate_template_link(
            db, changes["templateSlug"], str(record.payload.get("kind", ""))
        )
    requested_status = changes.get("status")
    if requested_status not in {None, "작성 중", "결재 대기"}:
        raise HTTPException(
            422, "결재 상태는 작성 중 또는 결재 제출만 설정할 수 있습니다."
        )
    data = {**record.payload, **changes}
    if "files" in changes:
        data["files"] = _approval_files(db, list(changes.get("files") or []), user)
    if changes.get("status") == "결재 대기":
        if not str(data.get("title", "")).strip():
            raise HTTPException(422, "결재 제목을 입력해주세요.")
        if (
            data.get("kind") == "인력 지원"
            and not data.get("staff")
            and not data.get("personnel")
        ):
            raise HTTPException(422, "지원할 직군과 인원을 입력해주세요.")
        if (
            data.get("kind") in {"프로젝트 요청", "운영 요청", "기타 내부 문서"}
            and not str(data.get("reason", "")).strip()
        ):
            raise HTTPException(422, "요청 사유를 입력해주세요.")
        amount_source = data.get("amount") or (data.get("budget") or {}).get(
            "amount", 0
        )
        amount_value = (
            0 if data.get("kind") == "인력 지원" else _parse_amount(amount_source)
        )
        approvers = _approvers(db, data.get("kind", "비용 승인"), amount_value, user.id)
        if not approvers:
            raise HTTPException(409, "결재선을 구성할 다른 담당자 계정이 없습니다.")
        data["amountValue"] = amount_value
        if data.get("kind") != "인력 지원":
            data["amount"] = f"{amount_value:,}원"
        data["approverIds"] = [a.id for a in approvers]
        data["line"] = [
            {
                "who": user.name,
                "userId": user.id,
                "role": "기안",
                "state": "done",
                "at": iso(datetime.now().astimezone()),
            }
        ] + [
            {
                "who": a.name,
                "userId": a.id,
                "role": "승인",
                "state": "now",
                "at": "대기",
            }
            for i, a in enumerate(approvers)
        ]
        data["status"] = "결재 대기"
        data.pop("rejectReason", None)
    elif changes.get("status") == "작성 중":
        data["status"] = "작성 중"
        data["approverIds"] = []
        data["line"] = [
            {
                "who": user.name,
                "userId": user.id,
                "role": "기안",
                "state": "done",
                "at": iso(datetime.now().astimezone()),
            }
        ]
        data.pop("rejectReason", None)
    update_record(db, record, data)
    first = (
        (data.get("approverIds") or [None])[0]
        if changes.get("status") == "결재 대기"
        else None
    )
    if first:
        _notify_approval(db, record, first, f"새 결재 요청: {data.get('title', '')}")
    return envelope(_approval_item(record, db, user), "결재를 수정했습니다.")


def _current_approver(record: Resource, user: User) -> tuple[int, dict[str, Any]]:
    for index, step in enumerate(record.payload.get("line", [])):
        if int(step.get("userId", 0) or 0) == user.id and step.get("state") == "now":
            return index, step
    raise HTTPException(403, "현재 결재 차례가 아닙니다.")


def _decide(approval_id: str, action: str, reason: str | None, db: Session, user: User):
    record = get_record(db, "approval", approval_id)
    if record.payload.get("status") not in {"결재 대기", "검토 중"}:
        raise HTTPException(409, "처리할 수 있는 결재 상태가 아닙니다.")
    line = [dict(x) for x in record.payload.get("line", [])]
    now = iso(datetime.now().astimezone())
    try:
        index, _ = _current_approver(record, user)
        line[index].update({"state": "done", "at": now})
    except HTTPException:
        if not _is_fa(user):
            raise
        # FA는 최종 승인자이므로 이전 결재선의 현재 차례가 아니어도 결정할 수 있다.
        line.append(
            {
                "who": user.name,
                "userId": user.id,
                "role": "승인",
                "state": "done",
                "at": now,
            }
        )
    if _is_fa(user):
        # 이전 다단계 결재선이 남아 있어도 FA 결정으로 종결한다.
        line = [step for step in line if step.get("state") == "done"]
    data = {**record.payload, "line": line}
    if action == "reject":
        if not reason or not reason.strip():
            raise HTTPException(400, "반려 사유를 입력해주세요.")
        data.update({"status": "반려", "rejectReason": reason.strip()})
        _notify_approval(
            db,
            record,
            record.owner_id,
            f"결재가 반려됐어요: {data.get('title', '')}",
            False,
        )
    else:
        next_step = (
            None
            if _is_fa(user)
            else next(
                (i for i, step in enumerate(line) if step.get("state") == "wait"),
                None,
            )
        )
        if next_step is None:
            data["status"] = "승인"
            if data.get("kind") == "프로젝트 승인" and not data.get("registeredProjectId"):
                project_type = str(data.get("type", "Native")).strip()
                if project_type not in {"Native", "NativeLab"}:
                    raise HTTPException(422, "프로젝트 type은 Native 또는 NativeLab이어야 합니다.")
                project = create_record(
                    db,
                    "project",
                    {
                        "name": data.get("title", "").strip(),
                        "description": data.get("reason", "").strip(),
                        "pm": data.get("pm", ""),
                        "period": data.get("period", ""),
                        "track": project_type,
                        "status": "진행 중",
                        "progress": 0,
                        "memberIds": [],
                        "members": [],
                        "openings": [],
                    },
                    db.get(User, record.owner_id) if record.owner_id else None,
                )
                data["registeredProjectId"] = str(project.id)
            _notify_approval(
                db,
                record,
                record.owner_id,
                f"결재가 승인됐어요: {data.get('title', '')}",
                False,
            )
        else:
            line[next_step].update({"state": "now", "at": "검토 중"})
            data["line"] = line
            data["status"] = "검토 중"
            _notify_approval(
                db,
                record,
                int(line[next_step].get("userId")),
                f"결재 요청이 도착했어요: {data.get('title', '')}",
            )
    update_record(db, record, data)
    return envelope(
        {"id": str(record.id), "status": data["status"]}, "결재를 처리했습니다."
    )


@router.post("/approvals/{approval_id}/approve", summary="결재 승인")
def approve(
    approval_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return _decide(approval_id, "approve", None, db, user)


@router.post("/approvals/{approval_id}/reject", summary="결재 반려")
def reject(
    approval_id: str,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return _decide(approval_id, "reject", payload.get("reason"), db, user)


@router.post("/approvals/{approval_id}/cancel", summary="결재 취소")
def cancel(
    approval_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = get_record(db, "approval", approval_id)
    if record.owner_id != user.id or record.payload.get("status") not in {
        "작성 중",
        "결재 대기",
        "검토 중",
    }:
        raise HTTPException(403, "취소할 수 없는 결재입니다.")
    data = {**record.payload, "status": "취소"}
    update_record(db, record, data)
    for step in record.payload.get("line", []):
        if step.get("state") in {"now", "wait"}:
            _notify_approval(
                db,
                record,
                int(step.get("userId", 0) or 0),
                f"결재가 취소됐어요: {record.payload.get('title', '')}",
                False,
            )
    return envelope({"id": str(record.id), "status": "취소"}, "결재를 취소했습니다.")


@router.post("/approvals/{approval_id}/comments", status_code=201, summary="결재 댓글")
def add_approval_comment(
    approval_id: str,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = get_record(db, "approval", approval_id)
    authorized = record.owner_id == user.id or any(
        int(s.get("userId", 0) or 0) == user.id for s in record.payload.get("line", [])
    )
    if not authorized:
        raise HTTPException(404, "결재를 찾을 수 없습니다.")
    text = payload.get("text", "").strip()
    if not text:
        raise HTTPException(400, "댓글 내용을 입력해주세요.")
    comment = {
        "id": secrets.token_hex(8),
        "who": user.name,
        "whoId": str(user.id),
        "meta": user.department or "",
        "text": text,
        "createdAt": iso(datetime.now().astimezone()),
    }
    record.payload = {
        **record.payload,
        "comments": [*record.payload.get("comments", []), comment],
    }
    db.commit()
    return envelope(comment, "댓글을 등록했습니다.", 201)


@router.get("/finance/public-summary", summary="공개 재무 요약")
@router.get("/finance/summary", summary="재무 요약")
def finance_summary(
    month: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    current_date = datetime.now(ZoneInfo(settings.app_timezone)).date()
    if month:
        try:
            selected_month = date.fromisoformat(f"{month}-01").strftime("%Y-%m")
        except ValueError:
            raise HTTPException(400, "month는 YYYY-MM 형식이어야 합니다.") from None
        if selected_month != month:
            raise HTTPException(400, "month는 YYYY-MM 형식이어야 합니다.")
    else:
        selected_month = current_date.strftime("%Y-%m")
    can_view_details = user_can_finance(user)
    receipts = list(
        db.scalars(select(Resource).where(Resource.resource_type == "finance_receipt"))
    )
    approvals = list(
        db.scalars(select(Resource).where(Resource.resource_type == "approval"))
    )
    bank_expenses = list(
        db.scalars(
            select(Resource).where(Resource.resource_type == "finance_bank_expense")
        )
    )
    bank_incomes = list(
        db.scalars(
            select(Resource).where(Resource.resource_type == "finance_bank_income")
        )
    )
    paid_payouts = list(
        db.scalars(
            select(Resource).where(
                Resource.resource_type == "payout_request",
                Resource.payload["status"].as_string() == "지급 완료",
            )
        )
    )
    paid_approval_ids = {
        str(payout.payload.get("approvalId")) for payout in paid_payouts
    }
    collected = [r for r in receipts if r.payload.get("status") == "입금 완료"]
    month_income = sum(
        int(r.payload.get("amount", 0))
        for r in collected
        if str(r.payload.get("date", "")).startswith(selected_month)
    )
    month_income += sum(
        int(income.payload.get("amount", 0) or 0)
        for income in bank_incomes
        if str(income.payload.get("date", "")).startswith(selected_month)
    )
    month_expense = sum(
        int(a.payload.get("amountValue", 0) or 0)
        for a in approvals
        if a.payload.get("status") == "승인"
        and str(a.id) not in paid_approval_ids
        and str(a.payload.get("useDate", "")).startswith(selected_month)
    )
    month_expense += sum(
        int(e.payload.get("amount", 0) or 0)
        for e in bank_expenses
        if str(e.payload.get("date", "")).startswith(selected_month)
    )
    month_expense += sum(
        int(payout.payload.get("paidAmount", 0) or 0)
        for payout in paid_payouts
        if str(payout.payload.get("paidAt", "")).startswith(selected_month)
    )
    settings_row = db.scalar(
        select(Resource).where(Resource.resource_type == "finance_settings")
    )
    finance = settings_row.payload if settings_row else {}
    pools = normalize_pools(finance.get("pools"))
    available = sum(
        int(pool.get("amount", 0)) for pool in pools if pool.get("id") == "operation"
    )
    reserve = sum(
        int(pool.get("amount", 0)) for pool in pools if pool.get("id") == "reserve"
    )
    approved_expense_total = sum(
        int(approval.payload.get("amountValue", 0) or 0)
        for approval in approvals
        if approval.payload.get("status") == "승인"
        and str(approval.id) not in paid_approval_ids
    )
    bank_expense_total = sum(
        int(expense.payload.get("amount", 0) or 0) for expense in bank_expenses
    )
    paid_payout_total = sum(
        int(payout.payload.get("paidAmount", 0) or 0) for payout in paid_payouts
    )
    surplus = available - approved_expense_total - bank_expense_total - paid_payout_total
    flow = finance.get("flow", [])
    if not flow:
        flow_months = {
            str(record.payload.get("date", ""))[:7]
            for record in collected + bank_expenses + bank_incomes
            if str(record.payload.get("date", ""))[:7]
        }
        flow_months.update(
            str(approval.payload.get("useDate", ""))[:7]
            for approval in approvals
            if approval.payload.get("status") == "승인"
            and str(approval.id) not in paid_approval_ids
            and str(approval.payload.get("useDate", ""))[:7]
        )
        flow_months.update(
            str(payout.payload.get("paidAt", ""))[:7]
            for payout in paid_payouts
            if str(payout.payload.get("paidAt", ""))[:7]
        )
        flow = [
            {
                "month": flow_month,
                "income": sum(
                    int(r.payload.get("amount", 0) or 0)
                    for r in collected + bank_incomes
                    if str(r.payload.get("date", "")).startswith(flow_month)
                ),
                "expense": sum(
                    int(approval.payload.get("amountValue", 0) or 0)
                    for approval in approvals
                    if approval.payload.get("status") == "승인"
                    and str(approval.id) not in paid_approval_ids
                    and str(approval.payload.get("useDate", "")).startswith(flow_month)
                )
                + sum(
                    int(e.payload.get("amount", 0) or 0)
                    for e in bank_expenses
                    if str(e.payload.get("date", "")).startswith(flow_month)
                )
                + sum(
                    int(payout.payload.get("paidAmount", 0) or 0)
                    for payout in paid_payouts
                    if str(payout.payload.get("paidAt", "")).startswith(flow_month)
                ),
            }
            for flow_month in sorted(flow_months)
        ]
    last_synced = db.scalar(
        select(BankSyncRun.finished_at)
        .where(BankSyncRun.status == "success", BankSyncRun.finished_at.is_not(None))
        .order_by(BankSyncRun.id.desc())
        .limit(1)
    )
    result = {
        "period": f"{selected_month[:4]}년 {selected_month[5:]}월",
        "month": selected_month,
        "demo": False,
        "lastSyncedAt": last_synced.isoformat() if last_synced else None,
        "summary": {
            "available": available,
            "monthlyRevenue": month_income,
            "monthlyExpense": month_expense,
            "surplus": int(surplus),
            "externalReceipts": sum(int(r.payload.get("amount", 0)) for r in receipts),
            "reserveBalance": reserve,
        },
        "pools": pools,
        "flow": flow,
    }
    if can_view_details:
        result.update(
            {
                "receipts": [
                    {
                        k: r.payload.get(k)
                        for k in ("client", "project", "amount", "status", "date")
                    }
                    for r in receipts[:10]
                ],
                "notices": finance.get("notices", []),
                "member": {"email": user.email, "name": user.name},
            }
        )
    else:
        result["pools"] = [
            {
                key: pool.get(key)
                for key in ("id", "label", "amount", "ratio", "color")
                if key in pool
            }
            for pool in pools
            if isinstance(pool, dict)
        ]
        result["flow"] = [
            {
                key: month_data.get(key)
                for key in ("month", "income", "expense")
                if key in month_data
            }
            for month_data in flow
            if isinstance(month_data, dict)
        ]
    return envelope(result)


@router.get("/finance/receipts", summary="수금 내역")
def get_receipts(
    from_date: str | None = Query(None, alias="from"),
    to_date: str | None = Query(None, alias="to"),
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_finance(user)
    for value in (from_date, to_date):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise HTTPException(
                    400, "from과 to는 YYYY-MM-DD 형식이어야 합니다."
                ) from None
    if from_date and to_date and from_date > to_date:
        raise HTTPException(400, "from은 to보다 늦을 수 없습니다.")
    records = list(
        db.scalars(
            select(Resource)
            .where(Resource.resource_type == "finance_receipt")
            .order_by(Resource.id.desc())
        )
    )
    filtered_records = []
    totals = {"totalOrder": 0, "paid": 0, "pending": 0, "overdue": 0}
    invalid_amount_count = 0
    for record in records:
        receipt_date = str(record.payload.get("date", ""))
        if from_date and receipt_date < from_date:
            continue
        if to_date and receipt_date > to_date:
            continue
        filtered_records.append(record)
        try:
            amount_total = parse_money(record.payload.get("amount"))
        except ValueError:
            invalid_amount_count += 1
            continue
        status = record.payload.get("status")
        totals["totalOrder"] += amount_total
        if status == "입금 완료":
            totals["paid"] += amount_total
        elif status in {"입금 대기", "청구 완료"}:
            totals["pending"] += amount_total
        elif status == "연체":
            totals["overdue"] += amount_total

    if cursor:
        try:
            cursor_id = int(cursor)
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
        filtered_records = [r for r in filtered_records if r.id < cursor_id]
    page = filtered_records[:limit]
    items = []
    for record in page:
        payload = dict(record.payload)
        try:
            payload["amount"] = parse_money(payload.get("amount"))
        except ValueError:
            payload["amount"] = None
            payload["amountInvalid"] = True
        items.append({"id": str(record.id), **payload})
    totals["invalidAmountCount"] = invalid_amount_count
    return envelope(
        {
            "items": items,
            "nextCursor": str(page[-1].id)
            if len(filtered_records) > limit and page
            else None,
            "totals": totals,
        }
    )


@router.get("/finance/daily-income", summary="일별 수입")
def get_daily_income(
    from_date: str = Query(..., alias="from"),
    to_date: str = Query(..., alias="to"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_finance(user)
    try:
        start_date = date.fromisoformat(from_date)
        end_date = date.fromisoformat(to_date)
    except ValueError:
        raise HTTPException(400, "from과 to는 YYYY-MM-DD 형식이어야 합니다.") from None
    if start_date > end_date:
        raise HTTPException(400, "from은 to보다 늦을 수 없습니다.")

    daily_totals: dict[str, int] = {}
    records = db.scalars(
        select(Resource).where(
            Resource.resource_type.in_(["finance_receipt", "finance_bank_income"])
        )
    )
    for record in records:
        payload = record.payload or {}
        if record.resource_type == "finance_receipt" and payload.get("status") != "입금 완료":
            continue
        income_date = str(payload.get("date", ""))[:10]
        try:
            parsed_date = date.fromisoformat(income_date)
            amount = parse_money(payload.get("amount"))
        except (ValueError, TypeError):
            continue
        if start_date <= parsed_date <= end_date:
            daily_totals[income_date] = daily_totals.get(income_date, 0) + amount

    items = []
    current_date = start_date
    while current_date <= end_date:
        day = current_date.isoformat()
        items.append({"date": day, "amount": daily_totals.get(day, 0)})
        current_date += timedelta(days=1)
    return envelope({"items": items})


@router.get("/finance/contracts/{project}", summary="계약 상세")
def get_contract(
    project: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    require_finance(user)
    record = db.scalar(
        select(Resource).where(
            Resource.resource_type == "finance_contract",
            (Resource.payload["projectId"].as_string() == project)
            | (Resource.payload["project"].as_string() == project),
        )
    )
    if record is None:
        raise HTTPException(404, "계약 정보를 찾을 수 없습니다.")
    return envelope(record.payload)


@router.post("/admin/finance/receipts", status_code=201, summary="수금 등록")
def create_receipt(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "수금 등록 권한이 없습니다.")
    for key in ("client", "project", "amount", "status", "date"):
        if key not in payload:
            raise HTTPException(400, f"{key} 항목은 필수입니다.")
    data = {**payload, "amount": _nonnegative_money(payload["amount"], "수금")}
    if data["status"] == "입금 완료":
        data["poolAllocation"] = allocate_to_pools(db, data["amount"])
    record = create_record(db, "finance_receipt", data, user)
    return envelope(
        {"id": str(record.id), **record.payload}, "수금 내역을 등록했습니다.", 201
    )


@router.patch("/admin/finance/receipts/{receipt_id}", summary="수금 상태 수정")
def patch_receipt(
    receipt_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "수금 변경 권한이 없습니다.")
    record = get_record(db, "finance_receipt", receipt_id)
    changes = dict(payload)
    if "amount" in changes:
        changes["amount"] = _nonnegative_money(changes["amount"], "수금")
    data = {**record.payload, **changes}
    if (
        record.payload.get("status") != "입금 완료"
        and data.get("status") == "입금 완료"
    ):
        data["poolAllocation"] = allocate_to_pools(db, data.get("amount", 0))
    updated = update_record(db, record, data)
    return envelope(
        {"id": str(updated.id), **updated.payload}, "수금 내역을 수정했습니다."
    )


@router.post("/admin/finance/contracts", status_code=201, summary="계약 정보 등록")
def create_contract(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "계약 정보 등록 권한이 없습니다.")
    project = payload.get("project") or payload.get("projectId")
    if not project:
        raise HTTPException(400, "프로젝트 식별 정보가 필요합니다.")
    existing = db.scalar(
        select(Resource).where(
            Resource.resource_type == "finance_contract",
            Resource.payload["projectId"].as_string() == str(project),
        )
    )
    if existing:
        raise HTTPException(409, "해당 프로젝트의 계약 정보가 이미 등록되어 있습니다.")
    data = dict(payload)
    for key in ("totalAmount", "amount", "total", "collectedAmount", "collected"):
        if key in data and data[key] is not None:
            data[key] = _nonnegative_money(data[key], "계약")
    record = create_record(db, "finance_contract", data, user)
    return envelope(
        {"id": str(record.id), **record.payload}, "계약 정보를 등록했습니다.", 201
    )


@router.patch("/admin/finance/contracts/{project}", summary="계약 정보 수정")
def patch_contract(
    project: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "계약 정보 수정 권한이 없습니다.")
    contract = db.scalar(
        select(Resource).where(
            Resource.resource_type == "finance_contract",
            (Resource.payload["projectId"].as_string() == project)
            | (Resource.payload["project"].as_string() == project),
        )
    )
    if contract is None:
        raise HTTPException(404, "계약 정보를 찾을 수 없습니다.")
    changes = dict(payload)
    for key in ("totalAmount", "amount", "total", "collectedAmount", "collected"):
        if key in changes and changes[key] is not None:
            changes[key] = _nonnegative_money(changes[key], "계약")
    updated = update_record(db, contract, {**contract.payload, **changes})
    return envelope(updated.payload, "계약 정보를 수정했습니다.")


@router.get("/admin/finance/settings", summary="재무 요약 설정 조회")
def get_finance_settings(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "재무 설정 권한이 없습니다.")
    record = db.scalar(
        select(Resource).where(Resource.resource_type == "finance_settings")
    )
    data = dict(record.payload or {}) if record else {"flow": [], "notices": []}
    data["pools"] = normalize_pools(data.get("pools"))
    return envelope(data)


@router.patch("/admin/finance/settings", summary="재무 요약 설정 수정")
def patch_finance_settings(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if "Admin" not in (user.roles or []) and "FA" not in (user.roles or []):
        raise HTTPException(403, "재무 설정 권한이 없습니다.")
    record = db.scalar(
        select(Resource).where(Resource.resource_type == "finance_settings")
    )
    if record:
        changes = dict(payload)
        if "pools" in changes:
            validated_pools = [
                {
                    **pool,
                    "amount": _nonnegative_money(pool.get("amount", 0), "풀"),
                }
                for pool in changes["pools"]
            ]
            changes["pools"] = normalize_pools(validated_pools)
        data = update_record(db, record, {**record.payload, **changes})
    else:
        changes = dict(payload)
        if "pools" in changes:
            validated_pools = [
                {
                    **pool,
                    "amount": _nonnegative_money(pool.get("amount", 0), "풀"),
                }
                for pool in changes["pools"]
            ]
            changes["pools"] = normalize_pools(validated_pools)
        data = create_record(db, "finance_settings", changes)
    return envelope(data.payload, "재무 설정을 저장했습니다.")


class PayoutRequestCreate(BaseModel):
    approval_id: str = Field(alias="approvalId")
    title: str = Field(min_length=1, max_length=200)
    amount: int = Field(ge=0)
    purpose: str = Field(min_length=1, max_length=2000)
    payee: str = Field(min_length=1, max_length=200)
    bank_name: str = Field(alias="bankName", min_length=1, max_length=100)
    account_holder: str = Field(alias="accountHolder", min_length=1, max_length=100)
    account_number: str = Field(alias="accountNumber", min_length=1, max_length=100)
    due_date: str | None = Field(default=None, alias="dueDate")
    memo: str = ""
    files: list[Any] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class PayoutPaidRequest(BaseModel):
    paid_at: str = Field(alias="paidAt")
    paid_amount: int = Field(alias="paidAmount", ge=0)
    note: str = ""
    files: list[Any] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class PayoutHoldRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class PayoutCancelRequest(BaseModel):
    reason: str = Field(default="", max_length=2000)


PAYOUT_VIEW_ROLES = {"fa", "admin", "founder"}
PAYOUT_MANAGER_ROLES = {"fa", "admin"}


def _payout_roles(user: User) -> set[str]:
    return {str(role).strip().casefold() for role in user.roles or []}


def _require_payout_view(user: User) -> None:
    if not _payout_roles(user).intersection(PAYOUT_VIEW_ROLES):
        raise HTTPException(403, "지급 요청을 조회할 권한이 없습니다.")


def _require_payout_founder(user: User) -> None:
    if "founder" not in _payout_roles(user):
        raise HTTPException(403, "Founder만 지급 요청을 처리할 수 있습니다.")


def _require_payout_manager(user: User) -> None:
    if not _payout_roles(user).intersection(PAYOUT_MANAGER_ROLES):
        raise HTTPException(403, "FA 또는 Admin만 지급 요청을 관리할 수 있습니다.")


def _payout_item(record: Resource) -> dict[str, Any]:
    return {"id": str(record.id), **(record.payload or {})}


def _get_payout_request(db: Session, payout_id: str) -> Resource:
    return get_record(db, "payout_request", payout_id)


def _notify_founders(db: Session, title: str, payout_id: int) -> None:
    for founder in db.scalars(select(User)):
        if "founder" in _payout_roles(founder):
            notify_user(
                db,
                founder.id,
                "재정",
                title,
                f"/inhouse/payouts/{payout_id}",
                True,
            )


def _notify_payout_requester(
    db: Session, record: Resource, title: str
) -> None:
    payload = record.payload or {}
    notify_user(
        db,
        int(payload["requestedById"]),
        "재정",
        title,
        f"/inhouse/payouts/{record.id}",
        True,
    )


@router.get("/payout-requests", summary="지급 요청 목록")
def get_payout_requests(
    status: str | None = None,
    approval_id: str | None = Query(None, alias="approvalId"),
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_view(user)
    stmt = select(Resource).where(Resource.resource_type == "payout_request")
    if status:
        stmt = stmt.where(Resource.payload["status"].as_string() == status)
    if approval_id:
        stmt = stmt.where(Resource.payload["approvalId"].as_string() == approval_id)
    if cursor:
        try:
            stmt = stmt.where(Resource.id < int(cursor))
        except ValueError:
            raise HTTPException(400, "cursor 값이 올바르지 않습니다.") from None
    rows = list(db.scalars(stmt.order_by(Resource.id.desc()).limit(limit + 1)))
    page = rows[:limit]
    return envelope(
        {
            "items": [_payout_item(record) for record in page],
            "nextCursor": str(page[-1].id) if len(rows) > limit and page else None,
        }
    )


@router.get("/payout-requests/{payout_id}", summary="지급 요청 상세")
def get_payout_request(
    payout_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_view(user)
    return envelope(_payout_item(_get_payout_request(db, payout_id)))


@router.post("/payout-requests", status_code=201, summary="지급 요청 생성")
def create_payout_request(
    payload: PayoutRequestCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_manager(user)
    approval = get_record(db, "approval", payload.approval_id)
    if (
        approval.payload.get("kind") != "비용 승인"
        or approval.payload.get("status") != "승인"
    ):
        raise HTTPException(422, "승인 완료된 비용 승인 결재만 지급 요청할 수 있습니다.")
    existing = db.scalars(
        select(Resource).where(Resource.resource_type == "payout_request")
    )
    if any(
        str((record.payload or {}).get("approvalId")) == str(approval.id)
        and (record.payload or {}).get("status") != "취소"
        for record in existing
    ):
        raise HTTPException(409, "해당 결재의 취소되지 않은 지급 요청이 이미 있습니다.")
    if payload.due_date:
        try:
            date.fromisoformat(payload.due_date)
        except ValueError:
            raise HTTPException(422, "dueDate는 YYYY-MM-DD 형식이어야 합니다.") from None

    data = {
        "code": "",
        "approvalId": str(approval.id),
        "approvalTitle": str(approval.payload.get("title", "")),
        "title": payload.title.strip(),
        "amount": payload.amount,
        "purpose": payload.purpose.strip(),
        "payee": payload.payee.strip(),
        "bankName": payload.bank_name.strip(),
        "accountHolder": payload.account_holder.strip(),
        "accountNumber": payload.account_number.strip(),
        "dueDate": payload.due_date,
        "memo": payload.memo,
        "files": _approval_files(
            db,
            payload.files,
            user,
            {
                file_id
                for value in approval.payload.get("files", [])
                if (file_id := _file_reference_id(value)).isdigit()
            },
        ),
        "status": "지급 대기",
        "requestedBy": user.name,
        "requestedById": str(user.id),
        "requestedAt": iso(datetime.now().astimezone()),
        "readBy": None,
        "readAt": None,
        "paidBy": None,
        "paidAt": None,
        "paidAmount": None,
        "paidNote": None,
        "paidFiles": [],
        "holdReason": None,
        "heldAt": None,
        "canceledAt": None,
        "cancelReason": None,
    }
    record = Resource(resource_type="payout_request", owner_id=user.id, payload=data)
    db.add(record)
    db.flush()
    record.payload = {**data, "code": f"PAY-{datetime.now().year}-{record.id:03d}"}
    db.commit()
    db.refresh(record)
    _notify_founders(db, "지급 요청이 도착했어요", record.id)
    db.commit()
    return envelope(_payout_item(record), "지급 요청을 생성했습니다.", 201)


@router.post("/payout-requests/{payout_id}/read", summary="지급 요청 확인")
def read_payout_request(
    payout_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_founder(user)
    record = _get_payout_request(db, payout_id)
    data = dict(record.payload or {})
    if data.get("status") == "지급 대기":
        data.update(
            {
                "status": "확인함",
                "readBy": user.name,
                "readAt": iso(datetime.now().astimezone()),
            }
        )
        record.payload = data
        db.commit()
        _notify_payout_requester(db, record, "Founder가 지급 요청을 확인했어요")
        db.commit()
    return envelope(_payout_item(record))


@router.post("/payout-requests/{payout_id}/paid", summary="지급 완료 처리")
def mark_payout_paid(
    payout_id: str,
    payload: PayoutPaidRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_founder(user)
    record = _get_payout_request(db, payout_id)
    data = dict(record.payload or {})
    if data.get("status") not in {"지급 대기", "확인함"}:
        raise HTTPException(409, "지급 대기 또는 확인함 상태에서만 지급 완료할 수 있습니다.")
    try:
        date.fromisoformat(payload.paid_at)
    except ValueError:
        raise HTTPException(422, "paidAt은 YYYY-MM-DD 형식이어야 합니다.") from None
    data.update(
        {
            "status": "지급 완료",
            "paidBy": user.name,
            "paidAt": payload.paid_at,
            "paidAmount": payload.paid_amount,
            "paidNote": payload.note,
            "paidFiles": _approval_files(db, payload.files, user),
        }
    )
    record.payload = data
    db.commit()
    _notify_payout_requester(db, record, "지급이 완료됐어요")
    db.commit()
    return envelope(_payout_item(record))


@router.post("/payout-requests/{payout_id}/hold", summary="지급 요청 보류")
def hold_payout_request(
    payout_id: str,
    payload: PayoutHoldRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_founder(user)
    record = _get_payout_request(db, payout_id)
    data = dict(record.payload or {})
    if data.get("status") not in {"지급 대기", "확인함"}:
        raise HTTPException(409, "지급 대기 또는 확인함 상태에서만 보류할 수 있습니다.")
    data.update(
        {
            "status": "보류",
            "holdReason": payload.reason.strip(),
            "heldAt": iso(datetime.now().astimezone()),
        }
    )
    record.payload = data
    db.commit()
    _notify_payout_requester(db, record, "지급이 보류됐어요")
    db.commit()
    return envelope(_payout_item(record))


@router.post("/payout-requests/{payout_id}/resume", summary="지급 요청 보류 해제")
def resume_payout_request(
    payout_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_founder(user)
    record = _get_payout_request(db, payout_id)
    data = dict(record.payload or {})
    if data.get("status") != "보류":
        raise HTTPException(409, "보류 상태인 지급 요청만 다시 진행할 수 있습니다.")
    data["status"] = "확인함"
    record.payload = data
    db.commit()
    return envelope(_payout_item(record))


@router.post("/payout-requests/{payout_id}/cancel", summary="지급 요청 취소")
def cancel_payout_request(
    payout_id: str,
    payload: PayoutCancelRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_payout_manager(user)
    record = _get_payout_request(db, payout_id)
    data = dict(record.payload or {})
    if data.get("status") in {"지급 완료", "취소"}:
        raise HTTPException(409, "지급 완료 또는 취소된 요청은 다시 취소할 수 없습니다.")
    data.update(
        {
            "status": "취소",
            "canceledAt": iso(datetime.now().astimezone()),
            "cancelReason": payload.reason.strip() or None,
        }
    )
    record.payload = data
    db.commit()
    _notify_founders(db, "지급 요청이 취소됐어요", record.id)
    db.commit()
    return envelope(_payout_item(record))
