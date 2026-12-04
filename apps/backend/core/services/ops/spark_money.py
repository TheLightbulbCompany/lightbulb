"""Spark Money source reads and UTC reporting."""

import asyncio
import math
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

import httpx
import stripe

from core.config import settings

SPARK_PRODUCT = "prod_VfV1cqU25bNrEX"
SPARK_PROD_PRICE = "price_1UeA17I54BysGS3rQGhZ9pw6"
LIVE = frozenset({"active", "past_due"})


class StripeFacts(NamedTuple):
    subscriptions: list[dict]
    invoices: list[dict]
    refunds: list[dict]
    first_payments: tuple[dict, ...] | None = None
    as_of: datetime | None = None


def _day(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).date().isoformat()


def _month_start(day: date, months_back: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months_back, 12)
    return date(year, month + 1, 1)


def source_start(now: datetime) -> date:
    return now.astimezone(UTC).date() - timedelta(days=179)


def _tile(value, prev):
    return {"value": value, "prev": prev}


def _difference(revenue, cost):
    return round(revenue - cost, 6) if revenue is not None and cost is not None else None


def _project_cost(by_day, lo, hi):
    expected = (date.fromisoformat(hi) - date.fromisoformat(lo)).days
    reported = [usd for day, usd in by_day.items() if lo <= day < hi] if by_day is not None else None
    return {
        "reported_usd": round(sum(reported), 6) if reported else None,
        "reported_days": len(reported) if reported is not None else None,
        "expected_days": expected,
    }


def _complete_cost(report):
    return report["reported_usd"] if report["reported_days"] == report["expected_days"] else None


def money(
    stripe: StripeFacts | None, costs, voice_rows, accounts, now: datetime, days: int, *, include_team: bool = True
) -> dict:
    """Build the Money payload. None means the source could not support the figure."""
    now = now.astimezone(UTC)
    today = now.date()
    end = (today + timedelta(days=1)).isoformat()
    start = (today - timedelta(days=days - 1)).isoformat()
    prev = (today - timedelta(days=2 * days - 1)).isoformat()
    stamp = int(now.timestamp())
    paid_by_day, refunds_by_day, voice_by_day = (defaultdict(float) for _ in range(3))
    paid_by_user, refund_by_user, seconds_by_user, voice_by_user = (defaultdict(float) for _ in range(4))
    estimates, estimated_days = set(), set()
    account_by_user = {row["user_id"]: row for row in accounts or ()}
    emails, statuses = {}, {}

    def in_range(day):
        return start <= day < end

    if stripe is not None:
        for invoices, by_day, by_person, date_key in (
            (stripe.invoices, paid_by_day, paid_by_user, "paid_at"),
            (stripe.refunds, refunds_by_day, refund_by_user, "at"),
        ):
            for row in invoices:
                if row[date_key] > stamp:
                    continue
                day = _day(row[date_key])
                by_day[day] += row["amount_usd"]
                if in_range(day):
                    by_person[row["user_id"]] += row["amount_usd"]
        for row in stripe.subscriptions:
            uid, status = row["user_id"], row["status"]
            if uid not in statuses or status in LIVE:
                statuses[uid] = status

    for pid, uid, email, day, seconds, cost, priced in voice_rows or ():
        day = date.fromisoformat(str(day)[:10]).isoformat()
        user = uid or f"posthog:{pid}"
        seconds = float(seconds or 0)
        if cost is None or priced == "unpriced":
            cost = seconds / 60 * settings.SPARK_VOICE_USD_PER_ACTIVE_MIN
            priced = "estimate"
        cost = float(cost)
        if not math.isfinite(seconds) or not math.isfinite(cost) or min(seconds, cost) < 0:
            raise ValueError("invalid voice usage")
        voice_by_day[day] += cost
        if priced != "usage":
            estimated_days.add(day)
        if in_range(day):
            emails[user] = email or ""
            seconds_by_user[user] += seconds
            voice_by_user[user] += cost
            if priced != "usage":
                estimates.add(user)

    costs_by_day = {cost["day"]: cost["usd"] for cost in costs} if costs is not None else None

    def total(buckets, lo, hi):
        return round(sum(value for day, value in buckets.items() if lo <= day < hi), 6)

    def flows(lo, hi):
        refunds = total(refunds_by_day, lo, hi) if stripe is not None else None
        paid = total(paid_by_day, lo, hi) if stripe is not None else None
        voice = total(voice_by_day, lo, hi) if voice_rows is not None else None
        return _difference(paid, refunds), refunds, voice

    revenue, refunds, session_cost = flows(start, end)
    prev_revenue, prev_refunds, prev_session_cost = flows(prev, start)
    project = _project_cost(costs_by_day, start, end)
    billed_cost = _complete_cost(project)
    prev_billed = _complete_cost(_project_cost(costs_by_day, prev, start))
    session_estimate = any(in_range(day) for day in estimated_days)
    # Project totals cannot identify team members. The filtered scope uses its own sessions.
    cost = billed_cost if include_team else session_cost
    prev_cost = prev_billed if include_team else prev_session_cost
    active = [row for row in stripe.subscriptions if row["status"] in LIVE] if stripe is not None else None
    mrr = (
        round(sum(row.get("monthly_usd", settings.SPARK_PRICE_USD) for row in active), 6)
        if active is not None
        else None
    )

    monthly = []
    for offset in range(3, -1, -1):  # A 90-day range can touch four calendar months.
        lo = _month_start(today, offset).isoformat()
        hi = _month_start(today, offset - 1).isoformat()
        if hi <= start:
            continue
        lo, hi = max(lo, start), min(hi, end)
        net, refund, voice = flows(lo, hi)
        billed = _complete_cost(_project_cost(costs_by_day, lo, hi)) if include_team else None
        monthly.append(
            {
                "month": lo[:7],
                "revenue": net,
                "refunds": refund,
                "voice_cost": voice,
                "openai_cost": billed,
                "estimate": any(lo <= day < hi for day in estimated_days) if voice is not None else None,
            }
        )

    per_user = []
    users = account_by_user.keys() | statuses.keys() | paid_by_user.keys() | refund_by_user.keys() | emails.keys()
    for user in sorted(users, key=lambda uid: (-voice_by_user[uid], uid)):
        account = account_by_user.get(user, {})
        net = _difference(paid_by_user[user], refund_by_user[user]) if stripe is not None else None
        voice = round(voice_by_user[user], 6) if voice_rows is not None else None
        per_user.append(
            {
                "email": account.get("email") or emails.get(user, ""),
                "status": statuses.get(user) or account.get("status", "unknown"),
                "revenue": net,
                "voice_min": round(seconds_by_user[user] / 60, 6) if voice_rows is not None else None,
                "cost": voice,
                "margin": _difference(net, voice),
                "estimate": user in estimates,
            }
        )

    trials = [
        row
        for row in accounts or ()
        if row["trial_ends"] is not None and row["trial_ends"] <= stamp and in_range(_day(row["trial_ends"]))
    ]
    paying = len(active) if active is not None else None
    account_paying = sum(row["paying"] for row in accounts) if accounts is not None else None
    reason = "team_excluded"
    difference, within_tolerance = None, None
    if include_team:
        if billed_cost is None:
            reason = "billing_incomplete"
        elif session_cost is None:
            reason = "sessions_unavailable"
        else:
            # Team inclusion aligns actor scope. Opted-out and missing telemetry still prevent
            # proving that tracked sessions cover all usage charged to the project.
            reason = "coverage_unverified"
            difference = _difference(session_cost, billed_cost)
            threshold = abs(billed_cost) * 0.05
            gap = abs(difference)
            within_tolerance = gap <= threshold or math.isclose(gap, threshold)
    return {
        "tiles": {
            # Current Stripe objects cannot establish what was active at the comparison cutoff.
            "mrr": _tile(mrr, None),
            "revenue": _tile(revenue, prev_revenue),
            "refunds": _tile(refunds, prev_refunds),
            "paying": _tile(paying, None),
            "voice_cost": _tile(cost, prev_cost),
            "margin": _tile(_difference(revenue, cost), _difference(prev_revenue, prev_cost)),
        },
        "voice_cost_source": ("openai" if include_team else "sessions") if cost is not None else None,
        "voice_cost_estimate": not include_team and session_estimate,
        "voice_cost_prev_estimate": not include_team and any(prev <= day < start for day in estimated_days),
        "openai_project": project,
        "monthly": monthly,
        "per_user": per_user,
        "trial_to_paid": {
            "k": sum(row["user_id"] in statuses for row in trials)
            if stripe is not None and accounts is not None
            else None,
            "n": len(trials) if accounts is not None else None,
        },
        "checks": [
            {
                "name": "OpenAI voice cost",
                "scope": "live_project",
                "reason": reason,
                "ours": session_cost if include_team else None,
                "theirs": billed_cost,
                "estimate": session_estimate if include_team else False,
                "difference_usd": difference,
                "ok": within_tolerance,
            },
            {
                "name": "Stripe live subscriptions",
                "ours": account_paying,
                "theirs": paying,
                "ok": paying == account_paying if paying is not None and account_paying is not None else None,
            },
        ],
    }


_stripe_cache: tuple[tuple[str, str], float, StripeFacts] | None = None
_stripe_lock = asyncio.Lock()


async def stripe_facts(now: datetime) -> StripeFacts | None:
    """Read and cache a complete Stripe snapshot. An unavailable read has no facts."""
    global _stripe_cache
    key = settings.STRIPE_SECRET_KEY
    price = settings.STRIPE_SPARK_PRICE_ID or (SPARK_PROD_PRICE if settings.ENVIRONMENT == "prod" else "")
    if not (key and price):
        return None
    scope = (key, price)
    async with _stripe_lock:
        if _stripe_cache and _stripe_cache[0] == scope and _stripe_cache[1] > time.monotonic():
            return _stripe_cache[2]
        try:
            facts = await _read_stripe(now, key, price)
        except Exception:  # noqa: BLE001 - never present partial Stripe results as facts
            return None
        _stripe_cache = (scope, time.monotonic() + 300, facts)
        return facts


def _id(value):
    return value if isinstance(value, str) or value is None else value["id"]


def _spark_price(price, spark_price):
    return _id(price.get("price") or price.get("id")) == spark_price or _id(price.get("product")) == SPARK_PRODUCT


def _usd(cents, currency):
    if currency != "usd" or not isinstance(cents, int):
        raise ValueError("unsupported Stripe amount or currency")
    return cents / 100


def _monthly_price(item):
    price = item["price"]
    recurring = price["recurring"]
    if recurring["interval"] != "month" or recurring["interval_count"] != 1:
        raise ValueError("unsupported Spark recurring interval")
    return _usd(price["unit_amount"] * item["quantity"], price["currency"])


def _invoice_line_price(line):
    return (line.get("pricing") or {}).get("price_details") or line.get("price") or {}


def _net_line_amount(line):
    exclusive_tax = sum(tax["amount"] for tax in line.get("taxes") or () if tax["tax_behavior"] == "exclusive")
    return line["amount"] - sum(discount["amount"] for discount in line.get("discount_amounts") or ()) + exclusive_tax


def _spark_paid_amount(amount, lines, spark_lines):
    if len(spark_lines) == len(lines):
        return amount
    if amount != sum(_net_line_amount(line) for line in lines):
        raise ValueError("cannot allocate a mixed invoice")
    return sum(_net_line_amount(line) for line in spark_lines)


async def _read_stripe(now, key, spark_price):
    options = {"api_key": key, "limit": 100}
    facts = StripeFacts([], [], [], as_of=now)
    invoice_owners = {}
    first_payments: dict[str, int] = {}
    first_payments_valid = True
    # Include an extra day on the lower edge so a cache entry spanning midnight still covers the full lookback.
    first = int(datetime.combine(source_start(now) - timedelta(days=1), datetime.min.time(), UTC).timestamp())
    subscriptions = await stripe.Subscription.list_async(status="all", **options)
    async for sub in subscriptions.auto_paging_iter():
        metadata = sub["metadata"]
        uid = metadata.get("user_id")
        if metadata.get("product") != "spark" or not uid:
            continue
        page = sub["items"]
        if page["has_more"]:
            page = await stripe.SubscriptionItem.list_async(subscription=sub["id"], **options)
            items = [item async for item in page.auto_paging_iter()]
        else:
            items = page["data"]
        spark_items = [item for item in items if _spark_price(item["price"], spark_price)]
        if spark_items:
            facts.subscriptions.append(
                {
                    "user_id": uid,
                    "status": sub["status"],
                    "started": sub["start_date"],
                    "canceled_at": sub.get("canceled_at"),
                    "monthly_usd": sum(_monthly_price(item) for item in spark_items),
                }
            )
        # paid_at can fall much later than created. Listing without a created filter also lets us
        # recognize new refunds on older invoices and Spark lines from before a price change.
        invoices = await stripe.Invoice.list_async(subscription=sub["id"], status="paid", **options)
        async for invoice in invoices.auto_paging_iter():
            page = invoice["lines"]
            if page["has_more"]:
                page = await stripe.Invoice.list_lines_async(invoice["id"], **options)
                lines = [line async for line in page.auto_paging_iter()]
            else:
                lines = page["data"]
            spark_lines = [line for line in lines if _spark_price(_invoice_line_price(line), spark_price)]
            if not spark_lines:
                continue
            all_spark = len(spark_lines) == len(lines)
            invoice_owners[invoice["id"]] = (uid, all_spark)
            paid_at = invoice["status_transitions"]["paid_at"]
            in_money_window = paid_at >= first
            if not in_money_window and not first_payments_valid:
                continue
            try:
                total_paid = invoice["amount_paid"]
                if not in_money_window and total_paid <= 0:
                    continue
                amount = _spark_paid_amount(total_paid, lines, spark_lines)
                if first_payments_valid and total_paid > 0 and amount > 0:
                    first_payments[uid] = min(paid_at, first_payments.get(uid, paid_at))
            except (KeyError, TypeError, ValueError):
                if in_money_window:
                    raise
                # Money only needs the owner and line mix of old invoices to reconcile refunds.
                first_payments_valid = False
                continue
            if in_money_window:
                facts.invoices.append(
                    {"user_id": uid, "paid_at": paid_at, "amount_usd": _usd(amount, invoice["currency"])}
                )

    facts = facts._replace(
        first_payments=(
            tuple({"user_id": uid, "paid_at": paid_at} for uid, paid_at in first_payments.items())
            if first_payments_valid
            else None
        )
    )

    # Brain-time packs (one-time Checkout payments) are revenue and refunds of them are refunds, like invoices.
    topup_intents = {}
    # No created filter, as with invoices: a refund in the window can belong to an older pack.
    # ponytail: lists every completed Checkout Session; add a created floor if that ever gets slow.
    sessions = await stripe.checkout.Session.list_async(
        status="complete", expand=["data.payment_intent.latest_charge"], **options
    )
    async for session in sessions.auto_paging_iter():
        metadata = session["metadata"] or {}
        if (
            metadata.get("product") != "spark_topup"
            or session["payment_status"] != "paid"
            or not metadata.get("user_id")
        ):
            continue
        uid, intent = metadata["user_id"], session["payment_intent"]  # a paid payment-mode session always has one
        topup_intents[_id(intent)] = uid
        charge = None if isinstance(intent, str) else intent.get("latest_charge")
        paid_at = charge["created"] if isinstance(charge, dict) else session["created"]  # when it was paid, not opened
        if paid_at >= first:
            facts.invoices.append(
                {"user_id": uid, "paid_at": paid_at, "amount_usd": _usd(session["amount_total"], session["currency"])}
            )
    if not (invoice_owners or topup_intents):
        return facts
    refunds = await stripe.Refund.list_async(created={"gte": first}, expand=["data.charge"], **options)
    charge_invoices = {}
    legacy_charge_invoices = None
    async for refund in refunds.auto_paging_iter():
        if refund["status"] != "succeeded":
            continue
        charge = refund["charge"]
        charge_id = _id(charge)
        if (topup_uid := topup_intents.get(_id(refund.get("payment_intent")))) is not None:
            facts.refunds.append(
                {
                    "user_id": topup_uid,
                    "at": refund["created"],
                    "amount_usd": _usd(refund["amount"], refund["currency"]),
                }
            )
            continue
        if charge_id not in charge_invoices:
            if isinstance(charge, str):
                charge = await stripe.Charge.retrieve_async(charge, api_key=key)
            invoice_id = _id(charge.get("invoice")) if charge else None
            if invoice_id:
                charge_invoices[charge_id] = [invoice_id]
            else:
                intent = _id(refund.get("payment_intent") or (charge or {}).get("payment_intent"))
                if intent:
                    page = await stripe.InvoicePayment.list_async(
                        payment={"type": "payment_intent", "payment_intent": intent}, status="paid", **options
                    )
                    charge_invoices[charge_id] = [_id(row["invoice"]) async for row in page.auto_paging_iter()]
                else:
                    # Clover returns charge-type payments but does not support filtering by charge ID.
                    if legacy_charge_invoices is None:
                        legacy_charge_invoices = defaultdict(list)
                        for invoice_id in invoice_owners:
                            page = await stripe.InvoicePayment.list_async(invoice=invoice_id, status="paid", **options)
                            async for item in page.auto_paging_iter():
                                if legacy_charge := _id(item["payment"].get("charge")):
                                    legacy_charge_invoices[legacy_charge].append(invoice_id)
                    charge_invoices[charge_id] = legacy_charge_invoices.get(charge_id, [])
        invoice_ids = charge_invoices[charge_id]
        matches = [invoice_owners[i] for i in invoice_ids if i in invoice_owners]
        if not matches:
            continue
        uid, all_spark = matches[0]
        if len(invoice_ids) != 1 or not all_spark:
            raise ValueError("cannot allocate a refund across mixed invoices or lines")
        facts.refunds.append(
            {
                "user_id": uid,
                "at": refund["created"],
                "amount_usd": _usd(refund["amount"], refund["currency"]),
            }
        )
    return facts


async def openai_costs(start: int, end: int) -> list[dict] | None:
    """Daily USD voice charges scoped to the configured live project and its verified line items."""
    key, project = settings.OPENAI_ADMIN_KEY, settings.OPENAI_LIVE_PROJECT_ID
    lines = settings.OPENAI_LIVE_VOICE_LINE_ITEMS
    if settings.ENVIRONMENT != "prod" or not (key and project and lines and all(lines)):
        return None

    params = {
        "start_time": start,
        "end_time": end,
        "bucket_width": "1d",
        "limit": 180,
        "project_ids": [project],
        "line_items": lines,
        "group_by": ["project_id", "line_item"],
    }
    totals = defaultdict(float)
    seen = set()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            while True:
                response = await client.get(
                    "https://api.openai.com/v1/organization/costs",
                    params=params,
                    headers={"Authorization": f"Bearer {key}"},
                )
                response.raise_for_status()
                body = response.json()
                for bucket in body["data"]:
                    day = _day(bucket["start_time"])
                    results = bucket["results"]
                    if not isinstance(results, list):
                        raise ValueError("invalid bucket results")
                    # An empty returned bucket reports no charges. An omitted date stays absent.
                    totals.setdefault(day, 0.0)
                    for row in results:
                        if row["project_id"] != project or row["line_item"] not in lines:
                            raise ValueError("unexpected cost scope")
                        amount = row["amount"]
                        value = float(amount["value"])
                        if amount["currency"].lower() != "usd" or not math.isfinite(value):
                            raise ValueError("unsupported cost amount")
                        totals[day] += value
                if not body["has_more"]:
                    return [{"day": day, "usd": usd} for day, usd in sorted(totals.items())]
                cursor = body["next_page"]
                if not cursor or cursor in seen:
                    raise ValueError("missing cost cursor")
                seen.add(cursor)
                params["page"] = cursor
    except Exception:  # noqa: BLE001 - malformed or failed pages invalidate the complete read
        return None
