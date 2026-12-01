"""Spark account facts for the admin dashboard."""

from typing import TypedDict
from uuid import UUID

from core.config import settings
from core.dynamodb import get_table, run_in_thread
from core.services import os_billing


class Account(TypedDict):
    user_id: str
    email: str
    created: int
    status: str
    trial_ends: int | None
    voice_s: int
    paying: bool


_PROJECTION = (
    "user_id, email, os_created_at, os_deleted_at, os_trial_ends_at, os_voice_seconds, "
    "os_subscription_status, os_referral_days, os_referrals, os_invite_bonus_days, os_install_ids"
)


async def account_rows() -> list[dict]:
    # ponytail: a scan is fine under ~10k rows. Add a GSI if the table grows.
    table = get_table("users")
    rows: list[dict] = []
    scan_params = {"ProjectionExpression": _PROJECTION}
    while True:
        page = await run_in_thread(table.scan, **scan_params)
        rows.extend(page.get("Items", []))
        if not (cursor := page.get("LastEvaluatedKey")):
            return rows
        scan_params["ExclusiveStartKey"] = cursor


def _is_internal(row: dict, internal_ids: frozenset[str]) -> bool:
    return row["user_id"] in internal_ids or (row.get("email") or "").lower().endswith("@thelightbulb.company")


def excluded_distinct_ids(rows: list[dict]) -> frozenset[str]:
    internal_ids = settings.spark_internal_user_ids
    excluded = set(internal_ids)
    # Include historical and pre-account activity even if the row does not qualify as a live Spark account.
    for row in rows:
        if not _is_internal(row, internal_ids):
            continue
        excluded.add(row["user_id"])
        install_ids = row.get("os_install_ids")
        if not isinstance(install_ids, set):
            continue
        for install_id in install_ids:
            try:
                if isinstance(install_id, str) and str(UUID(install_id)) == install_id:
                    excluded.add(install_id)
            except ValueError:
                continue
    return frozenset(excluded)


def accounts_from_rows(rows: list[dict], now: int, include_team: bool = False) -> list[Account]:
    internal_ids = settings.spark_internal_user_ids
    result: list[Account] = []
    for row in rows:
        if "os_created_at" not in row or "os_deleted_at" in row:
            continue
        if not include_team and _is_internal(row, internal_ids):
            continue
        trial_ends = row.get("os_trial_ends_at")
        # A row with no trial deadline has no free access. Billing still grants live and team access.
        status_row = row if trial_ends is not None else row | {"os_trial_ends_at": now}
        result.append(
            Account(
                user_id=row["user_id"],
                email=row.get("email") or "",
                created=int(row["os_created_at"]),
                status=os_billing.status(status_row, now),
                trial_ends=int(trial_ends) if trial_ends is not None else None,
                voice_s=int(row.get("os_voice_seconds", 0)),
                paying=row.get("os_subscription_status") in ("active", "past_due"),
            )
        )
    return result


async def accounts(now: int, include_team: bool = False) -> list[Account]:
    return accounts_from_rows(await account_rows(), now, include_team)
