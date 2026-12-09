import json
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.resource import Resource
from app.models.user import User

ORGANIZATION_PATH = Path(__file__).resolve().parents[1] / "data" / "organization.json"
MEMBER_ID_PATTERN = re.compile(r"^member-(\d+)$")

OFFICIAL_DEPARTMENTS: tuple[str, ...] = (
    "Founder",
    "NativeOps",
    "FA",
    "NativeLab",
    "IT",
    "StudyLead",
    "OperationsLead",
    "iOS",
    "Android",
    "Flutter",
    "Frontend",
    "Backend",
    "DevOps",
    "Design & Client",
)

PROPOSAL_TARGET_DEPARTMENTS: tuple[str, ...] = (
    *OFFICIAL_DEPARTMENTS,
    "PM / PO",
    "전공 리더",
)

DEPARTMENT_ALIASES: dict[str, str] = {
    "founder": "Founder",
    "nativeops": "NativeOps",
    "native ops": "NativeOps",
    "fa": "FA",
    "nativelab": "NativeLab",
    "native lab": "NativeLab",
    "it": "IT",
    "studylead": "StudyLead",
    "study lead": "StudyLead",
    "operationslead": "OperationsLead",
    "operations lead": "OperationsLead",
    "ios": "iOS",
    "android": "Android",
    "flutter": "Flutter",
    "frontend": "Frontend",
    "backend": "Backend",
    "devops": "DevOps",
    "design & client": "Design & Client",
    "design&client": "Design & Client",
    "design": "Design & Client",
    "pm / po": "PM / PO",
    "pm/po": "PM / PO",
    "pm": "PM / PO",
    "po": "PM / PO",
    "전공 리더": "전공 리더",
    "전공리더": "전공 리더",
    "major leader": "전공 리더",
}


def load_organization() -> dict[str, Any]:
    with ORGANIZATION_PATH.open(encoding="utf-8") as organization_file:
        return json.load(organization_file)


def removed_organization_member_ids(db: Session) -> set[str]:
    return {
        str(record.payload.get("memberId"))
        for record in db.scalars(
            select(Resource).where(
                Resource.resource_type == "organization_member_removal"
            )
        )
        if (record.payload or {}).get("memberId")
    }


def is_admin_account(user: User) -> bool:
    roles = {str(role).strip().casefold() for role in (user.roles or [])}
    dept = str(user.department or "").strip().casefold()
    return "admin" in roles or dept == "admin"


def normalize_department_name(
    department: str | None, groups: list[dict[str, Any]] | None = None
) -> str:
    raw = str(department or "").strip()
    if not raw:
        return ""
    alias_hit = DEPARTMENT_ALIASES.get(raw.casefold())
    if alias_hit:
        return alias_hit
    for canonical in OFFICIAL_DEPARTMENTS:
        if canonical.casefold() == raw.casefold():
            return canonical
    group_list = (
        groups
        if groups is not None
        else load_organization().get("organizationChart", {}).get("groups", [])
    )
    for group in group_list:
        group_name = str(group.get("name") or "").strip()
        if group_name and group_name.casefold() == raw.casefold():
            return DEPARTMENT_ALIASES.get(group_name.casefold(), group_name)
    return raw


def validate_department_name(
    department: str | None, *, allow_empty: bool = False
) -> str:
    normalized = normalize_department_name(department)
    if not normalized:
        if allow_empty:
            return ""
        raise HTTPException(
            422,
            f"부서를 입력해주세요. 허용 부서: {', '.join(OFFICIAL_DEPARTMENTS)}",
        )
    if normalized not in OFFICIAL_DEPARTMENTS:
        raise HTTPException(
            422,
            f"공식 부서 목록에 없는 부서입니다. 허용 부서: {', '.join(OFFICIAL_DEPARTMENTS)}",
        )
    return normalized


def validate_proposal_department_name(
    department: str | None, *, allow_empty: bool = False
) -> str:
    normalized = normalize_department_name(department)
    if not normalized:
        if allow_empty:
            return ""
        raise HTTPException(
            422,
            f"담당 부서를 입력해주세요. 허용 대상: {', '.join(PROPOSAL_TARGET_DEPARTMENTS)}",
        )
    if normalized not in PROPOSAL_TARGET_DEPARTMENTS:
        raise HTTPException(
            422,
            f"허용되지 않은 운영 제안 담당 부서입니다. 허용 대상: {', '.join(PROPOSAL_TARGET_DEPARTMENTS)}",
        )
    return normalized


def next_generated_member_id(
    directory_members: list[dict[str, Any]], assigned_ids: set[str]
) -> str:
    max_num = 0
    for member in directory_members:
        match = MEMBER_ID_PATTERN.match(str(member.get("id", "")))
        if match:
            max_num = max(max_num, int(match.group(1)))
    for member_id in assigned_ids:
        match = MEMBER_ID_PATTERN.match(str(member_id))
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"member-{max_num + 1:02d}"


def build_user_member_id_map(
    db: Session,
    directory_members: list[dict[str, Any]] | None = None,
) -> dict[int, str]:
    if directory_members is None:
        directory_members = load_organization().get("members", [])
    users = list(db.scalars(select(User).order_by(User.id)))
    profile_rows = list(
        db.scalars(select(Resource).where(Resource.resource_type == "profile"))
    )
    profiles_by_owner = {row.owner_id: row for row in profile_rows}

    directory_ids = {str(m.get("id")) for m in directory_members}
    assigned: dict[int, str] = {}
    used_ids: set[str] = set(directory_ids)
    dirty = False

    # 1. 기존 organization.json 멤버와 명시적으로 연결된 계정 매핑
    for user in users:
        if is_admin_account(user):
            continue
        row = profiles_by_owner.get(user.id)
        payload = (row.payload or {}) if row else {}
        explicit_id = str(payload.get("organizationMemberId") or "")
        if explicit_id and explicit_id in directory_ids:
            assigned[user.id] = explicit_id
            used_ids.add(explicit_id)

    # 2. 이미 영구 발급되어 저장된 generatedMemberId가 있는 경우 그대로 유지 (중간 삭제 시 번호 밀림 방지)
    for user in users:
        if is_admin_account(user) or user.id in assigned:
            continue
        row = profiles_by_owner.get(user.id)
        payload = (row.payload or {}) if row else {}
        saved_id = str(payload.get("generatedMemberId") or "")
        if saved_id and saved_id not in used_ids:
            assigned[user.id] = saved_id
            used_ids.add(saved_id)

    # 3. 처음 발급되는 신규 계정은 새 member-XX를 생성하고 profile에 영구 저장
    for user in users:
        if is_admin_account(user) or user.id in assigned:
            continue
        new_id = next_generated_member_id(directory_members, used_ids)
        assigned[user.id] = new_id
        used_ids.add(new_id)
        row = profiles_by_owner.get(user.id)
        if row:
            row.payload = {**(row.payload or {}), "generatedMemberId": new_id}
        else:
            new_row = Resource(
                resource_type="profile",
                owner_id=user.id,
                payload={"generatedMemberId": new_id},
            )
            db.add(new_row)
            profiles_by_owner[user.id] = new_row
        dirty = True

    if dirty:
        db.commit()

    return assigned


def find_directory_member(member_id: str) -> dict[str, Any] | None:
    return next(
        (
            member
            for member in load_organization().get("members", [])
            if member.get("id") == member_id
        ),
        None,
    )


def find_user_for_member(db: Session, member: dict[str, Any]) -> User | None:
    mapped_users = find_explicit_users_for_member(db, member)
    if mapped_users:
        return mapped_users[0]
    return None


def find_explicit_users_for_member(db: Session, member: dict[str, Any]) -> list[User]:
    profiles = list(
        db.scalars(
            select(Resource).where(
                Resource.resource_type == "profile",
                Resource.payload["organizationMemberId"].as_string()
                == member.get("id"),
            )
        )
    )
    mapped_users = [
        user
        for profile in profiles
        if (user := db.get(User, profile.owner_id)) is not None
    ]
    if len(mapped_users) > 1:
        raise HTTPException(409, "조직도 멤버에 여러 계정이 연결되어 있습니다.")
    return mapped_users


def _profile_member_id(db: Session, user_id: int) -> str | None:
    profile = db.scalar(
        select(Resource).where(
            Resource.resource_type == "profile", Resource.owner_id == user_id
        )
    )
    if not profile or not profile.payload:
        return None
    return profile.payload.get("organizationMemberId") or profile.payload.get(
        "generatedMemberId"
    )


def get_user_by_public_id(db: Session, public_id: str) -> User | None:
    if public_id.isdecimal():
        return db.get(User, int(public_id))
    member = find_directory_member(public_id)
    if member is not None:
        return find_user_for_member(db, member)
    profile = db.scalar(
        select(Resource).where(
            Resource.resource_type == "profile",
            or_(
                Resource.payload["organizationMemberId"].as_string() == public_id,
                Resource.payload["generatedMemberId"].as_string() == public_id,
            ),
        )
    )
    if profile is not None:
        user = db.get(User, profile.owner_id)
        if user is not None:
            return user
    member_map = build_user_member_id_map(db)
    for uid, mapped_id in member_map.items():
        if mapped_id == public_id:
            return db.get(User, uid)
    return None


def get_public_user_id(db: Session, user: User) -> str:
    if is_admin_account(user):
        return str(user.id)
    member_id = _profile_member_id(db, user.id)
    if member_id and (
        find_directory_member(member_id) or MEMBER_ID_PATTERN.match(str(member_id))
    ):
        return str(member_id)
    member_map = build_user_member_id_map(db)
    if user.id in member_map:
        return member_map[user.id]
    return str(user.id)


def get_user_proposal_scopes(db: Session, user: User) -> set[str]:
    scopes: set[str] = set()
    roles = {str(role).strip().casefold() for role in (user.roles or [])}
    if roles.intersection({"pm", "po", "pm / po"}):
        scopes.add("PM / PO")
    if roles.intersection({"leader", "lead", "전공 리더"}):
        scopes.add("전공 리더")

    public_id = get_public_user_id(db, user)
    org_data = load_organization()
    member = next(
        (
            entry
            for entry in org_data.get("members", [])
            if str(entry.get("id")) == public_id
        ),
        None,
    )
    if member:
        if member.get("pmPoRoles"):
            scopes.add("PM / PO")
        if member.get("majorLead"):
            scopes.add("전공 리더")

    groups = org_data.get("organizationChart", {}).get("groups", [])
    for group in groups:
        group_name = normalize_department_name(group.get("name"), groups)
        if group_name not in {"PM / PO", "전공 리더"}:
            continue
        group_member_ids = {
            str(entry.get("memberId"))
            for entry in group.get("members", [])
            if isinstance(entry, dict)
        }
        for leader_key in ("leader", "lead"):
            leader_entry = group.get(leader_key)
            if isinstance(leader_entry, dict) and leader_entry.get("memberId"):
                group_member_ids.add(str(leader_entry["memberId"]))
        if public_id in group_member_ids:
            scopes.add(group_name)

    return scopes
