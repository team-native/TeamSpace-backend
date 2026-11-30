import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select

from app.db.session import SessionLocal
from app.models.resource import Resource
from app.models.user import User

PRIVATE_RESOURCE_TYPES = {
    "profile",
    "notification",
    "notification_settings",
    "password_reset",
    "push_token",
    "push_subscription",
    "event_reminder",
}


def main() -> None:
    email = input("Email of account to delete: ").strip().casefold()
    if not email:
        raise SystemExit("Email is required.")

    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(func.lower(User.email) == email).with_for_update()
        )
        if user is None:
            raise SystemExit("No account found with that email.")

        is_admin = any(
            str(role).strip().casefold() == "admin" for role in user.roles or []
        )
        if is_admin:
            other_admin_exists = any(
                candidate.id != user.id
                and any(
                    str(role).strip().casefold() == "admin"
                    for role in candidate.roles or []
                )
                for candidate in db.scalars(select(User).with_for_update())
            )
            if not other_admin_exists:
                raise SystemExit("Cannot delete the last admin account.")

        print(f"Account: {user.name} <{user.email}>")
        confirmation = input("Type the email again to permanently delete it: ")
        if confirmation.strip().casefold() != user.email.casefold():
            raise SystemExit("Email did not match. Nothing was deleted.")

        for record in db.scalars(
            select(Resource).where(Resource.owner_id == user.id)
        ):
            if record.resource_type in PRIVATE_RESOURCE_TYPES:
                db.delete(record)
            else:
                record.owner_id = None

        db.delete(user)
        db.commit()
    print(f"Deleted user: {email}")


if __name__ == "__main__":
    main()
