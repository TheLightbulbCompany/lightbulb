"""Admin-only account history and reads of the existing Spark trace store."""

import asyncio
import gzip
import io
import json
import re
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError

from core.config import settings
from core.dynamodb import get_table, run_in_thread
from core.observability import spark_store
from core.services import posthog_admin
from core.services.ops import spark_accounts, spark_money
from core.services.ops.growth import _hogql_filter

USER_ID = r"^user_[A-Za-z0-9]+$"
DAY = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
CURSOR = r"^[0-9]{1,17}:[a-z0-9-]{1,48}$"
PAGE = 50
OBJECTS = 200
MAX_BYTES = 8 * 1024 * 1024
MICROS = 1_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Give admin reads a separate pool from store writes and DynamoDB.
_READ_POOL = ThreadPoolExecutor(max_workers=10, thread_name_prefix="spark-traces-read")

_LABELS = {
    "app_first_launch": "Installed Spark",
    "app_opened": "Opened Spark",
    "signin_completed": "Signed in",
    "onboarding_completed": "Finished setup",
    "first_conversation": "First conversation",
    "conversation_started": "Started conversation",
    "task_started": "Started task",
    "task_completed": "Completed task",
    "task_failed": "Task failed",
    "task_stopped": "Stopped task",
    "problem_raised": "Reported problem",
    "voice_session_ended": "Ended voice session",
    "payment_failed": "Payment failed",
}


async def search(email: str) -> list[dict]:
    needle = email.strip().casefold()
    if not needle:
        return []
    accounts = await spark_accounts.accounts(int(time.time()), include_team=True)
    matches = [row for row in accounts if re.fullmatch(USER_ID, row["user_id"]) and needle in row["email"].casefold()]
    return sorted(matches, key=lambda row: (row["email"].casefold() != needle, row["email"], row["user_id"]))[:25]


def _cursor(before: str | None) -> tuple[int, str] | None:
    if before is None:
        return None
    stamp, key = before.split(":")
    return int(stamp), key


async def _events(user_id: str, before: str | None) -> list | None:
    # Bind identity and cursor through one saved endpoint, without persisting user-specific SQL.
    if not re.fullmatch(USER_ID, user_id) or (before is not None and not re.fullmatch(CURSOR, before)):
        raise ValueError("invalid timeline lookup")
    at, tie = _cursor(before) or (10**17 - 1, "z")
    environment = settings.ENVIRONMENT if settings.ENVIRONMENT in ("dev", "prod") else "local"
    variable = "spark_timeline_cursor"
    args = f"splitByChar('|', {{variables.{variable}}})"
    epoch = "toUnixTimestamp64Micro(toDateTime64(timestamp, 6))"
    key = "concat('e', toString(uuid))"
    names = ", ".join(f"'{name}'" for name in _LABELS)
    sql = f"""
        select {epoch} as at_us, {key} as event_key, event,
            toString(properties.task_id), toString(properties.platform), toString(properties.app_version),
            toString(properties.reason), toString(properties.kind), toString(properties.seconds),
            toString(coalesce(properties.cost_usd, properties.amount_usd))
        from events
        where {_hogql_filter(settings.ENVIRONMENT)} and properties.product = 'spark'
          and notEmpty({args}[1]) and event in ({names}) and (
            distinct_id = {args}[1] or
            person_id in (select person_id from person_distinct_ids where distinct_id = {args}[1])
        ) and ({epoch}, {key}) < (toInt64({args}[2]), {args}[3])
        order by at_us desc, event_key desc limit {PAGE + 1}
    """
    try:
        result = await asyncio.wait_for(
            posthog_admin.endpoint(
                f"spark_{environment}_timeline",
                sql,
                timeout_s=8,
                variable=(variable, "|0|z", f"{user_id}|{at}|{tie}"),
            ),
            timeout=12,
        )
        if result["error"] or result["stubbed"]:
            return None
        return [
            (
                int(at),
                key,
                kind,
                " · ".join(
                    value
                    for value in (
                        platform,
                        version,
                        reason,
                        problem,
                        f"{seconds} s" if seconds else None,
                        f"${cost}" if cost else None,
                    )
                    if value
                ),
                task_id or None,
            )
            for at, key, kind, task_id, platform, version, reason, problem, seconds, cost in result["results"]
            if kind in _LABELS
        ]
    except (TimeoutError, ValueError, TypeError, KeyError):
        return None


def timeline_page(events: list, facts: list, before: str | None) -> tuple[list[dict], str | None]:
    cutoff = _cursor(before)
    rows = [
        (at, key, {"kind": kind, "label": _LABELS[kind], "detail": detail, "task_id": task_id})
        for at, key, kind, detail, task_id in events
    ] + [(at, key, {"kind": kind, "label": label, "detail": detail}) for at, key, kind, label, detail in facts]
    rows = sorted((row for row in rows if cutoff is None or row[:2] < cutoff), key=lambda row: row[:2], reverse=True)
    page = [{"at": (EPOCH + timedelta(microseconds=at)).isoformat(), **item} for at, _, item in rows[:PAGE]]
    if len(rows) <= PAGE:
        return page, None
    at, key, _ = rows[PAGE - 1]
    return page, f"{at}:{key}"


async def person(user_id: str, before: str | None) -> dict | None:
    now = datetime.now(UTC)
    row = (await run_in_thread(get_table("users").get_item, Key={"user_id": user_id}, ConsistentRead=True)).get("Item")
    accounts = spark_accounts.accounts_from_rows([row] if row else [], int(now.timestamp()), include_team=True)
    if not accounts:
        return None

    async def stripe_snapshot():
        try:
            return await asyncio.wait_for(spark_money.stripe_facts(now), timeout=20)
        except TimeoutError:
            return None

    events, stripe = await asyncio.gather(_events(user_id, before), stripe_snapshot())
    facts = [(accounts[0]["created"] * MICROS, "a0", "account", "Created Spark account", "")]
    if started := row.get("os_trial_started_at"):
        facts.append((int(started) * MICROS, "a1", "trial", "Started trial", ""))
    billing = None
    if stripe is not None:
        subs = [sub for sub in stripe.subscriptions if sub["user_id"] == user_id]
        current = max(subs, key=lambda sub: (sub["status"] in spark_money.LIVE, sub["started"]), default=None)
        payments = [
            {"at": inv["paid_at"], "amount_usd": inv["amount_usd"]}
            for inv in stripe.invoices
            if inv["user_id"] == user_id
        ]
        refunds = [
            {"at": refund["at"], "amount_usd": refund["amount_usd"]}
            for refund in stripe.refunds
            if refund["user_id"] == user_id
        ]
        payments.sort(key=lambda item: (item["at"], item["amount_usd"]), reverse=True)
        refunds.sort(key=lambda item: (item["at"], item["amount_usd"]), reverse=True)
        billing = {"status": current["status"] if current else "none", "payments": payments}
        for prefix, amounts, label in (("s", payments, "Payment received"), ("r", refunds, "Refund issued")):
            duplicates = Counter()
            for amount in amounts:
                stamp, usd = amount["at"], amount["amount_usd"]
                duplicates[stamp, usd] += 1
                key = f"{prefix}{round(usd * 100)}-{duplicates[stamp, usd]}"
                facts.append((stamp * MICROS, key, "payment", label, f"US${usd:.2f}"))
        if current:
            facts.append((current["started"] * MICROS, "b0", "subscription", "Started subscription", ""))
    timeline, next_before = timeline_page(events or [], facts, before)
    return {
        "account": accounts[0],
        "stripe": billing,
        "timeline": timeline,
        "next_before": next_before,
        "events_available": events is not None,
    }


def _scalar(value: dict, key: str):
    return value.get(key, {}).get("stringValue")


def _fields(values: list) -> dict:
    return {value["key"]: value["value"] for value in values}


def _message(value: dict, key: str) -> str | None:
    messages = value.get(key, {}).get("arrayValue", {}).get("values", [])
    parts = [
        _scalar(_fields(part["kvlistValue"]["values"]), "content")
        for message in messages
        for part in _fields(message["kvlistValue"]["values"])["parts"]["arrayValue"]["values"]
    ]
    return "\n".join(part for part in parts if part) or None


def _duration(span: dict) -> float:
    return max(0, int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"])) / 1_000_000


def _task(root: dict, spans: list[dict]) -> dict:
    attrs = _fields(root.get("attributes", []))
    started = int(root["startTimeUnixNano"])
    children = []
    for span in spans:
        if span is root or span["traceId"] != root["traceId"]:
            continue
        fields = _fields(span.get("attributes", []))
        error = _scalar(fields, "error.type")
        if span.get("status", {}).get("code") == 2:
            error = (_scalar(fields, "gen_ai.tool.call.result") or error or "Step failed")[:120]
        children.append(
            {
                "name": span["name"],
                "kind": _scalar(fields, "spark.kind") or _scalar(fields, "gen_ai.operation.name") or span["name"],
                "start_ms": (int(span["startTimeUnixNano"]) - started) / 1_000_000,
                "duration_ms": _duration(span),
                "tool": _scalar(fields, "gen_ai.tool.name"),
                "error": error,
            }
        )
    return {
        "task_id": _scalar(attrs, "spark.task_id") or root["traceId"],
        "started": (EPOCH + timedelta(microseconds=started // 1000)).isoformat(),
        "duration_ms": _duration(root),
        "request": _message(attrs, "gen_ai.input.messages"),
        "answer": _message(attrs, "gen_ai.output.messages"),
        "spans": sorted(children, key=lambda child: child["start_ms"]),
    }


def parse_object(raw: bytes, object_id: str) -> list[dict]:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            body = stream.read(MAX_BYTES + 1)
        if not body.strip() or len(body) > MAX_BYTES:
            raise ValueError("invalid trace size")
        tasks = []
        for line in body.splitlines():
            if not line.strip():
                continue
            spans = [
                span
                for resource in json.loads(line)["resourceSpans"]
                for scope in resource["scopeSpans"]
                for span in scope["spans"]
            ]
            if not spans:
                raise ValueError("empty export")
            tasks.extend(
                _task(span, spans)
                for span in spans
                if span["name"] == "invoke_agent spark" and not span.get("parentSpanId")
            )
        return tasks
    except (OSError, EOFError, zlib.error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # Object keys have UUIDs, since a corrupt body cannot supply a task ID.
        return [{"task_id": object_id, "error": "unreadable"}]


def _read_object(key: str) -> list[dict]:
    object_id = key.rsplit("/", 1)[-1].removesuffix(".jsonl.gz")
    try:
        response = spark_store._client().get_object(Bucket=spark_store.store_bucket(), Key=key)
        with response["Body"] as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("invalid trace size")
        return parse_object(raw, object_id)
    except (BotoCoreError, ClientError, OSError, ValueError):
        return [{"task_id": object_id, "error": "unreadable"}]


def _list(prefix: str, limit: int, **options) -> dict:
    return spark_store._client().list_objects_v2(
        Bucket=spark_store.store_bucket(), Prefix=prefix, MaxKeys=limit, **options
    )


async def _read_keys(keys: list[str]) -> list[dict]:
    loop = asyncio.get_running_loop()
    tasks = {}
    for offset in range(0, len(keys), 10):
        batch = await asyncio.gather(
            *(loop.run_in_executor(_READ_POOL, _read_object, key) for key in keys[offset : offset + 10])
        )
        for task in (task for items in batch for task in items):
            previous = tasks.get(task["task_id"])
            if previous is None or len(task.get("spans", [])) > len(previous.get("spans", [])):
                tasks[task["task_id"]] = task
    return sorted(tasks.values(), key=lambda task: task.get("started", ""), reverse=True)


async def traces(user_id: str, day: str) -> list[dict]:
    page = await asyncio.get_running_loop().run_in_executor(_READ_POOL, _list, f"data/traces/{user_id}/{day}/", OBJECTS)
    return await _read_keys([item["Key"] for item in page.get("Contents", [])])


async def _recent_keys(today: date, excluded: frozenset[str]) -> tuple[list[str], bool]:
    # The store is partitioned by person first. Bound prefix calls as well as object reads.
    loop = asyncio.get_running_loop()
    people = await loop.run_in_executor(_READ_POOL, lambda: _list("data/traces/", 28, Delimiter="/"))
    capped = people.get("IsTruncated", False)
    prefixes = [
        item["Prefix"] for item in people.get("CommonPrefixes", []) if item["Prefix"].split("/")[-2] not in excluded
    ]
    keys = []
    for offset in range(7):
        day = today - timedelta(days=offset)
        pages = await asyncio.gather(
            *(loop.run_in_executor(_READ_POOL, _list, f"{prefix}{day}/", OBJECTS) for prefix in prefixes)
        )
        day_keys = [item for page in pages for item in page.get("Contents", [])]
        # Within the days we sampled, prefer recently uploaded objects across people.
        day_keys.sort(key=lambda item: item["LastModified"], reverse=True)
        keys.extend(item["Key"] for item in day_keys[: OBJECTS - len(keys)])
        capped |= any(page.get("IsTruncated", False) for page in pages)
        if len(keys) == OBJECTS:
            return keys, True
    return keys, capped


_tool_lock = asyncio.Lock()
_tool_cache: dict[bool, tuple[float, dict]] = {}


async def top_tools(include_team: bool) -> dict:
    async with _tool_lock:
        if (cached := _tool_cache.get(include_team)) and cached[0] > time.monotonic():
            return cached[1]
        excluded = (
            frozenset() if include_team else spark_accounts.excluded_distinct_ids(await spark_accounts.account_rows())
        )
        keys, capped = await _recent_keys(datetime.now(UTC).date(), excluded)
        tasks = await _read_keys(keys)
        counts = Counter(
            span["tool"] for task in tasks for span in task.get("spans", []) if span["kind"] == "tool" and span["tool"]
        )
        result = {
            "tools": [
                {"name": name, "count": count}
                for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:10]
            ],
            "partial": capped or any("error" in task for task in tasks),
        }
        _tool_cache[include_team] = (time.monotonic() + 900, result)
        return result
