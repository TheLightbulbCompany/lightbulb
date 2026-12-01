"""Spark account facts for the admin dashboard."""

from hashlib import sha256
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
    "user_id, email, os_created_at, os_deleted_at, os_trial_started_at, os_trial_ends_at, os_voice_seconds, "
    "os_subscription_status, os_referral_days, os_referrals, os_invite_bonus_days, os_install_ids"
)


# SHA-256 digests of two deleted production test accounts with historical activity.
_HISTORICAL_TEST_ID_HASHES = frozenset(
    {
        "4152a9cd3b663b42e44ba99f360b9a5dacdb38c50628e6cd598b767648ee06c0",
        "4f4d2ce0188409ac79a02c7e3f094a4fdb241acd3cfeb85f48c021cdfa9d7c81",
    }
)


def historical_test_id_hashes() -> frozenset[str]:
    return _HISTORICAL_TEST_ID_HASHES if settings.ENVIRONMENT == "prod" else frozenset()


async def account_rows(*, consistent: bool = False, table=None) -> list[dict]:
    # ponytail: a scan is fine under ~10k rows. Add a GSI if the table grows.
    if table is None:
        table = get_table("users")
    rows: list[dict] = []
    scan_params = {"ProjectionExpression": _PROJECTION}
    if consistent:
        scan_params["ConsistentRead"] = True
    while True:
        page = await run_in_thread(table.scan, **scan_params)
        rows.extend(page.get("Items", []))
        if not (cursor := page.get("LastEvaluatedKey")):
            return rows
        scan_params["ExclusiveStartKey"] = cursor


def _is_internal(row: dict, internal_ids: frozenset[str]) -> bool:
    return row["user_id"] in internal_ids or (row.get("email") or "").lower().endswith("@thelightbulb.company")


def _matches_historical_test_id(user_id: str, hashes: frozenset[str]) -> bool:
    return bool(hashes) and sha256(user_id.encode()).hexdigest() in hashes


def is_team(user_id: str, *, email: str = "") -> bool:
    return _is_internal({"user_id": user_id, "email": email}, settings.spark_internal_user_ids) or (
        _matches_historical_test_id(user_id, historical_test_id_hashes())
    )


def install_owners(rows: list[dict]) -> dict[str, dict]:
    owners: dict[str, dict] = {}
    shared = set()
    for row in rows:
        for install_id in row.get("os_install_ids") or ():
            try:
                if not isinstance(install_id, str) or str(UUID(install_id)) != install_id:
                    continue
            except ValueError:
                continue
            if install_id in owners and owners[install_id]["user_id"] != row["user_id"]:
                shared.add(install_id)
            owners[install_id] = row
    return {install_id: row for install_id, row in owners.items() if install_id not in shared}


def excluded_distinct_ids(rows: list[dict]) -> frozenset[str]:
    internal_ids = settings.spark_internal_user_ids
    historical_hashes = historical_test_id_hashes()
    excluded = set(internal_ids)
    # Include historical and pre-account activity even if the row does not qualify as a live Spark account.
    for row in rows:
        user_id = row["user_id"]
        historical = _matches_historical_test_id(user_id, historical_hashes)
        if not historical and not _is_internal(row, internal_ids):
            continue
        if not historical:
            excluded.add(user_id)
        # PostHog already matches historical Clerk IDs by digest. Include known installs even if not aliased yet.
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
    result: list[Account] = []
    for row in rows:
        # Deletion removes os_created_at. Recreating the account restores it but keeps the free-trial tombstone.
        if "os_created_at" not in row:
            continue
        if not include_team and is_team(row["user_id"], email=row.get("email") or ""):
            continue
        if os_billing.pending(row):
            row = row | {"os_trial_ends_at": os_billing.new_trial_deadline(row, now)}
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
