from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.resource import Resource


def default_pools() -> list[dict[str, Any]]:
    return [
        {
            "id": "operation",
            "label": "운영풀",
            "amount": 0,
            "ratio": 70,
            "color": "#3182f6",
            "note": "운영 자금",
        },
        {
            "id": "reserve",
            "label": "적립풀",
            "amount": 0,
            "ratio": 30,
            "color": "#7c5cff",
            "note": "예비 자금",
        },
    ]


def normalize_pools(raw_pools: Any) -> list[dict[str, Any]]:
    """Keep only operation/reserve pools and fold legacy dividend funds into operation."""
    pools = raw_pools if isinstance(raw_pools, list) else []
    if not pools:
        return default_pools()

    defaults = {pool["id"]: pool for pool in default_pools()}
    normalized = {pool_id: dict(pool) for pool_id, pool in defaults.items()}
    saw_dividend = False
    dividend_amount = 0

    for raw_pool in pools:
        if not isinstance(raw_pool, dict):
            continue
        pool_id = raw_pool.get("id")
        if pool_id == "dividend":
            dividend_amount += int(raw_pool.get("amount", 0) or 0)
            saw_dividend = True
        elif pool_id in normalized:
            normalized[pool_id].update(raw_pool)
            normalized[pool_id]["amount"] = int(
                raw_pool.get("amount", normalized[pool_id]["amount"]) or 0
            )

    if saw_dividend:
        normalized["operation"]["amount"] += dividend_amount
        normalized["operation"]["ratio"] = 70
        normalized["reserve"]["ratio"] = 30

    return [normalized["operation"], normalized["reserve"]]


def allocate_to_pools(db: Session, amount: int) -> dict[str, int]:
    settings_row = db.scalar(
        select(Resource).where(Resource.resource_type == "finance_settings")
    )
    finance = (
        dict(settings_row.payload or {})
        if settings_row
        else {"pools": default_pools(), "flow": [], "notices": []}
    )
    pools = normalize_pools(finance.get("pools"))
    positive = [pool for pool in pools if int(pool.get("ratio", 0) or 0) > 0]
    ratio_total = sum(int(pool.get("ratio", 0) or 0) for pool in positive)
    if not positive or ratio_total <= 0:
        default_ratios = {pool["id"]: pool["ratio"] for pool in default_pools()}
        for pool in pools:
            pool["ratio"] = default_ratios[pool["id"]]
        positive = pools
        ratio_total = 100

    allocation: dict[str, int] = {}
    remaining = amount
    for index, pool in enumerate(positive):
        share = (
            remaining
            if index == len(positive) - 1
            else amount * int(pool.get("ratio", 0) or 0) // ratio_total
        )
        pool["amount"] = int(pool.get("amount", 0) or 0) + share
        allocation[str(pool["id"])] = share
        remaining -= share

    finance["pools"] = pools
    if settings_row:
        settings_row.payload = finance
    else:
        db.add(Resource(resource_type="finance_settings", owner_id=None, payload=finance))
        db.flush()
    return allocation
