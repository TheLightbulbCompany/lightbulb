"""Spark's $20/month Stripe subscription, keyed on the person (their users row), never a workspace.

The Mac app opens two links in the default browser, which has no Clerk session for our API, so each is a
short-lived signed link to the backend (`/os/checkout?t=`, `/os/portal?t=`) that makes the Stripe call when
opened. A token is an HS256 JWT (`sub`, `kind`, `exp`) on the service-token key, the key the emailed
unsubscribe links use; `kind` keeps it from opening anything else. The users row carries
`os_stripe_customer_id`, `os_subscription_id` and `os_subscription_status` (Stripe's status string), written by
the Spark branch of the Stripe webhook with `os_next_charge_at` (epoch seconds of the next charge, absent when none
is due), and `os_checkout_session_id` (the last Checkout Session issued)."""

import logging
import re
import time

import jwt as pyjwt
import stripe
from botocore.exceptions import ClientError

from core.config import settings
from core.dynamodb import get_table, run_in_thread
from core.observability import spark_events, spark_store
from core.observability.metrics import put_metric
from core.services import brain_key
from core.services.service_token import _signing_key

logger = logging.getLogger(__name__)

CHECKOUT, PORTAL, TOPUP = "spark_checkout", "spark_portal", "spark_topup"
TOKEN_TTL_S = 15 * 60
LIVE = ("active", "trialing")
DAY_S = 86400
# The trial begins at first use and ends after seven days or after the voice allowance is used.
TRIAL_S = 7 * DAY_S
TRIAL_VOICE_S = 120 * 60
INVITE_VOICE_S = 20 * 60  # owner, 2026-11-28: each invite day a person has earned adds this much talking time
# A trial starts at the first conversation; an account with any of these, or with voice used, has started it or never
# gets one. A session that failed to open still banks 0 seconds: that is no conversation.
STARTED = ("os_trial_started_at", "os_deleted_at", "os_subscription_status")


def earned_days(row: dict) -> int:
    """The invite days a person has earned: referral days (rows from before them count `os_referrals`) and the bonus day."""
    return int(row.get("os_referral_days", row.get("os_referrals", 0))) + int(row.get("os_invite_bonus_days", 0))


def new_trial_deadline(row: dict, now: int) -> int:
    return now + TRIAL_S + DAY_S * earned_days(row)


def voice_allowance(row: dict) -> int:
    return TRIAL_VOICE_S + INVITE_VOICE_S * earned_days(row)


def trial_ended_event(row: dict, now: int) -> None:
    """The paywall moment, once per person (the user id is the event's key): the first time the server enforces the
    end of a free trial. Never for someone who ever had a subscription, nor for the team."""
    uid = row["user_id"]
    if "os_subscription_status" in row or uid in settings.spark_internal_user_ids:
        return
    by = "minutes" if int(row.get("os_voice_seconds", 0)) >= voice_allowance(row) else "days"
    spark_events.server_event(uid, "trial_ended", uid, {"by": by}, row=row, now=now)


def pending(row: dict) -> bool:
    """True for an account whose trial has not started: no first conversation, no past voice, no subscription,
    not a deleted-then-recreated account."""
    return not any(k in row for k in STARTED) and not int(row.get("os_voice_seconds", 0))


# Stripe still holds these open: a new checkout would be a second subscription, so they use the portal.
# `incomplete` is not here: its first payment never went through and Stripe expires it within a day.
BILLED = (*LIVE, "past_due", "unpaid", "paused")
CHECKOUT_TTL_S = 1800  # Stripe's minimum Checkout Session lifetime


_CHECKOUT_BODY_VERSION = 10  # bump whenever the Checkout Session body changes (Stripe rejects a changed body)


class BillingServiceError(Exception):
    pass


def _checkout_idempotency_key(flow: str, owner_id: str, extra: str | None = None) -> str:
    """5-minute buckets collapse duplicate clicks to one Checkout Session."""
    bucket = int(time.time() // 300)
    suffix = f":{extra}" if extra is not None else ""
    return f"{flow}:v{_CHECKOUT_BODY_VERSION}:{owner_id}{suffix}:{bucket}"


def _retrieve_checkout_session(session_id: str):
    """The Checkout session with its subscription expanded, or None when Stripe has no such session."""
    try:
        return stripe.checkout.Session.retrieve(session_id, expand=["subscription"], api_key=settings.STRIPE_SECRET_KEY)
    except stripe.InvalidRequestError:
        return None


def _expire_open_checkout_session(session_id: str) -> None:
    """Expire an open Checkout session; ``checkout_in_progress`` when it is no longer open."""
    try:
        stripe.checkout.Session.expire(session_id, api_key=settings.STRIPE_SECRET_KEY)
    except stripe.StripeError as e:
        raise BillingServiceError("checkout_in_progress") from e


def _key() -> str:
    try:
        return _signing_key()
    except RuntimeError:  # unset: no links
        return ""


def _now() -> int:
    return int(time.time())


def _users():
    return get_table("users")


def status(row: dict, now: int) -> str:
    """`active` with a live subscription, else `trial` until `os_trial_ends_at` or its voice allowance, else `ended`. A team account
    (`settings.spark_internal_user_ids`, the accounts the metrics already ignore) is `active` too: the team is never
    asked to pay (founder, 26 Nov 2026). This one answer is the app's paywall, the 402 on a new voice session and the
    close of an open one at the trial's end."""
    if row.get("os_subscription_status") in LIVE or row.get("user_id") in settings.spark_internal_user_ids:
        return "active"
    if now >= int(row["os_trial_ends_at"]) or int(row.get("os_voice_seconds", 0)) >= voice_allowance(row):
        return "ended"
    return "trial"


def _link(kind: str, user_id: str, now: int) -> str | None:
    if not (key := _key()):
        return None
    token = pyjwt.encode({"sub": user_id, "kind": kind, "exp": now + TOKEN_TTL_S}, key, algorithm="HS256")
    return f"{settings.PUBLIC_API_BASE.rstrip('/')}/api/v1/os/{kind.removeprefix('spark_')}?t={token}"


def topup_link(user_id: str, now: int) -> str | None:
    return _link(TOPUP, user_id, now)


def links(row: dict, user_id: str, now: int) -> tuple[str | None, str | None]:
    """(checkoutUrl, portalUrl) for the account read. Makes no Stripe call."""
    can_check_out = settings.STRIPE_SPARK_PRICE_ID and row.get("os_subscription_status") not in BILLED
    has_portal = row.get("os_stripe_customer_id") and row.get("os_subscription_id")
    return (
        _link(CHECKOUT, user_id, now) if can_check_out else None,
        _link(PORTAL, user_id, now) if has_portal else None,
    )


def verify(token: str, kind: str) -> str | None:
    """The user id a valid, unexpired token of this kind names. PyJWT compares the HMAC with compare_digest."""
    if not ((key := _key()) and token):
        return None
    try:
        claims = pyjwt.decode(
            token,
            key,
            algorithms=["HS256"],
            options={"verify_exp": False, "require": ["sub", "kind", "exp"]},  # expiry is checked on _now below
        )
    except pyjwt.InvalidTokenError:
        return None
    sub, exp = claims["sub"], claims["exp"]
    ok = claims["kind"] == kind and isinstance(sub, str) and sub.startswith("user_") and isinstance(exp, int)
    return sub if ok and _now() < exp else None


def page(state: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/os/billing?state={state}"


async def _row(user_id: str) -> dict:
    return (await run_in_thread(_users().get_item, Key={"user_id": user_id}, ConsistentRead=True)).get("Item") or {}


async def _customer(user_id: str, row: dict) -> str:
    """The person's Stripe customer, created and stored once. Two concurrent first opens may each create one;
    the conditional write keeps the first and the loser's customer is left unused in Stripe."""
    if row.get("os_stripe_customer_id"):
        return row["os_stripe_customer_id"]
    kwargs = {"email": row["email"]} if row.get("email") else {}
    customer = await run_in_thread(
        stripe.Customer.create,
        metadata={"user_id": user_id, "posthog_person_distinct_id": user_id},
        api_key=settings.STRIPE_SECRET_KEY,
        **kwargs,
    )
    try:
        await run_in_thread(
            _users().update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET os_stripe_customer_id = :c",
            ConditionExpression="attribute_not_exists(os_stripe_customer_id)",
            ExpressionAttributeValues={":c": customer["id"]},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return (await _row(user_id))["os_stripe_customer_id"]
    return customer["id"]


async def _retire_pending(session_id: str | None) -> str | None:
    """Make sure the person's earlier Checkout Session can no longer be paid: expire it when still open. The
    billing page to answer instead of a new session, or None to go on."""
    if not session_id:
        return None
    pending = await run_in_thread(_retrieve_checkout_session, session_id)
    if pending is not None and pending.get("status") == "open":
        try:
            await run_in_thread(_expire_open_checkout_session, session_id)
            return None
        except BillingServiceError:  # no longer open: it just expired, or was paid in another tab
            pending = await run_in_thread(_retrieve_checkout_session, session_id)
    if pending is None or pending.get("status") == "expired":
        return None
    if pending.get("status") == "complete":
        sub = pending.get("subscription")
        return page("already") if not isinstance(sub, dict) or sub.get("status") in BILLED else None
    return page("expired")  # still open after a failed expire: try again


async def checkout(user_id: str) -> str:
    """Where the checkout link sends the browser: a Stripe Checkout Session, or a billing page state."""
    row = await _row(user_id)
    if not (settings.STRIPE_SPARK_PRICE_ID and row.get("os_trial_ends_at")):
        return page("expired")
    if row.get("os_subscription_status") in BILLED:
        return page("already")
    customer = await _customer(user_id, row)
    # The row can lag the webhook: Stripe is the truth for whether one is already open.
    subs = await run_in_thread(
        stripe.Subscription.list, customer=customer, status="all", limit=100, api_key=settings.STRIPE_SECRET_KEY
    )
    if any(s["status"] in BILLED for s in subs["data"]):
        return page("already")
    pending_id = row.get("os_checkout_session_id")
    if answer := await _retire_pending(pending_id):
        return answer
    now = _now()
    bucket = now - now % 300
    # owner, 2026-11-28: subscribing charges at once, during the free trial too (no Stripe trial). A Stripe trial
    # would make the account `trialing`, which the trial's voice allowance never limits.
    metadata = {"product": "spark", "user_id": user_id}
    params = dict(
        mode="subscription",
        customer=customer,
        line_items=[{"price": settings.STRIPE_SPARK_PRICE_ID, "quantity": 1}],
        allow_promotion_codes=False,
        client_reference_id=user_id,
        subscription_data={"metadata": metadata},
        success_url=page("success"),
        cancel_url=page("cancelled"),
        expires_at=bucket + 300 + CHECKOUT_TTL_S,  # 30 to 35 minutes out, identical within the bucket
        api_key=settings.STRIPE_SECRET_KEY,
    )
    # The earlier session is in the key: after expiring it, a retry in this bucket must get a new one.
    key = _checkout_idempotency_key("spark", user_id, f"{pending_id}")
    try:
        session = await run_in_thread(
            stripe.checkout.Session.create,
            **params,
            consent_collection={"terms_of_service": "required"},
            idempotency_key=key,
        )
    except stripe.InvalidRequestError as e:
        # Stripe refuses the consent box while the account has no Terms of Service URL: check out without it.
        if not re.search(r"terms of service|consent_collection", str(e), re.IGNORECASE):
            raise
        put_metric("os_billing.checkout.tos_consent_unavailable")
        logger.warning("spark checkout without terms consent: Stripe has no terms of service URL")
        session = await run_in_thread(stripe.checkout.Session.create, **params, idempotency_key=f"{key}:no-tos")
    try:
        await run_in_thread(
            _users().update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET os_checkout_session_id = :new",
            ConditionExpression=(
                "os_checkout_session_id = :new OR "
                + ("os_checkout_session_id = :prev" if pending_id else "attribute_not_exists(os_checkout_session_id)")
            ),
            ExpressionAttributeValues={":new": session["id"]} | ({":prev": pending_id} if pending_id else {}),
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        # Another open issued a different session meanwhile: this one is never tracked, so it must not stay payable.
        await _retire_pending(session["id"])
        return page("expired")
    return session["url"]


async def portal(user_id: str) -> str:
    customer = (await _row(user_id)).get("os_stripe_customer_id")
    if not customer:
        return page("expired")
    session = await run_in_thread(
        stripe.billing_portal.Session.create,
        customer=customer,
        return_url=page("portal"),
        api_key=settings.STRIPE_SECRET_KEY,
    )
    return session["url"]


async def topup(user_id: str) -> str:
    """Where the top-up link sends the browser: a one-time Checkout Session for packs of brain time. Only an active
    subscriber (or the team) may buy; anyone else is sent to the subscription checkout."""
    row = await _row(user_id)
    if not row.get("os_trial_ends_at"):
        return page("expired")
    if status(row, _now()) != "active":
        return await checkout(user_id)
    session = await run_in_thread(
        stripe.checkout.Session.create,
        mode="payment",
        payment_method_types=["card"],  # a delayed method would complete the session unpaid and never credit
        customer=await _customer(user_id, row),
        line_items=[
            {
                "price_data": {
                    "currency": "usd",
                    "unit_amount": settings.SPARK_BRAIN_PACK_PRICE_CENTS,
                    "product_data": {"name": "Spark brain time"},
                },
                "quantity": 1,
                "adjustable_quantity": {"enabled": True, "minimum": 1, "maximum": 5},
            }
        ],
        metadata={"product": "spark_topup", "user_id": user_id},
        client_reference_id=user_id,
        success_url=page("toppedup"),
        cancel_url=page("cancelled"),
        api_key=settings.STRIPE_SECRET_KEY,
    )
    return session["url"]


async def topup_paid(event: dict) -> None:
    """A paid top-up Checkout Session: add its packs to the person's brain time (one atomic ADD; the webhook's
    dedup makes it once), then move their key's limit up. The limit move is best effort, because redelivering the
    event would add the packs again: the person's next brain-key call repeats it."""
    session = event["data"]["object"]
    user_id = (session.get("metadata") or {}).get("user_id")
    if session.get("payment_status") != "paid" or not (isinstance(user_id, str) and user_id.startswith("user_")):
        return
    full = await run_in_thread(
        stripe.checkout.Session.retrieve, session["id"], expand=["line_items"], api_key=settings.STRIPE_SECRET_KEY
    )
    packs = sum(int(i["quantity"]) for i in full["line_items"]["data"])
    row = await brain_key.add_topup(user_id, session["id"], packs)
    if row is None:
        now_row = await _row(user_id)
        if now_row.get("os_trial_ends_at") and "os_deleted_at" not in now_row:
            logger.info("spark top-up %s already credited for %s", session["id"], user_id)
            return
        # Paid in a tab left open after the account was deleted: nothing can hold the packs, so give the money back.
        await run_in_thread(
            stripe.Refund.create,
            payment_intent=session["payment_intent"],
            idempotency_key=f"spark-topup-refund-{session['id']}",
            api_key=settings.STRIPE_SECRET_KEY,
        )
        put_metric("os_billing.topup_refunded_no_account")
        logger.warning("spark top-up %s refunded: no account for %s", session["id"], user_id)
        return
    amount = session["amount_total"] / 100
    spark_events.server_event(user_id, "brain_topup_paid", session["id"], {"packs": packs, "amount_usd": amount})
    if await spark_store.allowed(user_id):  # the revenue event, as record_payment sends it for an invoice
        spark_events.server_event(
            user_id,
            "payment_succeeded",
            session["id"],
            {"amount_usd": amount, "interval": "once", "kind": "topup"},
            occurred_at=event["created"],
        )
    if row.get("os_brain_key_hash") and brain_key.configured():
        now = _now()
        try:
            await brain_key.reconcile(user_id, row, lambda r: status(r, now), now)
        except Exception:  # noqa: BLE001
            put_metric("os_billing.brain_limit_failed")
            logger.warning("spark brain limit not moved for %s", user_id, exc_info=True)


def _next_charge(sub) -> int | None:
    """When the subscription next charges: its trial end while trialing, else its period end, which this API
    version (2026-02-25.clover, stripe 14) carries on the subscription item. None when nothing is due."""
    if sub["status"] not in LIVE or sub.get("cancel_at_period_end"):
        return None
    if sub["status"] == "trialing":
        return sub.get("trial_end")
    items = (sub.get("items") or {}).get("data") or []
    return items[0].get("current_period_end") if items else None


def _spark_user(metadata: dict) -> str | None:
    user_id = metadata.get("user_id")
    if metadata.get("product") == "spark" and isinstance(user_id, str) and user_id.startswith("user_"):
        return user_id
    return None


def _invoice_line_user(invoice: dict) -> str | None:
    lines = invoice.get("lines") or {}
    if lines.get("has_more"):
        return None
    users = set()
    for line in lines.get("data") or []:
        metadata = line.get("metadata") or {}
        user_id = _spark_user(metadata)
        if user_id is None:
            return None
        users.add(user_id)
    return users.pop() if len(users) == 1 else None


def _invoice_identity(invoice: dict) -> tuple[str | None, str | None, str | None]:
    """Return the snapshot user, subscription to look up, and eligible line fallback."""
    details = (invoice.get("parent") or {}).get("subscription_details") or invoice.get("subscription_details") or {}
    subscription = details.get("subscription") or invoice.get("subscription")
    metadata = details.get("metadata") or {}
    if isinstance(subscription, dict):
        metadata = metadata or subscription.get("metadata") or {}
        subscription = subscription.get("id")
    if metadata.get("product") and metadata["product"] != "spark":
        return None, None, None
    if user_id := _spark_user(metadata):
        return user_id, None, None
    line_user = _invoice_line_user(invoice) if not metadata.get("user_id") else None
    return None, subscription, line_user


async def _invoice_user(invoice: dict) -> str | None:
    user_id, subscription, line_user = _invoice_identity(invoice)
    if subscription:
        sub = await run_in_thread(stripe.Subscription.retrieve, subscription, api_key=settings.STRIPE_SECRET_KEY)
        metadata = sub.get("metadata") or {}
        if metadata.get("user_id") or (metadata.get("product") and metadata["product"] != "spark"):
            return _spark_user(metadata)
    return user_id or line_user


def stripe_handler(event: dict):
    """Return the Spark handler for a supported billing event."""
    obj = event["data"]["object"]
    event_type = event["type"]
    if event_type.startswith("customer.subscription.") and (obj.get("metadata") or {}).get("product") == "spark":
        return sync_subscription
    if event_type == "checkout.session.completed" and (obj.get("metadata") or {}).get("product") == "spark_topup":
        return topup_paid
    if event_type in ("invoice.paid", "invoice.payment_failed") and any(_invoice_identity(obj)):
        return record_payment
    if event_type == "charge.refunded" and (obj.get("invoice") or obj.get("payment_intent")):
        return record_payment
    if event_type == "refund.updated" and obj.get("status") == "succeeded" and obj.get("charge"):
        return record_payment
    return None


async def _charge_invoice(charge: dict) -> dict | None:
    # Older webhook versions carry Charge.invoice. Clover uses InvoicePayment instead.
    invoice = charge.get("invoice")
    if isinstance(invoice, dict):
        return invoice
    if not invoice:
        intent = charge.get("payment_intent")
        if not intent:
            return None
        payments = await run_in_thread(
            stripe.InvoicePayment.list,
            payment={"type": "payment_intent", "payment_intent": intent["id"] if isinstance(intent, dict) else intent},
            status="paid",
            limit=2,
            api_key=settings.STRIPE_SECRET_KEY,
        )
        # A charge split between invoices has no unambiguous refund attribution.
        if len(payments.data) != 1 or payments.has_more:
            return None
        invoice = payments.data[0]["invoice"]
    return await run_in_thread(stripe.Invoice.retrieve, invoice, api_key=settings.STRIPE_SECRET_KEY)


async def _topup_user(charge: dict) -> str | None:
    """The person whose top-up Checkout session a charge paid, else None."""
    intent = charge.get("payment_intent")
    if not intent:
        return None
    found = await run_in_thread(
        stripe.checkout.Session.list,
        payment_intent=intent if isinstance(intent, str) else intent["id"],
        limit=1,
        api_key=settings.STRIPE_SECRET_KEY,
    )
    metadata = found["data"][0].get("metadata") or {} if found["data"] else {}
    user_id = metadata.get("user_id")
    return user_id if metadata.get("product") == "spark_topup" and isinstance(user_id, str) else None


async def _record_refunds(event: dict) -> None:
    from core.services.webhook_dedup import WebhookDedupResult, record_event_or_skip

    obj = event["data"]["object"]
    refund_update = event["type"] == "refund.updated"
    charge = obj["charge"] if refund_update else obj
    if isinstance(charge, str):
        charge = await run_in_thread(stripe.Charge.retrieve, charge, api_key=settings.STRIPE_SECRET_KEY)
    invoice = await _charge_invoice(charge)
    user_id = await _invoice_user(invoice) if invoice else await _topup_user(charge)
    if not user_id:
        return

    # A pending refund can settle in a later refund.updated event. Both paths dedup by refund ID.
    if refund_update:
        refunds = [obj]
    else:
        # A charge snapshot covers every partial refund to date. Fetch each refund's own amount.
        refunds = await run_in_thread(
            lambda: list(
                stripe.Refund.list(
                    charge=charge["id"], limit=100, api_key=settings.STRIPE_SECRET_KEY
                ).auto_paging_iter()
            )
        )
    for refund in refunds:
        if refund["status"] != "succeeded" or refund["currency"] != "usd" or refund["created"] > event["created"]:
            continue
        # A failed consent read must leave this refund eligible for a different Stripe event.
        if not await spark_store.allowed(user_id):
            continue
        result = await record_event_or_skip(refund["id"], source="stripe")
        if result is WebhookDedupResult.RECORDED:
            spark_events.server_event(
                user_id,
                "refund_issued",
                refund["id"],
                {"amount_usd": refund["amount"] / 100} | ({} if invoice else {"kind": "topup"}),
                occurred_at=refund["created"],
            )


async def record_payment(event: dict) -> None:
    if event["type"] in ("charge.refunded", "refund.updated"):
        await _record_refunds(event)
        return
    invoice = event["data"]["object"]
    user_id = await _invoice_user(invoice)
    if not user_id or invoice.get("currency") != "usd" or not await spark_store.allowed(user_id):
        return
    if event["type"] == "invoice.payment_failed":
        amount = invoice.get("amount_remaining", invoice.get("amount_due"))
        spark_events.server_event(
            user_id, "payment_failed", event["id"], {"amount_usd": amount / 100}, occurred_at=event["created"]
        )
        return
    # Spark Checkout has a single monthly price.
    spark_events.server_event(
        user_id,
        "payment_succeeded",
        invoice["id"],
        {"amount_usd": invoice["amount_paid"] / 100, "interval": "month"},
        occurred_at=(invoice.get("status_transitions") or {}).get("paid_at") or event["created"],
    )


async def sync_subscription(event: dict, _billing_service=None) -> None:
    """Mirror a Spark subscription onto the person's users row. Events arrive out of order, so it writes
    Stripe's current state (re-read), never the event's snapshot, and another subscription never replaces
    one Stripe still holds open (BILLED). A second open one is a duplicate checkout: it is cancelled. A person
    with no Spark account (deleted) gets no row, and an open subscription of theirs is cancelled. A trialing
    subscription whose Stripe trial ends before `os_trial_ends_at` (a referral landed during checkout) is
    moved to it."""
    sub = event["data"]["object"]
    user_id = sub["metadata"].get("user_id")
    if not isinstance(user_id, str) or not user_id.startswith("user_"):
        return None
    try:
        current = await run_in_thread(stripe.Subscription.retrieve, sub["id"], api_key=settings.STRIPE_SECRET_KEY)
    except stripe.InvalidRequestError:  # gone at Stripe: retrying would only fail again on the shared endpoint
        logger.warning("spark subscription %s not found for %s", sub["id"], user_id)
        return None
    customer = current.get("customer")
    next_charge = _next_charge(current)
    try:
        written = await run_in_thread(
            _users().update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET os_subscription_id = :id, os_subscription_status = :st, os_stripe_customer_id = :c"
            + (", os_next_charge_at = :n" if next_charge else " REMOVE os_next_charge_at"),
            ConditionExpression="attribute_exists(os_trial_ends_at) AND (attribute_not_exists(os_subscription_id)"
            " OR os_subscription_id = :id OR NOT os_subscription_status IN (:b0, :b1, :b2, :b3, :b4))",
            ExpressionAttributeValues={
                ":id": current["id"],
                ":st": current["status"],
                ":c": customer if isinstance(customer, str) else customer["id"],
            }
            | {f":b{i}": s for i, s in enumerate(BILLED)}
            | ({":n": int(next_charge)} if next_charge else {}),
            ReturnValues="ALL_OLD",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        row = await _row(user_id)
        stored = row.get("os_subscription_id")
        if current["status"] in BILLED and not row.get("os_trial_ends_at"):
            try:
                await run_in_thread(stripe.Subscription.cancel, current["id"], api_key=settings.STRIPE_SECRET_KEY)
            except stripe.InvalidRequestError:  # already canceled
                pass
            put_metric("os_billing.orphan_subscription_cancelled")
            logger.warning("spark subscription %s cancelled: no Spark account for %s", current["id"], user_id)
        elif current["status"] in BILLED and stored and stored != current["id"]:
            await run_in_thread(stripe.Subscription.cancel, current["id"], api_key=settings.STRIPE_SECRET_KEY)
            put_metric("os_billing.duplicate_subscription_cancelled")
            logger.warning("spark duplicate subscription %s cancelled for %s (kept %s)", current["id"], user_id, stored)
        else:
            logger.info("spark subscription %s not written for %s", current["id"], user_id)
    else:
        _subscription_events(user_id, written.get("Attributes") or {}, current)
        await _sync_brain(user_id, written.get("Attributes") or {})
        if current["status"] == "trialing":
            await extend_trial(user_id)  # never raises
    return None


async def _sync_brain(user_id: str, old_row: dict) -> None:
    """Follow the person's status with their brain key: subscribed raises it to the monthly amount and turns it on, a
    status that is `ended` turns it off (top-ups stay). A failure raises, so the webhook answers 500 and Stripe retries:
    an engine holding a cached key never asks again, so a missed disable would leave the key on."""
    if not (old_row.get("os_brain_key_hash") and brain_key.configured()):
        return
    try:
        row, now = await _row(user_id), _now()
        await brain_key.reconcile(user_id, row, lambda r: status(r, now), now)
    except Exception:  # noqa: BLE001
        put_metric("os_billing.brain_sync_failed")
        logger.warning("spark brain key not synced for %s", user_id, exc_info=True)
        raise


_STATUSES = (
    "none",
    "trialing",
    "active",
    "past_due",
    "unpaid",
    "paused",
    "canceled",
    "incomplete",
    "incomplete_expired",
)
_CANCEL_REASONS = ("cancellation_requested", "payment_failed", "payment_disputed")
_CANCEL_FEEDBACK = (
    "customer_service", "low_quality", "missing_features", "other", "switched_service", "too_complex",
    "too_expensive", "unused",
)  # fmt: skip


def _status_enum(status: str | None) -> str:
    status = status or "none"
    return status if status in _STATUSES else "other"


def _subscription_events(user_id: str, old: dict, current: dict) -> None:
    """Product events for the status change this webhook wrote: a start when the stored status had no live
    subscription behind it (absent, canceled or incomplete), so past_due and back is not a new start; a
    cancel when a stored subscription becomes canceled, with Stripe's cancellation reason and survey answer
    (enums only, never the comment); and `subscription_updated {status_from, status_to}` on every change of
    the stored status. A redelivery finds the status already stored, so it sends nothing."""
    before, after = old.get("os_subscription_status"), current["status"]
    if before == after:
        return
    row, at = old | {"os_subscription_status": after}, _now()
    if after in LIVE and (before is None or before == "canceled" or before.startswith("incomplete")):
        spark_events.server_event(user_id, "subscription_started", current["id"], row=row, now=at)
    elif after == "canceled" and before is not None:
        details = current.get("cancellation_details")
        details = details if isinstance(details, dict) else {}
        props = {
            k: details[k]
            for k, allowed in (("reason", _CANCEL_REASONS), ("feedback", _CANCEL_FEEDBACK))
            if isinstance(details.get(k), str) and details[k] in allowed
        }
        spark_events.server_event(user_id, "subscription_cancelled", current["id"], props, row=row, now=at)
    spark_events.server_event(
        user_id,
        "subscription_updated",
        f"{current['id']}:{before}:{after}:{time.time_ns()}",  # a status that flaps is a new event each time
        {"status_from": _status_enum(before), "status_to": _status_enum(after)},
        row=row,
        now=at,
    )


async def extend_trial(user_id: str) -> None:
    """After a referral moves a person's `os_trial_ends_at`, move a trialing subscription's Stripe trial with
    it, so they are not charged before their longer trial ends. A paying (`active`) subscriber keeps the day on
    `os_trial_ends_at` only, where it has no effect. Never raises: the referral stands either way."""
    try:
        row = await _row(user_id)
        if row.get("os_subscription_status") != "trialing" or not row.get("os_subscription_id"):
            return
        sub_id, new_end = row["os_subscription_id"], int(row["os_trial_ends_at"])
        current = await run_in_thread(stripe.Subscription.retrieve, sub_id, api_key=settings.STRIPE_SECRET_KEY)
        # Only ever later (the checkout trial may already sit past the free trial, at Stripe's 48-hour floor).
        if current["status"] == "trialing" and new_end > max(int(current.get("trial_end") or 0), _now()):
            await run_in_thread(
                stripe.Subscription.modify,
                sub_id,
                trial_end=new_end,
                proration_behavior="none",
                api_key=settings.STRIPE_SECRET_KEY,
            )
    except Exception:  # noqa: BLE001  the metric is the repair signal
        put_metric("os_billing.trial_extend_failed")
        logger.warning("spark trial extend failed for %s", user_id, exc_info=True)


async def cancel_for_deleted_user(user_id: str) -> None:
    """Cancel a person's Spark subscription now, so it stops charging, before their users row (which holds
    the subscription id) is deleted, and expire an open Checkout Session of theirs; then close their open voice
    sessions and delete their saved transcripts. Every account-deletion path calls this. Raises on failure, so
    the caller keeps the row and can retry."""
    from core.voice import os_voice

    # Revoke trace access before any external cleanup can block or fail. Keep the billing
    # and session fields available for retries, and use the same atomic write to read them.
    row = (
        await run_in_thread(
            _users().update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET os_deleted_at = if_not_exists(os_deleted_at, :now)",
            ExpressionAttributeValues={":now": _now()},
            ReturnValues="ALL_NEW",
        )
    )["Attributes"]
    # An issued Checkout Session could still become a subscription for the deleted account: expire it first.
    if await _retire_pending(row.get("os_checkout_session_id")) == page("expired"):
        raise RuntimeError(f"spark checkout session {row['os_checkout_session_id']} still open")
    if row.get("os_subscription_status") in BILLED and row.get("os_subscription_id"):
        try:
            await run_in_thread(
                stripe.Subscription.cancel, row["os_subscription_id"], api_key=settings.STRIPE_SECRET_KEY
            )
        except stripe.InvalidRequestError:  # already canceled (a redelivery after the cancel went through)
            logger.info("spark subscription %s already gone for %s", row["os_subscription_id"], user_id)
    await brain_key.delete(row)  # raises BrainUnavailable on a failure, so the deletion is retried
    await os_voice.forget(user_id, row.get(os_voice.ACTIVE))
