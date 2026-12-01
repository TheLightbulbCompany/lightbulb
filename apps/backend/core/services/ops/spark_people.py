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
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import zip_longest

from botocore.exceptions import BotoCoreError, ClientError

from core.config import settings
from core.dynamodb import get_table, run_in_thread
from core.observability import spark_store
from core.services import posthog_admin
from core.services.ops import spark_accounts, spark_money
from core.services.ops.growth import _hogql_filter

USER_ID = r"^user_[A-Za-z0-9]+$"
TASK_ID = r"^[A-Za-z0-9_-]{1,128}$"
INSTALL_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
DAY = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
CURSOR = r"^[0-9]{1,17}:[a-z0-9-]{1,48}$"
PAGE = 50
OBJECTS = 200
MAX_INSTALLS = 200
MAX_SPANS = 200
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


async def search(email: str, include_team: bool = False) -> list[dict]:
    needle = email.strip().casefold()
    if not needle:
        return []
    accounts = await spark_accounts.accounts(int(time.time()), include_team=include_team)
    matches = [row for row in accounts if re.fullmatch(USER_ID, row["user_id"]) and needle in row["email"].casefold()]
    return sorted(matches, key=lambda row: (row["email"].casefold() != needle, row["email"], row["user_id"]))[:25]


def _cursor(before: str | None) -> tuple[int, str] | None:
    if before is None:
        return None
    stamp, key = before.split(":")
    return int(stamp), key


_DURATION_BUCKETS = {
    "lt10": "Under 10 s",
    "lt30": "10–29 s",
    "lt120": "30–119 s",
    "lt600": "2 min to under 10 min",
    "gte600": "10 min or longer",
}


async def _timeline_installs(user_id: str, known: list[str]) -> tuple[list[str], str | None]:
    environment = settings.ENVIRONMENT if settings.ENVIRONMENT in ("dev", "prod") else "local"
    variable = "spark_timeline_owner"
    args = f"splitByChar('|', {{variables.{variable}}})"
    uid = f"{args}[1]"
    # Check raw Clerk IDs as well as current aliases. PostHog can reject a competing alias,
    # and the users table can omit a claimant once its install set fills. Check retained
    # claims across environments because they share a PostHog project and alias namespace.
    sql = f"""
        with other_people as (
            select person_id from person_distinct_ids
            where startsWith(distinct_id, 'user_') and distinct_id != {uid}
        ), candidates as (
            select distinct_id as install_id from person_distinct_ids
            where person_id in (select person_id from person_distinct_ids where distinct_id = {uid})
            union all
            select arrayJoin(splitByChar(',', {args}[2])) as install_id
        )
        select distinct install_id from candidates
        where match(install_id, '{INSTALL_ID}')
          and install_id not in (
            select distinct_id from person_distinct_ids where person_id in (select person_id from other_people)
          )
          and install_id not in (
            select claimed from (
                select if(event = '$create_alias', toString(properties.alias), toString(properties.install_id)) as claimed
                from events
                where distinct_id != {uid}
                  and (event = '$create_alias' or (properties.product = 'spark' and startsWith(distinct_id, 'user_')))
            ) where claimed in (select install_id from candidates)
          )
        order by install_id limit {MAX_INSTALLS + 1}
    """
    try:
        result = await asyncio.wait_for(
            posthog_admin.endpoint(
                f"spark_{environment}_timeline_installs",
                sql,
                timeout_s=8,
                variable=(variable, "|", f"{user_id}|{','.join(known)}"),
            ),
            timeout=12,
        )
        if result["error"] or result["stubbed"]:
            return [], result["error"] or "unconfigured"
        if len(result["results"]) > MAX_INSTALLS:
            return [], "install_ownership_limit"
        installs = [install for (install,) in result["results"]]
        if any(not re.fullmatch(INSTALL_ID, install) for install in installs):
            return [], "invalid_response"
        return installs, None
    except TimeoutError:
        return [], "timeout"
    except (ValueError, TypeError, KeyError):
        return [], "invalid_response"


async def _events(user_id: str, before: str | None, install_ids: list[str]) -> tuple[list, str | None]:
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
            toString(coalesce(properties.cost_usd, properties.amount_usd)), toString(properties.priced),
            toString(properties.seconds_bucket), toString(properties.seconds_total)
        from events
        where {_hogql_filter(settings.ENVIRONMENT)} and properties.product = 'spark'
          and notEmpty({args}[1]) and event in ({names}) and (
            distinct_id = {args}[1] or
            (event in ('app_first_launch', 'app_opened') and distinct_id = toString(properties.install_id)
             and has(splitByChar(',', {args}[4]), distinct_id))
        ) and ({epoch}, {key}) < (toInt64({args}[2]), {args}[3])
        order by at_us desc, event_key desc limit {PAGE + 1}
    """
    try:
        result = await asyncio.wait_for(
            posthog_admin.endpoint(
                f"spark_{environment}_timeline",
                sql,
                timeout_s=8,
                variable=(variable, "|0|z|", f"{user_id}|{at}|{tie}|{','.join(install_ids)}"),
            ),
            timeout=12,
        )
        if result["error"] or result["stubbed"]:
            return [], result["error"] or "unconfigured"
        return [_event_row(row) for row in result["results"]], None
    except TimeoutError:
        return [], "timeout"
    except (ValueError, TypeError, KeyError):
        return [], "invalid_response"


def _event_row(row: list) -> tuple[int, str, str, str, str | None]:
    at, key, kind, task_id, platform, version, reason, problem, seconds, cost, priced, bucket, setup_seconds = row
    if not re.fullmatch(CURSOR, f"{at}:{key}") or kind not in _LABELS:
        raise ValueError("invalid timeline position")
    cost_label = None
    if cost and priced != "unpriced":
        cost_label = f"US${cost}"
        if kind == "voice_session_ended":
            basis = "Usage-based" if priced == "usage" else "Estimated"
            cost_label = f"{basis} cost {cost_label}"
    detail = " · ".join(
        filter(
            None,
            (
                platform,
                version,
                reason,
                problem,
                f"{seconds} s metered" if seconds else None,
                _DURATION_BUCKETS.get(bucket),
                f"{setup_seconds} s setup" if setup_seconds else None,
                cost_label,
            ),
        )
    )
    trace_task = task_id if task_id and re.fullmatch(TASK_ID, task_id) else None
    return int(at), key, kind, detail, trace_task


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


async def _row(user_id: str) -> dict | None:
    return (await run_in_thread(get_table("users").get_item, Key={"user_id": user_id}, ConsistentRead=True)).get("Item")


# The cached sample is valid only for the consent snapshot used to filter its traces.
@dataclass(frozen=True)
class TraceConsent:
    created_at: object
    choice_ns: int
    withdrawal_ns: int

    @property
    def cutoff_ns(self) -> int:
        # After a withdrawal, exclude collection during the off interval too.
        return self.choice_ns if self.withdrawal_ns else 0


async def trace_consent(user_id: str, include_team: bool) -> TraceConsent | None:
    row = await _row(user_id)
    if not row or row.get("os_deleted_at") or row.get("os_analytics_off"):
        return None
    if not include_team and spark_accounts.is_team(user_id, email=row.get("email") or ""):
        return None
    choice = int(row.get("os_analytics_at", 0))
    withdrawal = int(row.get("os_analytics_withdrawn_at", 0))
    if withdrawal and choice <= withdrawal:
        return None
    return TraceConsent(row.get("created_at"), choice, withdrawal)


async def trace_visible(user_id: str, include_team: bool) -> bool:
    return await trace_consent(user_id, include_team) is not None


async def person(user_id: str, before: str | None, include_team: bool = False) -> dict | None:
    now = datetime.now(UTC)
    row = await _row(user_id)
    accounts = spark_accounts.accounts_from_rows([row] if row else [], int(now.timestamp()), include_team=include_team)
    if not accounts:
        return None

    async def stripe_snapshot():
        try:
            return await asyncio.wait_for(spark_money.stripe_facts(now), timeout=20)
        except TimeoutError:
            return None

    async def person_events():
        try:
            linked = await asyncio.wait_for(spark_accounts.account_rows(consistent=True), timeout=5)
        except (BotoCoreError, ClientError, TimeoutError):
            installs, ownership_error = [], "install_ownership_unavailable"
        else:
            # Keep every other account's claims, including shared installs and team accounts.
            blocked = {
                install
                for account in linked
                if account["user_id"] != user_id
                for install in account.get("os_install_ids") or ()
            }
            known = sorted(
                install
                for install in row.get("os_install_ids") or ()
                if isinstance(install, str) and re.fullmatch(INSTALL_ID, install) and install not in blocked
            )
            installs, ownership_error = await _timeline_installs(user_id, known)
            installs = [install for install in installs if install not in blocked]
        # Anonymous events carry no account. The sources are read independently, and
        # pending, unreported or expired/deleted claims may be absent from both.
        events, error = await _events(user_id, before, installs)
        return events, error or ownership_error

    (events, events_error), stripe = await asyncio.gather(person_events(), stripe_snapshot())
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
        coverage = spark_money.source_start(now)
        first = int(datetime.combine(coverage, datetime.min.time(), UTC).timestamp())
        payments = [item for item in payments if item["at"] >= first]
        refunds = [item for item in refunds if item["at"] >= first]
        billing = {"status": current["status"] if current else "none", "payments": payments, "since": coverage}
        for prefix, amounts, label in (("s", payments, "Payment received"), ("r", refunds, "Refund issued")):
            duplicates = Counter()
            for amount in amounts:
                stamp, usd = amount["at"], amount["amount_usd"]
                duplicates[stamp, usd] += 1
                key = f"{prefix}{round(usd * 100)}-{duplicates[stamp, usd]}"
                facts.append((stamp * MICROS, key, "payment", label, f"US${usd:.2f}"))
        for index, sub in enumerate(
            sorted(subs, key=lambda sub: (sub["started"], sub.get("canceled_at") or 0, sub["status"]))
        ):
            facts.append((sub["started"] * MICROS, f"b{index}", "subscription", "Started subscription", ""))
            if canceled := sub.get("canceled_at"):
                facts.append((canceled * MICROS, f"c{index}", "subscription", "Subscription cancellation recorded", ""))
    timeline, next_before = timeline_page(events, facts, before)
    return {
        "account": accounts[0],
        "stripe": billing,
        "timeline": timeline,
        "next_before": next_before if events_error is None and stripe is not None else None,
        "events_error": events_error,
    }


def _scalar(value: dict, key: str) -> str | None:
    text = value.get(key, {}).get("stringValue")
    return text if isinstance(text, str) else None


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
            error = _scalar(fields, "gen_ai.tool.call.result") or error or "Step failed"
        children.append(
            {
                "name": span["name"][:160],
                "kind": (_scalar(fields, "spark.kind") or _scalar(fields, "gen_ai.operation.name") or span["name"])[
                    :80
                ],
                "start_ms": (int(span["startTimeUnixNano"]) - started) / 1_000_000,
                "duration_ms": _duration(span),
                "tool": (_scalar(fields, "gen_ai.tool.name") or "")[:160] or None,
                "error": error[:120] if error else None,
            }
        )
    request = _message(attrs, "gen_ai.input.messages")
    answer = _message(attrs, "gen_ai.output.messages")
    return {
        "task_id": (_scalar(attrs, "spark.task_id") or root["traceId"])[:128],
        "status": (
            _scalar(attrs, "spark.task.status")
            or {1: "done", 2: "failed"}.get(root.get("status", {}).get("code"), "unknown")
        )[:32],
        "started": (EPOCH + timedelta(microseconds=started // 1000)).isoformat(),
        "duration_ms": _duration(root),
        "request": request[:8000] if request else None,
        "answer": answer[:8000] if answer else None,
        "spans": sorted(children, key=lambda child: child["start_ms"])[:MAX_SPANS],
        "detail_partial": len(children) > MAX_SPANS or len(request or "") > 8000 or len(answer or "") > 8000,
    }


def parse_object(raw: bytes, object_id: str, cutoff_ns: int = 0) -> list[dict]:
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
            # Older exports can contain upload-time fallbacks indistinguishable from collection times.
            # After a withdrawal, require provenance for every span in the returned trace.
            tasks.extend(
                _task(span, spans)
                for span in spans
                if span["name"] == "invoke_agent spark"
                and not span.get("parentSpanId")
                and (
                    not cutoff_ns
                    or all(
                        _fields(part.get("attributes", [])).get("spark.collection_time_known", {}).get("boolValue")
                        is True
                        and int(part["startTimeUnixNano"]) > cutoff_ns
                        for part in spans
                        if part["traceId"] == span["traceId"]
                    )
                )
            )
        return tasks
    except (OSError, EOFError, zlib.error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # Object keys have UUIDs, since a corrupt body cannot supply a task ID.
        return [] if cutoff_ns else [{"task_id": object_id, "error": "unreadable"}]


def _read_object(key: str, cutoff_ns: int = 0) -> list[dict]:
    object_id = key.rsplit("/", 1)[-1].removesuffix(".jsonl.gz")
    try:
        response = spark_store._client().get_object(Bucket=spark_store.store_bucket(), Key=key)
        with response["Body"] as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("invalid trace size")
        return parse_object(raw, object_id, cutoff_ns)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchKey":
            raise
        return [] if cutoff_ns else [{"task_id": object_id, "error": "missing"}]
    except ValueError:
        return [] if cutoff_ns else [{"task_id": object_id, "error": "unreadable"}]


def _list(prefix: str, limit: int, **options) -> dict:
    return spark_store._client().list_objects_v2(
        Bucket=spark_store.store_bucket(), Prefix=prefix, MaxKeys=limit, **options
    )


async def _list_async(prefix: str, limit: int, **options) -> dict:
    return await asyncio.get_running_loop().run_in_executor(_READ_POOL, lambda: _list(prefix, limit, **options))


async def _read_keys(
    keys: list[str], *, summaries: bool = False, selected: str | None = None, cutoffs: dict[str, int] | None = None
) -> list[dict]:
    loop = asyncio.get_running_loop()
    tasks = {}
    for offset in range(0, len(keys), 10):
        batch_keys = keys[offset : offset + 10]
        batch = await asyncio.gather(
            *(
                loop.run_in_executor(_READ_POOL, _read_object, key, (cutoffs or {}).get(key.split("/")[2], 0))
                for key in batch_keys
            )
        )
        for key, items in zip(batch_keys, batch):
            for task in items:
                task_id = task["task_id"]
                if selected and selected != task_id and "error" not in task:
                    continue
                count = len(task.get("spans", []))
                if task_id in tasks and tasks[task_id][0] >= count:
                    continue
                if summaries and "error" not in task:
                    task = {field: task[field] for field in ("task_id", "started", "duration_ms", "status")}
                tasks[task_id] = (count, {**task, "upload_day": key.split("/")[-2]})
        if selected in tasks and "error" not in tasks[selected][1]:
            break
    return sorted((task for _, task in tasks.values()), key=lambda task: task.get("started", ""), reverse=True)


async def traces(
    user_id: str, day: str, selected: str | None = None, *, exact_upload: bool = False, cutoff_ns: int = 0
) -> dict:
    anchor = date.fromisoformat(day)
    days = [anchor]
    if selected and not exact_upload:
        # PostHog records activity time, while S3 keys use server upload time.
        # Check through a week of delayed uploads and one day of clock skew.
        days = [
            date.fromordinal(anchor.toordinal() + offset)
            for offset in (0, 1, -1, 2, 3, 4, 5, 6, 7)
            if 1 <= anchor.toordinal() + offset <= date.max.toordinal()
        ]
    pages = await asyncio.gather(*(_list_async(f"data/traces/{user_id}/{day}/", OBJECTS) for day in days))
    # Interleave partitions so a busy day cannot exhaust the budget before nearby days are checked.
    keys = [
        item["Key"]
        for group in zip_longest(*(page.get("Contents", []) for page in pages))
        for item in group
        if item is not None
    ]
    tasks = await _read_keys(
        keys[:OBJECTS], summaries=selected is None, selected=selected, cutoffs={user_id: cutoff_ns}
    )
    partial = (
        len(keys) > OBJECTS
        or len(tasks) > OBJECTS
        or any(page.get("IsTruncated") for page in pages)
        or any("error" in task or task.get("detail_partial") for task in tasks)
    )
    return {"tasks": tasks[:OBJECTS], "partial": partial}


async def _person_sample(prefix: str, first: date, today: date) -> tuple[list[dict], bool]:
    # S3 orders keys lexically. Discover upload days in one bounded listing, then spend
    # this person's budget on the newest days. A busy day still yields a key-order sample.
    day_count = (today - first).days + 1
    # StartAfter excludes equal CommonPrefixes, including the first day if it ends in "/".
    days = await _list_async(prefix, day_count, Delimiter="/", StartAfter=f"{prefix}{first}")
    partitions = sorted(
        (
            item["Prefix"]
            for item in days.get("CommonPrefixes", [])
            if str(first) <= item["Prefix"].rstrip("/").rsplit("/", 1)[-1] <= str(today)
        ),
        reverse=True,
    )
    items = []
    capped = days.get("IsTruncated", False)
    for partition in partitions:
        if len(items) == OBJECTS:
            return items, True
        page = await _list_async(partition, OBJECTS - len(items))
        items.extend(page.get("Contents", []))
        if page.get("IsTruncated"):
            return items, True
    return items, capped


async def _recent_keys(today: date, include_team: bool, start_after: str | None) -> tuple[list[str], bool, str | None]:
    # Jump directly to the seven-day range within each person prefix. Stale prefixes use
    # one listing each and no object reads. Traverse multiple person pages before sampling.
    first = today - timedelta(days=6)
    keys = []
    capped = start_after is not None
    options = {"StartAfter": start_after} if start_after else {}
    resume = None
    for _ in range(4):
        people = await _list_async("data/traces/", 32, Delimiter="/", **options)
        prefixes = [item["Prefix"] for item in people.get("CommonPrefixes", [])]
        if prefixes:
            resume = prefixes[-1]
        visible = await asyncio.gather(*(trace_visible(prefix.split("/")[-2], include_team) for prefix in prefixes))
        samples = await asyncio.gather(
            *(_person_sample(prefix, first, today) for prefix, allowed in zip(prefixes, visible) if allowed)
        )
        for items, partial in samples:
            keys.extend(items)
            capped |= partial
        token = people.get("NextContinuationToken")
        if not token:
            capped |= people.get("IsTruncated", False)
            resume = None
            break
        options = {"ContinuationToken": token}
    else:
        capped = True
    keys.sort(key=lambda item: (item["Key"].split("/")[-2], item["LastModified"], item["Key"]), reverse=True)
    return [item["Key"] for item in keys[:OBJECTS]], capped or len(keys) > OBJECTS, resume


@dataclass(frozen=True)
class _ToolSample:
    expires: float
    result: dict
    resume: str | None
    consent: dict[str, TraceConsent]


_tool_lock = asyncio.Lock()
_tool_cache: dict[bool, _ToolSample] = {}


async def _sample_consent(owners: set[str], include_team: bool) -> dict[str, TraceConsent]:
    user_ids = sorted(owners)
    versions = await asyncio.gather(*(trace_consent(user_id, include_team) for user_id in user_ids))
    return {user_id: version for user_id, version in zip(user_ids, versions) if version is not None}


async def top_tools(include_team: bool) -> dict:
    async with _tool_lock:
        cached = _tool_cache.get(include_team)
        if cached and cached.expires > time.monotonic():
            if await _sample_consent(set(cached.consent), include_team) == cached.consent:
                return cached.result
            del _tool_cache[include_team]
            cached = None

        keys, capped, resume = await _recent_keys(
            datetime.now(UTC).date(), include_team, cached.resume if cached else None
        )
        consent = await _sample_consent({key.split("/")[2] for key in keys}, include_team)
        tasks = await _read_keys(
            [key for key in keys if key.split("/")[2] in consent],
            cutoffs={user_id: version.cutoff_ns for user_id, version in consent.items()},
        )
        if await _sample_consent(set(consent), include_team) != consent:
            return {"tools": [], "partial": True}

        counts = Counter(
            span["tool"] for task in tasks for span in task.get("spans", []) if span["kind"] == "tool" and span["tool"]
        )
        result = {
            "tools": [
                {"name": name, "count": count}
                for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:10]
            ],
            "partial": capped or any("error" in task or task.get("detail_partial") for task in tasks),
        }
        _tool_cache[include_team] = _ToolSample(time.monotonic() + 900, result, resume, consent)
        return result
