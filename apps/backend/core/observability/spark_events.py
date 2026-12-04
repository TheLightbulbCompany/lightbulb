"""Spark (the Mac app) product events for PostHog, through the server-side bridge in `product_analytics`.

`APP_EVENTS` is the one allow-list for what the app may send to `POST /os/event`: event name, then each
property key with its validator. No validator accepts free text: a string is an enum or a strict pattern, so
nothing a person spoke or typed, no screen content, file name or URL can reach PostHog. `server_event` is the
same bridge for events our own code emits; it never raises."""

import logging
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from core.observability import product_analytics

logger = logging.getLogger(__name__)

PRODUCT = "spark"
VERSION = re.compile(r"[0-9]{1,4}(\.[0-9]{1,4}){0,3}([-+][0-9A-Za-z.]{1,16})?")
# An OS version is dotted numbers, each up to five digits: macOS 26.2, Windows 10.0.26100.
OS_VERSION = re.compile(r"[0-9]{1,5}(\.[0-9]{1,5}){0,3}")
# A delegation id from the engine's newId("dlg"): the prefix, then base-36 time and random characters.
TASK_ID = re.compile(r"dlg_[0-9a-z]{10,24}")
# What ended a sign-in: Clerk's own error code, or the app's fixed token for an OS or SDK error. An identifier, never
# a sentence, an address or anything the person typed.
FAIL_CODE = re.compile(r"[a-z0-9_]{1,64}")
NS = uuid.uuid5(uuid.NAMESPACE_URL, "lightbulb:spark")


def _enum(*values: str) -> Callable[[object], bool]:
    return lambda v: isinstance(v, str) and v in values


def _match(rx: re.Pattern) -> Callable[[object], bool]:
    return lambda v: isinstance(v, str) and rx.fullmatch(v) is not None


def _bool(v: object) -> bool:
    return type(v) is bool


def _seconds(v: object) -> bool:
    return type(v) is int and 0 <= v <= 86400


def _nonnegative_amount(v: object) -> bool:
    return type(v) in (int, float) and 0 <= v < float("inf")


_METHOD = _enum("apple", "google", "email")
_PROVIDER = _enum("chatgpt", "claude", "spark")
_PERMISSION = _enum("microphone", "accessibility", "screen_recording")
_TASK_SOURCE = _enum("voice", "typed", "automation")
_TALK_KIND = _enum("hold", "handsFree", "typed", "wakeWord", "none")
_STEP = _enum("sign_in", "brain", "permissions", "say_hi")
_STEP_ACTION = _enum("shown", "completed", "skipped")
_SIGNIN_FAIL = _enum("signin", "timeout", "download", "offline", "space", "no_plan")
_HEARD_FROM = _enum(
    "friend_or_invite",
    "x_twitter",
    "youtube",
    "tiktok_reels",
    "reddit",
    "hacker_news",
    "product_hunt",
    "newsletter_or_podcast",
    "search_or_ai_assistant",
    "windows_store",
    "other",
    "skipped",
)
_PROBLEM_KIND = _enum(
    "permission.accessibility",
    "permission.screenRecording",
    "permission.microphone",
    "permission.fullDiskAccess",
    "permission.other",
    "brain.unavailable",
    "voice.limit",
    "voice.connection",
    "hands.helper",
    "disk.low",
    "dock",
    "daemon",
    "crash",
    "other",
    "automation.missed",
    "automation.blocked",
    "automation.budget",
    "automation.notifications",
    "automation.watch",
    "automation.failed",
    "app.version",
    "account",
)  # keep equal to ProblemKind in the Spark engine's protocol package

APP_EVENTS: dict[str, dict[str, Callable[[object], bool]]] = {
    "app_first_launch": {},
    "app_opened": {},
    "signin_started": {"method": _METHOD},
    "signin_completed": {"method": _METHOD, "is_new_account": _bool},
    # A sign-in step that ended with no session: how it ended, the code behind it, and how long after the press.
    "signin_failed": {
        "method": _METHOD,
        "reason": _enum("cancelled", "replaced", "offline", "clerk", "no_session", "other"),
        "code": _match(FAIL_CODE),
        "seconds": _seconds,
    },
    "brain_signin_started": {"provider": _PROVIDER, "needed_download": _bool},
    "brain_chosen": {"provider": _PROVIDER},
    "permission_granted": {"permission": _PERMISSION},
    "permission_prompted": {"permission": _PERMISSION},
    "permission_denied": {"permission": _PERMISSION},
    "analytics_optout_set": {"on": _bool},
    "onboarding_step": {"step": _STEP, "action": _STEP_ACTION},
    "brain_signin_failed": {"provider": _PROVIDER, "reason": _SIGNIN_FAIL},
    "heard_from_answered": {"choice": _HEARD_FROM},
    "full_access_set": {"on": _bool},
    "onboarding_completed": {"skipped_sign_in": _bool, "seconds_total": _seconds},
    "first_conversation": {},
    "task_started": {"task_id": _match(TASK_ID), "source": _TASK_SOURCE, "talk_kind": _TALK_KIND},
    # task_id is absent from old apps' task_completed / task_failed: the property is simply not sent.
    "task_completed": {
        "task_id": _match(TASK_ID),
        "source": _TASK_SOURCE,
        "provider": _PROVIDER,
        "seconds_bucket": _enum("lt10", "lt30", "lt120", "lt600", "gte600"),
    },
    "task_failed": {
        "task_id": _match(TASK_ID),
        "source": _TASK_SOURCE,
        "provider": _PROVIDER,
        "reason": _enum("auth", "quota", "rate", "unreachable", "signed_out", "brain_timeout", "other"),
    },
    "problem_raised": {"kind": _PROBLEM_KIND},
    "upgrade_clicked": {},
    "manage_subscription_clicked": {},
    "referral_link_copied": {},
    "update_installed": {"from_version": _match(VERSION), "to_version": _match(VERSION)},
    "automation_fired": {"ok": _bool, "brain": _bool},
    "task_stopped": {"task_id": _match(TASK_ID), "how": _enum("pressed", "said", "other")},
    "feature_used": {"feature": _enum("automation_created", "dictation", "marks")},
    "phone_paired": {},
    "conversation_started": {"mode": _enum("extension", "voice_only")},
    "answer_sent": {"from": _enum("app", "island", "alert")},
    # One per autocomplete suggestion shown: kept (Tab) or not, grey text or a Tab Tab reply, and the server's source
    # label for it (`core.services.autocomplete.SOURCES`, or "none"). Never any text.
    "suggestion_outcome": {
        "accepted": _bool,
        "kind": _enum("grey", "reply"),
        "source": _enum("message", "thread", "screen", "clipboard", "mind", "memory", "flow", "work", "none"),
    },
}

# Enforced for the server event families listed here. None keeps existing trusted properties as supplied.
SERVER_EVENT_PROPERTIES: dict[str, dict[str, Callable[[object], bool] | None]] = {
    "payment_succeeded": {
        "amount_usd": _nonnegative_amount,
        "interval": _enum("month", "once"),
        "kind": _enum("topup"),  # absent for the subscription; a brain-time pack is "topup"
    },
    "payment_failed": {"amount_usd": _nonnegative_amount},
    "refund_issued": {"amount_usd": _nonnegative_amount, "kind": _enum("topup")},
    "brain_topup_paid": {"packs": lambda v: type(v) is int and v > 0, "amount_usd": _nonnegative_amount},
    "voice_session_ended": {
        "seconds": None,
        "kind": None,
        "ended_reason": None,
        "brain": None,
        "platform": None,
        "full_access": None,
        "model": None,
        "app_version": None,
        "cost_usd": _nonnegative_amount,
        "priced": _enum("usage", "estimate"),
        "session_started_at": lambda v: type(v) is int and v > 0,
        "capacity_rejected": _bool,
    },
}


# The fixed fields every app event body may carry: body key, then the property it becomes and its validator.
COMMON: dict[str, tuple[str, Callable[[object], bool]]] = {
    "appVersion": ("app_version", _match(VERSION)),
    "osVersion": ("os_version", _match(OS_VERSION)),
    "platform": ("platform", _enum("mac", "windows", "ios")),
}


def common_properties(body: dict) -> dict:
    """`app_version`, `os_version` and `platform` from the body, each only if it passes."""
    return {prop: body[key] for key, (prop, ok) in COMMON.items() if ok(body.get(key))}


def allowed_properties(event: str, properties: object) -> dict:
    """The properties of an allow-listed event that pass their validators; everything else is dropped."""
    rules = APP_EVENTS[event]
    if not isinstance(properties, dict):
        return {}
    return {k: v for k, v in properties.items() if k in rules and rules[k](v)}


def facts(row: dict, now: int) -> dict:
    """The person's current Spark facts for PostHog's `$set`: never an email or a name."""
    from core.services import os_billing

    return {
        "spark_status": os_billing.status(row, now),
        "spark_trial_ends_at": int(row["os_trial_ends_at"]),
        "spark_referrals": int(row.get("os_referrals", 0)),
        "spark_subscription_status": row.get("os_subscription_status") or "none",
    }


def server_event(
    user_id: str,
    event: str,
    key: str,
    properties: dict | None = None,
    row: dict | None = None,
    now: int = 0,
    set_once: dict | None = None,
    personless: bool = False,
    *,
    occurred_at: int | None = None,
) -> None:
    """One server-side Spark event on the person, with `facts(row, now)` set on them when a row is given.
    `key` makes the event uuid deterministic, so a retried request or a redelivered webhook is dropped by
    PostHog within the same UTC day. Set `occurred_at` to the source timestamp for events replayed on later days.
    `set_once` goes on the person as `$set_once`. `personless` sends it under a fresh random distinct id
    with `$process_person_profile: false`, so it creates or changes no person (the key still sets the uuid).
    Never raises."""
    try:
        props = properties or {}
        if event in SERVER_EVENT_PROPERTIES:
            rules = SERVER_EVENT_PROPERTIES[event]
            props = {k: v for k, v in props.items() if k in rules and (rules[k] is None or rules[k](v))}
        product_analytics.capture_product_event(
            distinct_id=str(uuid.uuid4()) if personless else user_id,
            event=event,
            properties={**props, "product": PRODUCT} | ({"$process_person_profile": False} if personless else {}),
            set_person=facts(row, now) if row is not None else None,
            set_once=set_once,
            event_uuid=str(uuid.uuid5(NS, f"{event}:{key}")),
            timestamp=datetime.fromtimestamp(occurred_at, UTC) if occurred_at is not None else None,
        )
    except Exception:  # noqa: BLE001  analytics never fails the caller
        logger.warning("spark event %s not captured", event, exc_info=True)
