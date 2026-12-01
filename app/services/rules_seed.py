import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.resource import Resource

RULES_PATH = Path(__file__).resolve().parents[1] / "data" / "rules.json"


def seed_rules(db: Session) -> None:
    payload = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    existing = db.scalar(
        select(Resource).where(
            Resource.resource_type == "rule",
            Resource.payload["title"].as_string() == payload["title"],
            Resource.payload["version"].as_string() == payload["version"],
        )
    )
    if existing is None:
        db.add(Resource(resource_type="rule", payload=payload))
        db.commit()
