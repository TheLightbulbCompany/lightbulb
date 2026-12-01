"""Server-side PostHog product-event bridge.

Two telemetry systems, two jobs — this file is the second one:

- CloudWatch EMF (``core/observability/metrics.py``) is OPERATIONAL telemetry:
  aggregate, alertable, person-agnostic (high-cardinality dims like user_id are
  deliberately forbidden). It answers "is the system healthy — did cancellations
  spike, what's provisioning p95".
- PostHog is CUSTOMER analytics: per-person, joinable, behavioral. It answers
  "did THIS user convert/churn, what did they do before churning, what's the
  trial->paid rate for the June cohort".

Billing-lifecycle facts (trial start, trial->paid, cancellation) are BOTH: the
EMF metric drives the spike alarm; this bridge lands the same fact on the
PERSON so trial->paid rate, churn cohorts, and pre-churn behavior become
PostHog funnels. It COMPLEMENTS the EMF metrics — it does not replace them.

``distinct_id`` is the subscriber's Clerk user_id, matching the frontend's
``identify()``, so server events merge onto the same PostHog person. Best-effort
by design: an unset key or a PostHog outage must NEVER break the Stripe webhook
path, so every failure is swallowed (logged) rather than raised.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time, timezone
from typing import Any, Literal

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

# Lazily-initialised singleton. ``_init_attempted`` makes a missing key or an
# init failure a one-time log line, not a per-event retry.
_client: Any = None
_init_attempted = False


def _client_or_none() -> Any:
    global _client, _init_attempted
    if _init_attempted:
        return _client
    _init_attempted = True
    if not settings.POSTHOG_PROJECT_WRITE_KEY:
        logger.info(
            "POSTHOG_PROJECT_WRITE_KEY unset — server-side product-analytics "
            "bridge disabled (billing lifecycle stays EMF-only)."
        )
        return None
    try:
        from posthog import Posthog

        # posthog-python 5.x: first positional / ``api_key`` is the project
        # (phc_) ingestion key — NOT ``project_api_key`` (that kwarg 4xx'd
        # away between majors).
        _client = Posthog(
            api_key=settings.POSTHOG_PROJECT_WRITE_KEY,
            host=settings.POSTHOG_HOST or "https://us.posthog.com",
        )
    except Exception:
        logger.exception("PostHog client init failed — product-analytics bridge disabled")
        _client = None
    return _client


def capture_product_event(
    *,
    distinct_id: str | None,
    event: str,
    properties: dict | None = None,
    set_person: dict | None = None,
    set_once: dict | None = None,
    event_uuid: str | None = None,
    timestamp: datetime | None = None,
) -> None:
    """Capture one PostHog product event keyed on the subscriber's Clerk id.

    The ``distinct_id`` is the person's own Clerk user id (the person is the tenant).

    ``set_person`` is merged into ``$set`` so the person profile carries current
    billing state (subscription_status / is_subscribed / trial_end /
    provider_choice) for segmentation. ``event_uuid`` is forwarded as the
    capture ``uuid`` — a DETERMINISTIC id (e.g. uuid5 of a runId) lets PostHog
    ingestion drop exact duplicates, giving effectively-once emission across
    backend restarts when ``timestamp`` falls on the same UTC day. Capture is
    best effort when the write key is unset, the client failed to initialize,
    or the capture fails.
    """
    client = _client_or_none()
    if not distinct_id:
        return
    props = dict(properties or {})
    # Super-property so dev and prod are separable in the shared PostHog project.
    # setdefault: a caller may override it, but every server-side event that
    # doesn't gets stamped exactly once, here (capture_once_per_owner_per_day
    # and the trial helpers all route through this function). Empty ENVIRONMENT
    # (local dev / CI) reads as "local".
    props.setdefault("environment", settings.ENVIRONMENT or "local")
    if set_person:
        props["$set"] = {**props.get("$set", {}), **set_person}
    if set_once:
        props["$set_once"] = {**props.get("$set_once", {}), **set_once}
    if client is not None:
        _send(client, distinct_id, event, props, event_uuid, timestamp)


async def capture_durable_crash(
    *, distinct_id: str, properties: dict, event_uuid: str, day: date, attempt: int
) -> Literal["accepted", "drop", "retry"]:
    """Return the outcome for this UUID, independently of the normal SDK outbox."""
    if not settings.POSTHOG_PROJECT_WRITE_KEY:
        return "retry"
    from posthog.request import determine_server_host

    host = determine_server_host(settings.POSTHOG_HOST or "https://us.posthog.com")
    now = datetime.now(timezone.utc).isoformat()
    payload = {
        "created_at": now,
        "batch": [
            {
                "distinct_id": distinct_id,
                "event": "problem_raised",
                "uuid": event_uuid,
                "timestamp": datetime.combine(day, time.min, timezone.utc).isoformat(timespec="milliseconds"),
                "options": {"disable_skew_correction": True},
                "properties": properties | {"environment": settings.ENVIRONMENT or "local"},
            }
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            res = await client.post(
                f"{host.rstrip('/')}/i/v1/analytics/events",
                json=payload,
                headers={
                    "Authorization": f"Bearer {settings.POSTHOG_PROJECT_WRITE_KEY}",
                    "User-Agent": "spark-backend/1.0",
                    "PostHog-Sdk-Info": "spark-backend/1.0",
                    "PostHog-Request-Id": str(uuid.uuid5(uuid.UUID(event_uuid), "capture-request")),
                    "PostHog-Attempt": str(attempt),
                    "PostHog-Request-Timestamp": now,
                },
            )
            if res.status_code != 200:
                return "retry"
            # Capture v1 documents affirmative results per UUID. A batch-level 200 cannot close the report.
            # https://posthog.com/docs/api/capture-v1#per-event-results
            data = res.json()
            results = data.get("results") if isinstance(data, dict) else None
            result = results.get(event_uuid) if isinstance(results, dict) else None
            outcome = result.get("result") if isinstance(result, dict) else None
            if outcome in ("ok", "warning"):
                return "accepted"
            return "drop" if outcome == "drop" else "retry"
    except (httpx.HTTPError, ValueError):
        logger.warning("PostHog crash capture unavailable")
        return "retry"


def alias_product_person(*, person_id: str, anonymous_id: str) -> None:
    """Join an anonymous distinct id (a Spark install) onto a person, so its earlier events count as theirs.
    PostHog's `$create_alias` (posthog-python `alias(previous_id, distinct_id)`) adds `distinct_id` to the
    person `previous_id` already names; PostHog refuses it only when the added id is itself an identified
    person, which an install id never is. Best-effort like `capture_product_event`: never raises."""
    client = _client_or_none()
    if client is None or not person_id or not anonymous_id:
        return
    try:
        client.alias(previous_id=person_id, distinct_id=anonymous_id)
    except Exception:
        logger.warning("PostHog alias failed (person=%s)", person_id, exc_info=True)


def flush() -> None:
    """Block until every event captured so far has been sent. Best effort: never raises."""
    try:
        if (client := _client_or_none()) is not None:
            client.flush()
    except Exception:
        logger.warning("PostHog flush failed", exc_info=True)


def _send(
    client: Any, distinct_id: str, event: str, props: dict, event_uuid: str | None, timestamp: datetime | None
) -> None:
    try:
        options: dict[str, str | datetime] = {"uuid": event_uuid} if event_uuid else {}
        if timestamp is not None:
            options["timestamp"] = timestamp
        client.capture(distinct_id, event, props, **options)
    except Exception:
        logger.warning("PostHog capture failed (event=%s owner=%s)", event, distinct_id, exc_info=True)
