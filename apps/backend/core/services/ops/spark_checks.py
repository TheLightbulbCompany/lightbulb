"""Nightly reconciliation of production Spark sources. Results contain aggregates only."""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import uuid5

from botocore.exceptions import ClientError

from core.dynamodb import get_table, run_in_thread
from core.observability.spark_events import NS
from core.services import posthog_admin
from core.services.ops import spark_accounts, spark_money
from core.services.ops.growth import _hogql_filter

logger = logging.getLogger(__name__)

_DYNAMODB_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "ExpiredToken",
        "ExpiredTokenException",
        "IncompleteSignatureException",
        "InternalServerError",
        "InvalidSignatureException",
        "MissingAuthenticationToken",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "ResourceNotFoundException",
        "ThrottlingException",
        "UnrecognizedClientException",
        "ValidationException",
    }
)

_PAYING = "Paying people"
_REVENUE = "Revenue yesterday"
_COST = "Voice cost yesterday"
_SECONDS = "Voice seconds"
_ACCOUNTS = "Outside accounts"
_DEV = "Dev leak"

# Production trial resets on 2026-11-30 cleared the counters while retaining PostHog history.
# The audit records the date, and the full audited amounts were verified before that UTC day began.
_RESET_COVERAGE_CUTOFF = int(datetime(2026, 11, 30, tzinfo=UTC).timestamp())
_RESET_SECONDS = {
    "1e45f1dd4bc143c5727f5f23024d1b01962c37107f833d3cc6d2f834eba25e3c": 1318,
    "991ff3f1eb2844594f49e59f68c250296be654b84c32293c650c0641f85ad40d": 800,
}

# Start of the first production rollout with account_created (deploy run 44940481961, effd912d47).
# Accounts made during the rollout are checked rather than presumed legacy.
_ACCOUNT_EVENT_ROLLOUT = int(datetime(2026, 11, 21, 19, 21, 14, tzinfo=UTC).timestamp())
# The voice sideband expires sessions at two hours and waits up to 30 seconds to finalize.
# Allow extra time for delayed delivery before reconciling the preceding UTC day.
_VOICE_CLOSE_LOOKAHEAD = 3 * 3600

_SPARK = "toString(properties.product) = 'spark'"
_PROD = f"{_SPARK} and {_hogql_filter('prod')}"
_CLERK = "startsWith(distinct_id, 'user_')"
# Fail closed above this limit, before PostHog's page of identities could become a false total.
_ROW_CAP = 10000
_VOICE_SCAN_PAGE_CAP = 5
_VOICE_ROW_PREFIX = "__osvoice__#"


def _result(name, ours, theirs, detail="", *, tolerance=0, agrees=True):
    diff = round(ours - theirs, 8) if ours is not None and theirs is not None else None
    return {
        "name": name,
        "ours": ours,
        "theirs": theirs,
        "diff": diff,
        "ok": None if diff is None else agrees and abs(diff) <= tolerance,
        "detail": detail,
    }


def paying_people(accounts, stripe):
    ours = sum(account["paying"] for account in accounts) if accounts is not None else None
    theirs = (
        len({row["user_id"] for row in stripe.subscriptions if row["status"] in spark_money.LIVE})
        if stripe is not None
        else None
    )
    detail = _unavailable(("DynamoDB", accounts), ("Stripe", stripe))
    return _result(_PAYING, ours, theirs, detail or "DynamoDB vs Stripe live subscribers, including team.")


def revenue(stripe, posthog, start, end):
    def cents(rows, field):
        return sum(round(Decimal(str(row["amount_usd"])) * 100) for row in rows if start <= row[field] < end)

    stripe_amounts = (cents(stripe.invoices, "paid_at"), cents(stripe.refunds, "at")) if stripe is not None else None
    ours = (posthog[0] - posthog[1]) / 100 if posthog is not None else None
    theirs = (stripe_amounts[0] - stripe_amounts[1]) / 100 if stripe_amounts is not None else None
    detail = _unavailable(("Stripe", stripe), ("PostHog revenue", posthog))
    agrees = posthog == stripe_amounts
    if not detail:
        detail = (
            "PostHog vs Stripe paid invoices less refunds, USD."
            if agrees
            else "PostHog payments and Stripe paid invoices or refunds differ before netting."
        )
    return _result(_REVENUE, ours, theirs, detail, agrees=agrees)


def voice_cost(posthog, openai, coverage):
    detail = _unavailable(("OpenAI Costs API bucket", openai), ("PostHog voice cost", posthog))
    ours, incomplete, uncertain_day = posthog if posthog is not None else (None, 0, False)
    if incomplete:
        detail = f"{detail}. " if detail else ""
        label = "voice close" if incomplete == 1 else "voice closes"
        detail += f"{incomplete:,} {label} lacked pricing from reported GPT-Live usage."
        ours = None
    elif uncertain_day:
        detail = "Voice session billing cannot be assigned to a UTC day."
        ours = None
    elif posthog is not None and not coverage:
        detail = "DynamoDB and PostHog do not establish complete voice-session coverage for the UTC day."
        ours = None
    return _result(
        _COST,
        ours,
        openai,
        detail or "PostHog voice sessions priced from reported GPT-Live usage vs billed OpenAI voice charges, USD.",
        tolerance=round(abs(openai) * 0.05, 8) if openai is not None else 0,
    )


def voice_seconds(accounts, posthog):
    ours = sum(account["voice_s"] for account in accounts) if accounts is not None else None
    detail = _unavailable(("DynamoDB", accounts), ("PostHog voice seconds", posthog))
    if detail:
        return _result(_SECONDS, ours, None, detail)

    comparable = {account["user_id"]: posthog.get(account["user_id"], (0, 0)) for account in accounts}
    resets = {uid: _RESET_SECONDS.get(sha256(uid.encode()).hexdigest(), 0) for uid in comparable}
    if any(seconds and comparable[uid][1] != seconds for uid, seconds in resets.items()):
        return _result(_SECONDS, ours, None, "PostHog voice history does not cover a recorded trial reset.")
    adjusted = {uid: lifetime - resets[uid] for uid, (lifetime, _) in comparable.items()}
    theirs = sum(adjusted.values())
    mismatches = sum(account["voice_s"] != adjusted[account["user_id"]] for account in accounts)
    detail = (
        f"DynamoDB and PostHog voice seconds differ for {mismatches:,} current Spark accounts after resets."
        if mismatches
        else f"DynamoDB vs PostHog for current Spark accounts, including team. Removed {sum(resets.values()):,} reset seconds from PostHog."
    )
    return _result(_SECONDS, ours, theirs, detail, agrees=not mismatches)


def outside_accounts(accounts, history):
    ours = len(accounts) if accounts is not None else None
    detail = _unavailable(("DynamoDB", accounts), ("PostHog account history", history))
    if detail:
        return _result(_ACCOUNTS, ours, None, detail)

    created_by_user, deleted_by_uuid = history
    # Person deletion generally also purges the creation event. Match the personless tombstone only against retained
    # creations, so a purged creation is not subtracted twice.
    users = {
        uid
        for uid, created in created_by_user.items()
        if deleted_by_uuid.get(str(uuid5(NS, f"account_deleted:{uid}")), -1) < created
    }
    legacy = {
        account["user_id"]
        for account in accounts
        if account["user_id"] not in created_by_user and account["created"] < _ACCOUNT_EVENT_ROLLOUT
    }
    ours_ids = {account["user_id"] for account in accounts}
    theirs_ids = users | legacy
    agrees = ours_ids == theirs_ids
    detail = (
        f"DynamoDB vs PostHog current outside accounts. Included {len(legacy):,} accounts predating the telemetry rollout."
        if agrees
        else "DynamoDB and PostHog outside account identities differ after applying the rollout baseline."
    )
    return _result(_ACCOUNTS, ours, len(theirs_ids), detail, agrees=agrees)


def dev_events(counts):
    if counts is None:
        return _result(_DEV, None, 0, "PostHog environment counts unavailable")
    tagged, missing = counts
    return _result(
        _DEV,
        tagged + missing,
        0,
        f"Shared PostHog project contains {tagged:,} Spark events tagged outside prod and {missing:,} with no environment.",
    )


def _unavailable(*sources):
    return ", ".join(f"{name} unavailable" for name, value in sources if value is None)


def _single_row(rows):
    if rows is None or len(rows) != 1:
        raise ValueError("missing PostHog aggregate")
    return rows[0]


def _window(start, end):
    return f"timestamp >= toDateTime({start}, 'UTC') and timestamp < toDateTime({end}, 'UTC')"


async def _revenue_events(start, end):
    payment_amount = "toFloatOrNull(toString(properties.amount_usd))"
    payments, refunds, incomplete = _single_row(
        await posthog_admin.hogql(f"""
        select
          sumIf(round({payment_amount} * 100), event = 'payment_succeeded'),
          sumIf(round({payment_amount} * 100), event = 'refund_issued'),
          countIf({payment_amount} is null)
        from events
        where {_PROD} and {_window(start, end)}
          and event in ('payment_succeeded', 'refund_issued')
        """)
    )
    return (int(payments or 0), int(refunds or 0)) if not incomplete else None


def _voice_session_cost(rows, start, end):
    cost, incomplete, uncertain_day = 0.0, 0, False
    for closed, opened, seconds, amount, priced, capacity_rejected in rows:
        if (capacity_rejected or priced == "usage") and seconds == 0 and amount == 0:
            continue
        known_start = opened is not None and 0 < opened <= closed
        if closed >= end:
            # An early next-day close without start provenance may have billed prior-day seconds.
            if (known_start and opened < end) or (not known_start and closed < end + _VOICE_CLOSE_LOOKAHEAD):
                uncertain_day = True
        elif priced != "usage" or amount is None or not math.isfinite(amount) or amount < 0:
            incomplete += 1
        elif not known_start or opened < start:
            uncertain_day = True
        else:
            cost += amount
    return round(cost, 8), incomplete, uncertain_day


async def read_voice_session_rows(start: int, end: int, *, table=None) -> list[dict] | None:
    """Read terminal and still-open Spark sessions overlapping the report day."""
    if table is None:
        table = get_table("containers")
    params = {
        "ConsistentRead": True,
        "ProjectionExpression": "sessionId, startedAt, endedAt",
        "FilterExpression": (
            "begins_with(owner_id, :prefix) AND (attribute_not_exists(startedAt) OR startedAt < :end)"
            " AND (attribute_not_exists(endedAt) OR endedAt >= :start)"
        ),
        "ExpressionAttributeValues": {":prefix": _VOICE_ROW_PREFIX, ":start": start, ":end": end},
    }
    rows = []
    for _ in range(_VOICE_SCAN_PAGE_CAP):
        page = await run_in_thread(table.scan, **params)
        rows.extend(page["Items"])
        if not (cursor := page.get("LastEvaluatedKey")):
            return rows
        params["ExclusiveStartKey"] = cursor
    return None


def _voice_coverage(sessions, events, start, end):
    if sessions is None or events is None:
        return False

    expected = set()
    for row in sessions:
        opened, closed, sid = row.get("startedAt"), row.get("endedAt"), row.get("sessionId")
        # A row still open at observation time could have billed seconds in the report day.
        if opened is None or closed is None or not sid or opened > closed:
            return False
        if opened < end and closed >= start:
            expected.add(str(uuid5(NS, f"voice_session_ended:{sid}")))

    received = [
        event_id
        for event_id, closed, opened, *_ in events
        if event_id in expected or closed < end or (opened is not None and opened < end)
    ]
    return len(received) == len(expected) and set(received) == expected


async def _voice_cost_events(start, end, observed_through):
    # usage is reserved by the producer for final active / standby seconds reported by OpenAI.
    # No provider apportionment is exposed for a single session straddling UTC midnight.
    rows = await posthog_admin.hogql(f"""
        select toString(uuid), toUnixTimestamp(timestamp),
          toIntOrNull(toString(properties.session_started_at)),
          toIntOrNull(toString(properties.seconds)),
          toFloatOrNull(toString(properties.cost_usd)),
          coalesce(toString(properties.priced), ''),
          lower(coalesce(toString(properties.capacity_rejected), '')) in ('true', '1')
        from events
        where {_PROD} and {_window(start, observed_through)} and event = 'voice_session_ended'
        limit {_ROW_CAP}
        """)
    if rows is None or len(rows) >= _ROW_CAP:
        return None
    cost, incomplete, uncertain_day = _voice_session_cost((row[1:] for row in rows), start, end)
    return (cost, incomplete, uncertain_day or observed_through < end + _VOICE_CLOSE_LOOKAHEAD), rows


async def _voice_history():
    rows = await posthog_admin.hogql(f"""
        select distinct_id, sum(toInt(properties.seconds)),
          sumIf(toInt(properties.seconds), toUnixTimestamp(timestamp) < {_RESET_COVERAGE_CUTOFF})
        from events
        where {_PROD} and {_CLERK} and event = 'voice_session_ended'
        group by distinct_id
        limit {_ROW_CAP}
        """)
    if rows is None or len(rows) >= _ROW_CAP:
        return None
    return {uid: (int(lifetime), int(before_reset or 0)) for uid, lifetime, before_reset in rows}


async def _account_history(account_rows):
    rows = await posthog_admin.hogql(f"""
        select event, if(event = 'account_created', distinct_id, toString(uuid)) as identity,
          toUnixTimestamp(max(timestamp))
        from events
        where {_PROD} and ((event = 'account_created' and {_CLERK}) or event = 'account_deleted')
        group by event, identity
        limit {_ROW_CAP}
        """)
    if rows is None or len(rows) >= _ROW_CAP:
        return None
    emails = {row["user_id"]: row.get("email") or "" for row in account_rows or []}
    created, deleted = {}, {}
    for event, identity, last in rows:
        if event == "account_deleted":
            deleted[identity] = int(last)
        elif not spark_accounts.is_team(identity, email=emails.get(identity, "")):
            created[identity] = int(last)
    return created, deleted


async def _environment_events(start, end):
    environment = "coalesce(toString(properties.environment), '')"
    tagged, missing = _single_row(
        await posthog_admin.hogql(f"""
        select countIf({environment} not in ('prod', '')) as explicit_dev,
          countIf({environment} = '') as missing_environment
        from events
        where ({_SPARK} or event = 'spark_download_clicked') and {_window(start, end)}
        """)
    )
    return int(tagged), int(missing)


async def _openai_voice_cost(start, end, day):
    report = await spark_money.openai_costs(start, end)
    return next((row["usd"] for row in report or [] if row["day"] == day), None)


async def _source(name, read):
    try:
        async with asyncio.timeout(18):
            return await read
    except Exception as exc:  # noqa: BLE001
        diagnostic = type(exc).__name__
        if name in {"DynamoDB", "DynamoDB voice sessions"} and isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            safe_code = code if isinstance(code, str) and code in _DYNAMODB_ERROR_CODES else "unclassified"
            diagnostic += f" ({safe_code}"
            if type(status) is int and 400 <= status <= 599:
                diagnostic += f", HTTP {status}"
            diagnostic += ")"
        logger.warning("Nightly Spark check source %s unavailable: %s", name, diagnostic)
        return None


def _check(name, compare, *args):
    try:
        result = compare(*args)
        if any(not math.isfinite(result[field]) for field in ("ours", "theirs", "diff") if result[field] is not None):
            raise ValueError("non-finite result")
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("Nightly Spark check %s could not compare sources: %s", name, type(exc).__name__)
        return _result(name, None, None, "Source data unavailable for comparison")


async def run_checks(
    now: datetime,
    *,
    read_account_rows: Callable[[], Awaitable[list[dict]]] | None = None,
    read_voice_sessions: Callable[[int, int], Awaitable[list[dict] | None]] = read_voice_session_rows,
) -> dict:
    now = now.astimezone(UTC)
    end = int(datetime.combine(now.date(), time.min, UTC).timestamp())
    day = now.date() - timedelta(days=1)
    start = int(datetime.combine(day, time.min, UTC).timestamp())
    day = day.isoformat()

    async def read_accounts():
        rows = await (read_account_rows() if read_account_rows else spark_accounts.account_rows(consistent=True))
        return (
            rows,
            spark_accounts.accounts_from_rows(rows, int(now.timestamp()), include_team=True),
            spark_accounts.accounts_from_rows(rows, int(now.timestamp())),
        )

    # Keep at most three ad hoc PostHog requests running, as its query API caps concurrent reads.
    posthog_slots = asyncio.Semaphore(3)

    async def posthog(name, read, *args):
        async with posthog_slots:
            return await _source(name, read(*args))

    async def history(account_task):
        snapshot = await account_task
        return await posthog("PostHog account history", _account_history, snapshot[0] if snapshot else None)

    async with asyncio.TaskGroup() as tasks:
        accounts_task = tasks.create_task(_source("DynamoDB", read_accounts()))
        stripe = tasks.create_task(_source("Stripe", spark_money.stripe_facts(now)))
        openai = tasks.create_task(_source("OpenAI", _openai_voice_cost(start, end, day)))
        paid = tasks.create_task(posthog("PostHog revenue", _revenue_events, start, end))
        cost = tasks.create_task(posthog("PostHog voice cost", _voice_cost_events, start, end, int(now.timestamp())))
        sessions = tasks.create_task(_source("DynamoDB voice sessions", read_voice_sessions(start, end)))
        seconds = tasks.create_task(posthog("PostHog voice seconds", _voice_history))
        accounts = tasks.create_task(history(accounts_task))
        dev = tasks.create_task(posthog("PostHog environment", _environment_events, start, end))

    _, all_accounts, outside = accounts_task.result() or (None, None, None)

    def compare_voice():
        voice_pricing, voice_events = cost.result() or (None, None)
        coverage = _voice_coverage(sessions.result(), voice_events, start, end)
        return voice_cost(voice_pricing, openai.result(), coverage)

    return {
        "day": day,
        "ran_at": now.isoformat(),
        "checks": [
            _check(_PAYING, paying_people, all_accounts, stripe.result()),
            _check(_REVENUE, revenue, stripe.result(), paid.result(), start, end),
            _check(_COST, compare_voice),
            _check(_SECONDS, voice_seconds, all_accounts, seconds.result()),
            _check(_ACCOUNTS, outside_accounts, outside, accounts.result()),
            _check(_DEV, dev_events, dev.result()),
        ],
    }
