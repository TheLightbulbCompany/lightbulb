"""Spark's included brain: one OpenRouter key per person, on our account, with a spending limit OpenRouter enforces.

The key's `limit` has no reset, so it works as a running balance that only this module moves. The people's state is
a few `os_brain_*` attributes on their users row (so an account deletion removes them): `os_brain_key_hash`,
`os_brain_key_enc` (the key, KMS-encrypted with the user id as context; only POST /os/brain-key ever returns it),
`os_brain_period` (YYYY-MM UTC), `os_brain_period_start_usage` (the key's `usage` when the period began),
`os_brain_included_usd` (this period's included amount: trial or monthly) and `os_brain_topup_left`.

    limit = period_start_usage + included + topup_left

Included is spent before top-ups. A new month is noticed the next time the key is asked for (no job): top-ups
shrink by what was spent beyond the included amount, and the period restarts at the key's current usage. Every call
compares the stored state and the key itself, so a failed PATCH or a missed webhook heals on the next call."""

import asyncio
import base64
import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import httpx
from botocore.exceptions import BotoCoreError, ClientError

from core.config import settings
from core.dynamodb import get_table, run_in_thread

logger = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1/keys"
_transport: httpx.AsyncBaseTransport | None = None  # tests swap in httpx.MockTransport
_kms = None
_PERIOD = "os_brain_period"
_START = "os_brain_period_start_usage"
_INCLUDED = "os_brain_included_usd"
_TOPUP = "os_brain_topup_left"
_STATE = (_PERIOD, _START, _INCLUDED, _TOPUP)
# openrouter.ai/api/v1/models, openai/gpt-6.1-terra, 2026-12-03. Keep in step with SPARK_BRAIN_MODEL.
CONTEXT_WINDOW = 1_050_000
PEEK_TIMEOUT_S = 2  # the account read waits no longer than this for OpenRouter


class BrainUnavailable(Exception):
    """Not configured, or OpenRouter or KMS failed: the route answers 503 `brain_unavailable`."""


def configured() -> bool:
    # CDK seeds the secret with a random non-sk-or- value; that counts as unset.
    return settings.OPENROUTER_MANAGEMENT_KEY.startswith("sk-or-")


def allowance(status: str) -> float:
    """What the person's status includes each month, in model dollars: nothing once ended."""
    return {"trial": settings.SPARK_BRAIN_TRIAL_USD, "active": settings.SPARK_BRAIN_MONTHLY_USD}.get(status, 0.0)


def period_of(now: int) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")


def renews_at(now: int) -> str:
    d = datetime.fromtimestamp(now, timezone.utc)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return datetime(year, month, 1, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def settle(state: dict, usage: float, period: str, included_now: float) -> dict:
    """The person's state and the key's limit after this call. `state` has the four stored values. A new period
    charges what was spent beyond the included amount to the top-ups and restarts at `usage`; within a period the
    included amount only rises (trial to subscribed). Top-ups survive a period unless spent."""
    start, included, topup = state[_START], state[_INCLUDED], state[_TOPUP]
    if state[_PERIOD] != period:
        topup = max(0.0, topup - max(0.0, (usage - start) - included))
        start, included = usage, included_now
    else:
        included = max(included, included_now)
    return {_PERIOD: period, _START: start, _INCLUDED: included, _TOPUP: topup, "limit": start + included + topup}


def left_pct(state: dict, usage: float) -> int:
    total = max(state[_INCLUDED] + state[_TOPUP], 0.01)
    return min(100, max(0, round(100 * max(0.0, state["limit"] - usage) / total)))


def _users():
    return get_table("users")


async def _row(user_id: str) -> dict:
    return (await run_in_thread(_users().get_item, Key={"user_id": user_id}, ConsistentRead=True)).get("Item") or {}


def _dec(v: float) -> Decimal:
    return Decimal(str(round(v, 6)))


def _stored(row: dict) -> dict:
    return {k: float(row[k]) if k != _PERIOD else row[k] for k in _STATE}


async def _call(method: str, hash_: str = "", **body) -> dict:
    """One OpenRouter key call with the management key. Any failure is BrainUnavailable; a key already gone on
    DELETE is success. Never logs the response: a create returns the key."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), transport=_transport) as http:
            r = await http.request(
                method,
                f"{API}/{hash_}".rstrip("/"),
                headers={"Authorization": f"Bearer {settings.OPENROUTER_MANAGEMENT_KEY}"},
                json=body or None,
            )
        if method == "DELETE" and r.status_code == 404:
            return {}
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("openrouter %s key failed: %s", method, type(e).__name__)
        raise BrainUnavailable from e


def _kms_client():
    global _kms
    if _kms is None:
        _kms = boto3.client("kms", region_name=settings.AWS_REGION)
    return _kms


async def _encrypt(user_id: str, key: str) -> str:
    try:
        out = await run_in_thread(
            _kms_client().encrypt,
            KeyId=settings.KMS_KEY_ARN,
            Plaintext=key.encode(),
            EncryptionContext={"user_id": user_id},
        )
    except (ClientError, BotoCoreError) as e:
        logger.warning("brain key encrypt failed: %s", type(e).__name__)
        raise BrainUnavailable from e
    return base64.b64encode(out["CiphertextBlob"]).decode()


async def _decrypt(user_id: str, blob: str) -> str:
    try:
        out = await run_in_thread(
            _kms_client().decrypt, CiphertextBlob=base64.b64decode(blob), EncryptionContext={"user_id": user_id}
        )
    except (ClientError, BotoCoreError) as e:
        logger.warning("brain key decrypt failed: %s", type(e).__name__)
        raise BrainUnavailable from e
    return out["Plaintext"].decode()


def _numbers(key: dict) -> tuple[float, float]:
    """The key's (usage, limit) from OpenRouter's answer; anything else is BrainUnavailable, not a 500."""
    try:
        return float(key["usage"]), float(key.get("limit") or 0)
    except (KeyError, TypeError, ValueError) as e:
        raise BrainUnavailable from e


async def _create(user_id: str, status: str, now: int) -> dict:
    """The person's first key. Two concurrent first calls may each create one at OpenRouter; the conditional write
    keeps the first, and the loser's key is deleted. Returns the stored row."""
    included = allowance(status)
    body = {"name": f"spark-{settings.ENVIRONMENT or 'dev'}-{user_id}", "limit": included}
    if settings.OPENROUTER_WORKSPACE_ID:
        body["workspace_id"] = settings.OPENROUTER_WORKSPACE_ID
    made = await _call("POST", **body)
    hash_, key = (made.get("data") or {}).get("hash"), made.get("key")
    if not (hash_ and key):
        raise BrainUnavailable
    try:
        written = await run_in_thread(
            _users().update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET os_brain_key_hash = :h, os_brain_key_enc = :e, os_brain_period = :p, "
            "os_brain_period_start_usage = :z, os_brain_included_usd = :i, "
            "os_brain_topup_left = if_not_exists(os_brain_topup_left, :z)",
            # os_deleted_at: an account deletion that has begun must not get a key it will not delete at OpenRouter.
            ConditionExpression="attribute_exists(os_trial_ends_at) AND attribute_not_exists(os_brain_key_hash) "
            "AND attribute_not_exists(os_deleted_at)",
            ExpressionAttributeValues={
                ":h": hash_,
                ":e": await _encrypt(user_id, key),
                ":p": period_of(now),
                ":z": Decimal(0),
                ":i": _dec(included),
            },
            ReturnValues="ALL_NEW",
        )
        return written["Attributes"]
    except (ClientError, BrainUnavailable) as e:  # a key that was never stored must not stay usable
        await _call("DELETE", hash_)
        if isinstance(e, ClientError) and e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            row = await _row(user_id)
            if row.get("os_brain_key_hash"):
                return row
        raise BrainUnavailable from e  # no account row, or the write failed


async def reconcile(user_id: str, row: dict, status_of: Callable[[dict], str], now: int) -> tuple[dict, float]:
    """Move the stored state and the key onto what the row's status (`status_of(row)`) and `now` say, writing only
    what differs: the state to the row (conditional on what was read, so a concurrent top-up is never overwritten)
    and the limit and `disabled` to OpenRouter. Returns the new state and the key's usage.

    A turn-on re-reads the row after its PATCH: a cancellation writes its status before it turns the key off, so a
    request that read the old status either sees the new one here or its PATCH lands before the cancellation's."""
    for _ in range(3):
        status = status_of(row)
        key = (await _call("GET", row["os_brain_key_hash"])).get("data") or {}
        usage, key_limit = _numbers(key)
        old = _stored(row)
        new = settle(old, usage, period_of(now), allowance(status))
        if {k: new[k] for k in _STATE} != old:
            try:
                await run_in_thread(
                    _users().update_item,
                    Key={"user_id": user_id},
                    UpdateExpression="SET os_brain_period = :p, os_brain_period_start_usage = :s, "
                    "os_brain_included_usd = :i, os_brain_topup_left = :t",
                    ConditionExpression="os_brain_period = :op AND os_brain_period_start_usage = :os AND "
                    "os_brain_included_usd = :oi AND os_brain_topup_left = :ot",
                    ExpressionAttributeValues={
                        ":p": new[_PERIOD],
                        ":s": _dec(new[_START]),
                        ":i": _dec(new[_INCLUDED]),
                        ":t": _dec(new[_TOPUP]),
                        ":op": row[_PERIOD],
                        ":os": row[_START],
                        ":oi": row[_INCLUDED],
                        ":ot": row[_TOPUP],
                    },
                )
            except ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                row = await _row(user_id)  # a top-up landed: settle again from the new row
                continue
        patch = {}
        if abs(new["limit"] - key_limit) > 1e-6:
            patch["limit"] = round(new["limit"], 6)
        if bool(key.get("disabled")) != (status == "ended"):
            patch["disabled"] = status == "ended"
        if patch:
            await _call("PATCH", row["os_brain_key_hash"], **patch)
        if patch.get("disabled") is False and _ended(await _row(user_id), status_of):
            await _call("PATCH", row["os_brain_key_hash"], disabled=True)
            raise BrainUnavailable  # ended while this ran
        return new, usage
    raise BrainUnavailable


def _ended(row: dict, status_of: Callable[[dict], str]) -> bool:
    return not row.get("os_trial_ends_at") or row.get("os_deleted_at") is not None or status_of(row) == "ended"


async def issue(user_id: str, row: dict, status_of: Callable[[dict], str], now: int) -> dict:
    """What POST /os/brain-key returns, less the top-up link: the person's key (created on first use), the model
    and its catalog entry, and the brain time left. The row's status is `trial` or `active`."""
    if not row.get("os_brain_key_hash"):
        row = await _create(user_id, status_of(row), now)
    state, usage = await reconcile(user_id, row, status_of, now)
    return {
        "key": await _decrypt(user_id, row["os_brain_key_enc"]),
        "model": settings.SPARK_BRAIN_MODEL,
        "catalog": catalog(),
        "leftPct": left_pct(state, usage),
        "renewsAt": renews_at(now),
    }


async def peek(row: dict, status: str, now: int) -> dict | None:
    """`{leftPct, renewsAt}` for the account read; None when the person has no key yet, or OpenRouter cannot say in
    PEEK_TIMEOUT_S. Reads only: it creates nothing and writes nothing."""
    if not (configured() and row.get("os_brain_key_hash")):
        return None
    try:
        async with asyncio.timeout(PEEK_TIMEOUT_S):
            usage, _ = _numbers((await _call("GET", row["os_brain_key_hash"])).get("data") or {})
    except (BrainUnavailable, TimeoutError):
        return None
    return {
        "leftPct": left_pct(settle(_stored(row), usage, period_of(now), allowance(status)), usage),
        "renewsAt": renews_at(now),
    }


async def disable(row: dict) -> None:
    """Stop the key spending (trial or subscription ended). Best effort: the next call to `reconcile` repeats it."""
    if configured() and row.get("os_brain_key_hash"):
        try:
            await _call("PATCH", row["os_brain_key_hash"], disabled=True)
        except BrainUnavailable:
            pass


async def delete(row: dict) -> None:
    """Delete the key at OpenRouter (account deletion). A failure raises BrainUnavailable so the deletion is retried;
    with no management key there is nothing to call, so the deletion goes on (the key stays capped and, once
    the trial or subscription ends, disabled)."""
    if not row.get("os_brain_key_hash"):
        return
    if not configured():
        logger.warning("brain key %s not deleted: OpenRouter is not configured", row["os_brain_key_hash"])
        return
    await _call("DELETE", row["os_brain_key_hash"])


async def add_topup(user_id: str, session_id: str, packs: int) -> dict | None:
    """Add a paid Checkout session's packs to the person's top-up balance and return their row, or None when this
    session was already credited or the person has no account. Once per session however often the event arrives:
    the ADD is conditional on the session not being in `os_brain_topup_sessions`.
    ponytail: the set grows by one id per purchase (a few a year); prune it if anyone ever buys thousands."""
    try:
        return (
            await run_in_thread(
                _users().update_item,
                Key={"user_id": user_id},
                UpdateExpression="ADD os_brain_topup_left :usd, os_brain_topup_sessions :sid",
                ConditionExpression="attribute_exists(os_trial_ends_at) AND attribute_not_exists(os_deleted_at) AND "
                "(attribute_not_exists(os_brain_topup_sessions) OR NOT contains(os_brain_topup_sessions, :s))",
                ExpressionAttributeValues={
                    ":usd": _dec(packs * settings.SPARK_BRAIN_PACK_USD),
                    ":sid": {session_id},
                    ":s": session_id,
                },
                ReturnValues="ALL_NEW",
            )
        )["Attributes"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return None


def catalog() -> dict:
    """The one Codex model-catalog entry the engine writes to models.json, so Codex knows the model takes images and
    its real context window."""
    if settings.SPARK_BRAIN_CATALOG_JSON:
        return json.loads(settings.SPARK_BRAIN_CATALOG_JSON)
    return {
        "slug": settings.SPARK_BRAIN_MODEL,
        "display_name": "Spark's brain",
        "description": "Included with Spark.",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": e, "description": e} for e in ("low", "medium", "high")],
        "shell_type": "unified_exec",
        "visibility": "list",
        "supported_in_api": True,
        "priority": 1,
        "context_window": CONTEXT_WINDOW,
        "max_context_window": CONTEXT_WINDOW,
        "effective_context_window_percent": 95,
        "input_modalities": ["text", "image"],
        "apply_patch_tool_type": "freeform",
        "truncation_policy": {"mode": "tokens", "limit": 10000},
    }
