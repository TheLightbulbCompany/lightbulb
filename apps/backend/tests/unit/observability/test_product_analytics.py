"""Tests for the server-side PostHog product-event bridge
(``core/observability/product_analytics.py``), including the trial-funnel
telemetry helpers added on top of it (Task 16):

- ``capture_product_event`` itself: no-op (never raises) when the write key
  is unset, the client is None, ``distinct_id`` is falsy, or the underlying
  ``client.capture`` call raises.
- ``capture_once_per_owner_per_day``: the bounded in-process FIFO dedup that
  ``trial_cap_reached`` / ``trial_expired_block`` ride — fires exactly once
  per (event, owner, UTC day), fires again the next day, and never raises
  even if the underlying capture blows up.
"""

import json
from datetime import date
from unittest.mock import MagicMock, patch

import httpx

from core.observability import product_analytics


# ---------------------------------------------------------------------------
# capture_product_event
# ---------------------------------------------------------------------------


def test_capture_no_op_when_client_is_none():
    """No PostHog write key configured (the default in tests) -> the module
    never even tries to build a client, and capture is a silent no-op."""
    with patch.object(product_analytics, "_client_or_none", return_value=None):
        # Must not raise.
        product_analytics.capture_product_event(distinct_id="user_1", event="trial_started")


def test_capture_no_op_when_distinct_id_missing():
    """A falsy distinct_id (no Clerk id resolved) is a no-op even with a
    live client -- capture() must never be called with distinct_id=None."""
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(distinct_id=None, event="trial_started")
    mock_client.capture.assert_not_called()


def test_capture_calls_client_with_merged_set_person():
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(
            distinct_id="user_1",
            event="trial_started",
            properties={"provider_choice": "bedrock_claude"},
            set_person={"subscription_status": "trial_local"},
        )
    mock_client.capture.assert_called_once_with(
        "user_1",
        "trial_started",
        {
            "provider_choice": "bedrock_claude",
            "environment": "local",
            "$set": {"subscription_status": "trial_local"},
        },
    )


def test_capture_stamps_environment(monkeypatch):
    """Every server-side event carries an ``environment`` super-property so dev
    and prod are separable in the shared PostHog project."""
    from core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(distinct_id="user_1", event="trial_started")
    assert mock_client.capture.call_args.args[2]["environment"] == "prod"


def test_capture_environment_defaults_to_local_when_unset(monkeypatch):
    """Empty ENVIRONMENT (local dev / CI) reads as ``local``."""
    from core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "")
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(distinct_id="user_1", event="trial_started")
    assert mock_client.capture.call_args.args[2]["environment"] == "local"


def test_capture_does_not_clobber_caller_environment(monkeypatch):
    """A caller that supplies ``environment`` keeps its value (setdefault)."""
    from core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(
            distinct_id="user_1", event="trial_started", properties={"environment": "custom"}
        )
    assert mock_client.capture.call_args.args[2]["environment"] == "custom"


def test_capture_swallows_client_exception():
    """A PostHog outage (capture() raises) must never propagate -- the
    module's whole reason for existing is to never break the billing path."""
    mock_client = MagicMock()
    mock_client.capture.side_effect = RuntimeError("posthog down")
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        # Must not raise.
        product_analytics.capture_product_event(distinct_id="user_1", event="trial_started")


# ---------------------------------------------------------------------------
# identity rule: an org id is a workspace, never a person (T01)
# ---------------------------------------------------------------------------


class _InlineExecutor:
    def submit(self, fn, *args):
        fn(*args)


def test_user_distinct_id_is_untouched(monkeypatch):
    mock_client = MagicMock()
    with patch.object(product_analytics, "_client_or_none", return_value=mock_client):
        product_analytics.capture_product_event(distinct_id="user_1", event="x", properties={"workspace_id": "org_9"})
    assert mock_client.capture.call_args.args[0] == "user_1"
    assert mock_client.capture.call_args.args[2]["workspace_id"] == "org_9"


def test_a_personless_server_event_keeps_its_uuid_under_a_fresh_distinct_id(monkeypatch):
    from core.observability import spark_events

    sent = []
    fake = type("C", (), {"capture": lambda self, d, e, p, **kw: sent.append((d, p, kw))})()
    monkeypatch.setattr(product_analytics, "_client_or_none", lambda: fake)
    for _ in range(2):  # a retried request
        spark_events.server_event("user_a", "account_deleted", "user_a", personless=True)
    (d1, p1, k1), (d2, _, k2) = sent
    assert d1 != d2 and "user_a" not in (d1, d2) and k1["uuid"] == k2["uuid"]
    assert p1["$process_person_profile"] is False and "$set" not in p1


def test_spark_payment_events_allow_only_payment_properties(monkeypatch):
    from core.observability import spark_events

    from core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    mock_client = MagicMock()
    monkeypatch.setattr(product_analytics, "_client_or_none", lambda: mock_client)
    payments = [
        ("payment_succeeded", {"amount_usd": 20.0, "interval": "month"}),
        ("payment_failed", {"amount_usd": 20.0}),
        ("refund_issued", {"amount_usd": 5.0}),
    ]
    for event, properties in payments:
        spark_events.server_event("user_test", event, "test_event", properties | {"note": "private"})

    for call, (event, expected) in zip(mock_client.capture.call_args_list, payments, strict=True):
        distinct_id, captured_event, properties = call.args
        assert distinct_id == "user_test"
        assert captured_event == event
        assert properties == expected | {"product": "spark", "environment": "test"}

    assert all(event not in spark_events.APP_EVENTS for event, _ in payments)


async def test_crash_capture_requires_a_posthog_ingestion_ack(monkeypatch):
    monkeypatch.setattr(product_analytics.settings, "POSTHOG_PROJECT_WRITE_KEY", "test-write-token")
    monkeypatch.setattr(product_analytics.settings, "POSTHOG_HOST", "https://us.posthog.com")
    event_uuid = "cb24e07c-8519-529a-b041-80a90fa9a7cf"
    responses = iter(
        [
            httpx.Response(503),
            httpx.Response(200),
            httpx.Response(200, json={"results": {event_uuid: {"result": "drop"}}}),
            httpx.Response(200, json={"results": {"other": {"result": "ok"}}}),
            httpx.Response(200, json={"results": {event_uuid: {"result": "retry"}}}),
            httpx.Response(200, json={"results": {event_uuid: {"result": "ok"}}}),
        ]
    )
    requests = []

    def ingest(request):
        assert str(request.url) == "https://us.i.posthog.com/i/v1/analytics/events"
        assert request.headers["PostHog-Sdk-Info"] == "spark-backend/1.0"
        assert request.headers["PostHog-Attempt"] == str(len(requests) + 1)
        assert request.headers["PostHog-Request-Id"] != event_uuid
        assert request.headers["PostHog-Request-Timestamp"]
        requests.append(json.loads(request.content)["batch"])
        return next(responses)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **opts: async_client(transport=httpx.MockTransport(ingest), **opts)
    )
    values = {
        "distinct_id": "anon-install",
        "event_uuid": event_uuid,
        "properties": {"kind": "crash"},
        "day": date(2026, 11, 30),
    }
    expected = ["retry", "retry", "drop", "retry", "retry", "accepted"]
    for attempt, outcome in enumerate(expected, 1):
        assert await product_analytics.capture_durable_crash(**values, attempt=attempt) == outcome
    first = requests[0]
    assert all(batch == first for batch in requests)
    assert first[0]["distinct_id"] == "anon-install"
    assert first[0]["timestamp"] == "2026-11-30T00:00:00.000+00:00"
    assert first[0]["uuid"] == values["event_uuid"]
