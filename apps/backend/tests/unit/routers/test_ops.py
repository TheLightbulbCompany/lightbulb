import io
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import AuthContext, get_current_user
import routers.ops as ops_router


@pytest.fixture
def app() -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(ops_router.router, prefix="/api/v1/ops")
    return test_app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _as_admin(app: FastAPI) -> None:
    app.dependency_overrides[get_current_user] = lambda: AuthContext(
        user_id="user_admin", email="admin@isol8.co", human_session=True
    )


def _as_non_admin(app: FastAPI) -> None:
    app.dependency_overrides[get_current_user] = lambda: AuthContext(
        user_id="user_customer", email="customer@example.com", human_session=True
    )


@pytest.mark.parametrize("path", ["spark", "spark/check-status"])
def test_ops_reads_reject_missing_credentials(client, path):
    assert client.get(f"/api/v1/ops/{path}").status_code == 401


def test_ops_reads_reject_invalid_credentials(client):
    with patch(
        "core.auth._decode_token",
        AsyncMock(side_effect=jwt.InvalidTokenError("not a Clerk JWT")),
    ):
        response = client.get("/api/v1/ops/spark", headers=_auth("retired-agent-token"))

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["spark", "spark/check-status"])
def test_ops_reads_reject_clerk_non_admin(app, client, path):
    _as_non_admin(app)
    response = client.get(f"/api/v1/ops/{path}", headers=_auth("clerk-token"))
    assert response.status_code == 403
    assert response.json()["detail"] == "Platform admin access required"


def test_token_mint_route_is_removed(app, client):
    _as_admin(app)
    response = client.post("/api/v1/ops/token", headers=_auth("clerk-token"))
    assert response.status_code == 404


@pytest.fixture
def spark_sources(app, monkeypatch):
    from core.services.ops import spark_metrics

    _as_admin(app)
    monkeypatch.setattr("core.auth.settings.PLATFORM_ADMIN_USER_IDS", "user_admin")
    spark_metrics._cache.clear()
    spark_metrics._posthog_cache.clear()
    monkeypatch.setattr(spark_metrics, "_account_cache", None)
    endpoint = AsyncMock(
        return_value={"results": [], "as_of": datetime.now(UTC).isoformat(), "stubbed": False, "error": None}
    )
    accounts = AsyncMock(return_value=[])
    monkeypatch.setattr("core.services.posthog_admin.endpoint", endpoint)
    monkeypatch.setattr("core.services.ops.spark_accounts.account_rows", accounts)
    yield endpoint, accounts
    spark_metrics._cache.clear()
    spark_metrics._posthog_cache.clear()


def test_spark_days_param(client, spark_sources):
    endpoint, _ = spark_sources
    first = client.get("/api/v1/ops/spark?days=30", headers=_auth("clerk-token"))
    assert first.status_code == 200
    assert first.json()["data"]["overview"]["days"] == 30
    assert first.json()["data"]["usage"]["days"] == 30
    calls = endpoint.await_count
    second = client.get("/api/v1/ops/spark?days=90", headers=_auth("clerk-token"))
    assert second.json()["data"]["overview"]["days"] == 90
    assert second.json()["data"]["usage"]["days"] == 90
    assert endpoint.await_count == calls


@pytest.mark.parametrize("query", ["days=14", "days=07", "team=true", "team=2"])
def test_spark_invalid_query(client, spark_sources, query):
    assert client.get(f"/api/v1/ops/spark?{query}", headers=_auth("clerk-token")).status_code == 422
    for source in spark_sources:
        source.assert_not_awaited()


def test_spark_team_param_uses_team_endpoints(client, spark_sources):
    endpoint, accounts = spark_sources
    assert client.get("/api/v1/ops/spark?team=1", headers=_auth("clerk-token")).status_code == 200
    assert endpoint.await_args_list and all(call.args[0].endswith("_team") for call in endpoint.await_args_list)
    accounts.assert_awaited_once_with(consistent=True)


def test_spark_uses_conversation_snapshot_and_current_account_time(client, spark_sources):
    from datetime import UTC, datetime

    endpoint, accounts = spark_sources
    snapshot = datetime(2026, 11, 24, 10, 55, tzinfo=UTC)
    accounts.return_value = [
        {
            "user_id": "user_example",
            "email": "example@example.test",
            "os_created_at": int(snapshot.timestamp()) + 60,
        }
    ]

    async def posthog(stem, *_args, **_kwargs):
        if stem.endswith("_conversations"):
            return {
                "results": [
                    ["person", "", "", "2026-11-24", 9, 0, 0, 1],
                    ["person", "", "", "2026-11-24", 10, 0, 0, 2],
                ],
                "as_of": snapshot.isoformat(),
                "stubbed": False,
                "error": None,
            }
        return {"results": [], "as_of": "2026-11-23T10:00:00Z", "stubbed": False, "error": None}

    endpoint.side_effect = posthog
    response = client.get("/api/v1/ops/spark", headers=_auth("clerk-token"))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"data", "freshness_ts", "source_state", "errors"}
    data = body["data"]
    assert data["activity_through"] == "2026-11-24T10:00:00+00:00"
    assert data["generated_at"] == "2026-11-23T10:00:00+00:00"
    assert data["overview"]["tiles"]["users"]["value"] == 1
    assert data["overview"]["tiles"]["conversations"]["value"] == 1
    assert data["usage"]["voice_vs_typed"] == {"voice": 0, "typed": 1}


def test_spark_accounts_failure_blocks_default_metrics_and_preserves_team_usage(client, spark_sources):
    endpoint, accounts = spark_sources
    accounts.side_effect = RuntimeError("private database details")
    response = client.get("/api/v1/ops/spark", headers=_auth("clerk-token"))
    assert response.status_code == 200
    assert response.json()["source_state"] == "unavailable"
    assert response.json()["data"] is None
    assert response.json()["errors"] == [{"domain": "dynamodb:accounts", "reason": "read failed"}]
    endpoint.assert_not_awaited()

    response = client.get("/api/v1/ops/spark?team=1", headers=_auth("clerk-token"))
    assert response.status_code == 200
    body = response.json()
    assert body["source_state"] == "partial"
    assert body["errors"] == [{"domain": "dynamodb:accounts", "reason": "read failed"}]
    assert body["data"]["unavailable"] == ["overview"]
    assert body["data"]["overview"] is None
    assert body["data"]["usage"]["voice_vs_typed"] == {"voice": 0, "typed": 0}
    assert "downloads" not in body["data"]
    assert "private database details" not in response.text
    accounts.assert_awaited_once_with(consistent=True)


@pytest.mark.parametrize(
    "path",
    [
        "people/user_Test",
        "traces/user_Test/2026-11-30",
        "tools",
    ],
)
def test_spark_people_routes_require_admin(app, client, path):
    _as_non_admin(app)
    assert client.get(f"/api/v1/ops/spark/{path}", headers=_auth("clerk-token")).status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        "people/user_Bad.id",
        "people/user_Test?before=invalid",
        "traces/user_Bad.id/2026-11-30",
        "traces/user_Test/2026-1-30",
        "traces/user_Test/2026-02-30",
    ],
)
def test_spark_people_reject_invalid_parameters(app, client, monkeypatch, path):
    _as_admin(app)
    monkeypatch.setattr("core.auth.settings.PLATFORM_ADMIN_USER_IDS", "user_admin")
    assert client.get(f"/api/v1/ops/spark/{path}", headers=_auth("clerk-token")).status_code == 422


def test_person_trace_lookup_passes_exact_task_and_team_selection(app, client, monkeypatch):
    from core.services.ops import spark_people

    _as_admin(app)
    monkeypatch.setattr("core.auth.settings.PLATFORM_ADMIN_USER_IDS", "user_admin")
    consent = spark_people.TraceConsent(None, 2, 1)
    eligibility = AsyncMock(
        side_effect=[None, consent, consent, consent, None, consent, spark_people.TraceConsent(None, 3, 1)]
    )
    traces = AsyncMock(return_value={"tasks": [], "partial": True})
    monkeypatch.setattr(spark_people, "trace_consent", eligibility)
    monkeypatch.setattr(spark_people, "traces", traces)
    url = "/api/v1/ops/spark/traces/user_Test/2026-11-30?task=dlg_sample"
    headers = _auth("clerk-token")
    assert client.get(url, headers=headers).status_code == 404
    traces.assert_not_awaited()
    assert client.get(f"{url}&exact_upload=invalid", headers=headers).status_code == 422
    response = client.get(f"{url}&team=1&exact_upload=1", headers=headers)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"tasks": [], "partial": True}
    traces.assert_awaited_once_with("user_Test", "2026-11-30", "dlg_sample", exact_upload=True, cutoff_ns=2)
    assert client.get(f"{url}&team=1", headers=headers).status_code == 404
    assert client.get(f"{url}&team=1", headers=headers).status_code == 404
    assert traces.await_count == 3


def test_people_search_requires_admin(app, client):
    _as_non_admin(app)
    response = client.post("/api/v1/ops/spark/people", headers=_auth("clerk-token"), json={"email": "sample"})
    assert response.status_code == 403


def test_people_search_is_post_only_and_private(app, client, monkeypatch):
    from core.services.ops import spark_people

    _as_admin(app)
    monkeypatch.setattr("core.auth.settings.PLATFORM_ADMIN_USER_IDS", "user_admin")
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(spark_people, "search", search)
    url = "/api/v1/ops/spark/people"
    headers = _auth("clerk-token")
    assert client.get(url, headers=headers, params={"email": "sample"}).status_code == 405
    assert client.post(url, headers=headers, json={"email": ""}).status_code == 422
    response = client.post(url, headers=headers, json={"email": "sample", "team": "1"})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == []
    search.assert_awaited_once_with("sample", True)


@pytest.mark.parametrize("team", ["0", "1"])
@pytest.mark.parametrize("item", [None, {"os_deleted_at": 1}, {"os_analytics_off": True}])
def test_direct_trace_requires_live_eligible_account(app, client, monkeypatch, team, item):
    from unittest.mock import Mock

    from core.services.ops import spark_people

    _as_admin(app)
    monkeypatch.setattr("core.auth.settings.PLATFORM_ADMIN_USER_IDS", "user_admin")
    table = Mock()
    table.get_item.return_value = {"Item": {"user_id": "user_Test", **item}} if item is not None else {}
    monkeypatch.setattr(spark_people, "get_table", lambda name: table)
    traces = AsyncMock(return_value={"tasks": [], "partial": False})
    monkeypatch.setattr(spark_people, "traces", traces)
    response = client.get(
        "/api/v1/ops/spark/traces/user_Test/2026-11-30",
        headers=_auth("clerk-token"),
        params={"team": team, "task": "dlg_sample"},
    )
    assert response.status_code == 404
    table.get_item.assert_called_once_with(Key={"user_id": "user_Test"}, ConsistentRead=True)
    traces.assert_not_awaited()


@pytest.mark.parametrize(
    "state, warning", [("ok", False), ("mismatch", True), ("unavailable", True), ("missing", True), ("stale", True)]
)
def test_spark_check_status_uses_only_reconciliation_store(client, spark_sources, monkeypatch, state, warning):
    from core.observability import spark_store

    ran_at = datetime.now(UTC) - (timedelta(hours=37) if state == "stale" else timedelta(minutes=1))
    day = (ran_at.date() - timedelta(days=1)).isoformat()
    checks = [
        *(
            {"name": name, "ours": 0, "theirs": 0, "ok": True}
            for name in (
                "Paying people",
                "Revenue yesterday",
                "Voice seconds",
                "Outside accounts",
                "Dev leak",
            )
        ),
        {
            "name": "Voice cost yesterday",
            "ours": 0.004 if state == "mismatch" else 0,
            "theirs": 0,
            "ok": state != "mismatch",
        },
    ]
    report = {"day": day, "ran_at": ran_at.isoformat(), "checks": checks}
    s3 = Mock()
    s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": f"data/checks/{day}.json"}]}]
    if state == "missing":
        s3.get_paginator.return_value.paginate.return_value = []
    if state == "unavailable":
        s3.get_object.side_effect = TimeoutError
    else:
        s3.get_object.return_value = {"Body": io.BytesIO(json.dumps(report).encode())}
    monkeypatch.setattr(spark_store.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(spark_store, "_client", lambda: s3)

    response = client.get("/api/v1/ops/spark/check-status", headers=_auth("clerk-token"))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"needs_attention": warning}
    for source in spark_sources:
        source.assert_not_awaited()
