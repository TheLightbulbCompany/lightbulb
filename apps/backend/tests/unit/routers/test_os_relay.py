"""The relay's push hand-off (POST /api/v1/os/relay/push) and forgetting a user at the relay (core/services/relay.py),
including the Clerk `user.deleted` webhook's call to it. `DELETE /os/account`'s cases are in test_os.py."""

import json

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient

from core.config import settings
from core.services import apns, relay
from main import app

SECRET = "s" * 64
GOOD = {"token": "ab" * 32, "apnsEnv": "sandbox", "alertId": "a1", "env": "SEALED", "from": "device-mac1"}


@pytest.fixture(autouse=True)
def relay_settings(monkeypatch):
    monkeypatch.setattr(settings, "RELAY_SECRET", SECRET)
    monkeypatch.setattr(settings, "RELAY_URL", "https://spark-relay-dev.example.workers.dev")


async def post(path, body=None, headers=None, content=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(f"/api/v1{path}", json=body, content=content, headers=headers or {})


async def push(body=GOOD, secret=SECRET):
    return await post("/os/relay/push", body, {"X-Relay-Secret": secret} if secret is not None else {})


@pytest.fixture
def sent(monkeypatch):
    calls = []
    answer = ["sent"]

    async def fake(token, apns_env, alert_id, env, from_device):
        calls.append((token, apns_env, alert_id, env, from_device))
        return answer[0]

    monkeypatch.setattr(apns, "send_alert", fake)
    return calls, answer


@pytest.mark.parametrize("secret", [None, "", "wrong", SECRET + "x"])
async def test_push_wrong_secret_403(sent, secret):
    assert (await push(secret=secret)).status_code == 403
    assert sent[0] == []


async def test_push_403_when_the_backend_has_no_secret(sent, monkeypatch):
    monkeypatch.setattr(settings, "RELAY_SECRET", "")
    assert (await push(secret="")).status_code == 403


@pytest.mark.parametrize(
    "change",
    [
        {"token": "ab" * 31},
        {"token": "zz" * 32},
        {"token": "ab" * 101},
        {"apnsEnv": "dev"},
        {"alertId": ""},
        {"alertId": "a" * 65},
        {"alertId": "é"},
        {"env": ""},
        {"env": "x" * 4_001},
        {"from": "short"},
        {"from": None},
    ],
)
async def test_push_body_validation_422(sent, change):
    assert (await push({**GOOD, **change})).status_code == 422
    assert sent[0] == []


@pytest.mark.parametrize("result", ["sent", "gone", "failed"])
async def test_push_calls_send_alert_and_returns_its_result(sent, result):
    sent[1][0] = result
    r = await push({**GOOD, "apnsEnv": "production", "env": "x" * 4_000})
    assert r.status_code == 200 and r.json() == {"result": result}
    assert sent[0] == [("ab" * 32, "production", "a1", "x" * 4_000, "device-mac1")]


async def test_push_unconfigured_is_503_with_the_result(sent):
    sent[1][0] = "unconfigured"
    r = await push()
    assert r.status_code == 503 and r.json() == {"result": "unconfigured"}


# --- forget_user --------------------------------------------------------------------------------------------------


def relay_answers(status=204, error=None):
    m = respx.mock(assert_all_called=False)
    route = m.route().mock(side_effect=error) if error else m.route().mock(return_value=httpx.Response(status))
    return m, route


async def test_forget_user_deletes_at_the_relay_with_the_secret():
    m, route = relay_answers()
    with m:
        await relay.forget_user("user_a")
        req = route.calls.last.request
        assert route.call_count == 1
    assert req.method in ("DELETE", b"DELETE")
    assert str(req.url) == "https://spark-relay-dev.example.workers.dev/internal/users/user_a"
    assert req.headers["X-Relay-Secret"] == SECRET
    assert req.headers["User-Agent"].startswith("Spark")  # workers.dev refuses default library user agents


@pytest.mark.parametrize("answer", [{"status": 403}, {"status": 500}, {"error": httpx.ConnectError("down")}])
async def test_forget_user_never_raises_and_says_it_failed(answer):
    m, _ = relay_answers(**answer)
    with m:
        assert await relay.forget_user("user_a") is False


async def test_forget_user_says_it_worked():
    m, _ = relay_answers()
    with m:
        assert await relay.forget_user("user_a") is True


async def test_forget_user_is_a_no_op_while_the_relay_is_not_deployed(monkeypatch):
    monkeypatch.setattr(settings, "RELAY_URL", "")
    m, route = relay_answers()
    with m:
        await relay.forget_user("user_a")
        assert route.call_count == 0


# --- the Clerk user.deleted webhook ---------------------------------------------------------------------------------


@pytest.fixture
def webhook(monkeypatch):
    """The webhook with its other deletion steps stubbed (they have their own tests); records the order of steps."""
    from core.repositories import user_repo
    from core.services import os_billing, posthog_admin
    from routers import webhooks

    steps = []

    def step(name):
        async def f(*a, **k):
            steps.append(name)

        return f

    monkeypatch.setattr(webhooks, "_verify_svix_signature", lambda *a, **k: None)
    monkeypatch.setattr(os_billing, "cancel_for_deleted_user", step("cancel"))
    monkeypatch.setattr(user_repo, "delete", step("users"))
    monkeypatch.setattr(posthog_admin, "delete_person", step("posthog"))
    return steps


async def deleted():
    body = json.dumps({"type": "user.deleted", "data": {"id": "user_a"}}).encode()
    return await post("/webhooks/clerk", content=body)


async def test_user_deleted_webhook_forgets_relay_user(webhook, monkeypatch):
    async def forget(uid):
        webhook.append(f"relay:{uid}")
        return True

    monkeypatch.setattr(relay, "forget_user", forget)
    r = await deleted()
    assert r.status_code == 200
    assert "relay:user_a" in webhook and webhook.index("relay:user_a") < webhook.index("posthog")


async def test_user_deleted_webhook_fails_when_relay_fails_so_svix_retries(webhook):
    m, _ = relay_answers(status=500)
    with m:
        with pytest.raises(RuntimeError):
            await deleted()
    assert "posthog" not in webhook


async def test_user_deleted_webhook_ok_while_the_relay_is_not_deployed(webhook, monkeypatch):
    monkeypatch.setattr(settings, "RELAY_URL", "")
    assert (await deleted()).status_code == 200
