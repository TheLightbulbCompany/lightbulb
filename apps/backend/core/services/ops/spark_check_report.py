"""Read the latest aggregate reconciliation from the Spark store."""

import asyncio
import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from core.config import settings
from core.observability import spark_store

logger = logging.getLogger(__name__)

_PREFIX = "data/checks/"
_KEY = re.compile(r"data/checks/\d{4}-\d{2}-\d{2}\.json")
_NAMES = frozenset(
    {"Paying people", "Revenue yesterday", "Voice cost yesterday", "Voice seconds", "Outside accounts", "Dev leak"}
)
_UNAVAILABLE_SOURCES = frozenset(
    {
        "DynamoDB",
        "Stripe",
        "PostHog revenue",
        "OpenAI Costs API bucket",
        "PostHog voice cost",
        "PostHog voice seconds",
        "PostHog account history",
        "PostHog environment counts",
    }
)
_EXACT_EXPLANATIONS = frozenset(
    {
        "PostHog voice history does not cover a recorded trial reset.",
        "PostHog payments and Stripe paid invoices or refunds differ before netting.",
        "DynamoDB and PostHog outside account identities differ after applying the rollout baseline.",
        "DynamoDB and PostHog do not establish complete voice-session coverage for the UTC day.",
        "Voice session billing cannot be assigned to a UTC day.",
        "Source data unavailable for comparison",
    }
)
_AGGREGATE_EXPLANATIONS = re.compile(
    r"(?:[0-9,]+ voice closes? lacked pricing from reported GPT-Live usage\."
    r"|DynamoDB and PostHog voice seconds differ for [0-9,]+ current Spark accounts after resets\."
    r"|Shared PostHog project contains [0-9,]+ Spark events tagged outside prod and [0-9,]+ with no environment\.)"
)
_MAX_BYTES = 16_384
_READ_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="spark-checks-read")
FRESH_FOR = timedelta(hours=36)


def _safe_explanation(detail: object) -> str | None:
    if not isinstance(detail, str) or len(detail) > 200:
        return None
    if detail in _EXACT_EXPLANATIONS or _AGGREGATE_EXPLANATIONS.fullmatch(detail):
        return detail
    sources, _, counts = detail.partition(". ")
    allowed = all(
        source.endswith(" unavailable") and source.removesuffix(" unavailable") in _UNAVAILABLE_SOURCES
        for source in sources.split(", ")
    )
    if allowed and (not counts or _AGGREGATE_EXPLANATIONS.fullmatch(counts)):
        return detail
    return None


def _read_latest():
    s3 = spark_store._client()
    bucket = spark_store.store_bucket()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=_PREFIX)
    key = max(
        (obj["Key"] for page in pages for obj in page.get("Contents", []) if _KEY.fullmatch(obj["Key"])),
        default=None,
    )
    if key is None:
        return None

    with s3.get_object(Bucket=bucket, Key=key)["Body"] as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("nightly check report too large")
    report = json.loads(raw)
    stamp = datetime.fromisoformat(report["ran_at"])
    if stamp.utcoffset() is None or key != f"{_PREFIX}{report['day']}.json":
        raise ValueError("invalid nightly check report metadata")

    checks = {}
    for row in report["checks"]:
        name, ok = row["name"], row["ok"]
        if name not in _NAMES or name in checks or (ok is not None and type(ok) is not bool):
            raise ValueError("invalid nightly check")
        summary = {"name": name, "ok": ok}
        for field in ("ours", "theirs"):
            value = row[field]
            if value is None and ok is None:
                summary[field] = None
            elif type(value) in (float, int) and math.isfinite(value):
                summary[field] = value
            else:
                raise ValueError("invalid nightly check amount")
        if ok is not True and (explanation := _safe_explanation(row.get("detail"))):
            summary["explanation"] = explanation
        checks[name] = summary
    if checks.keys() != _NAMES:
        raise ValueError("incomplete nightly check report")
    return stamp, list(checks.values())


def is_stale(checked_at: str, now: datetime) -> bool:
    return now - datetime.fromisoformat(checked_at) > FRESH_FOR


async def latest(now: datetime) -> dict | None:
    if settings.ENVIRONMENT != "prod":
        return None
    try:
        async with asyncio.timeout(4):
            result = await asyncio.get_running_loop().run_in_executor(_READ_POOL, _read_latest)
        if result is None:
            return {"ran_at": None, "stale": True, "checks": []}
        stamp, checks = result
        if stamp > now:
            raise ValueError("nightly check timestamp is in the future")
        return {"ran_at": stamp.isoformat(), "checks": checks}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Nightly Spark check report unavailable: %s", type(exc).__name__)
        return {"ran_at": None, "stale": True, "checks": [], "unavailable": True}
