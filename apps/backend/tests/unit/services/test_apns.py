"""APNs sending (core/services/apns.py) against a fake Apple: respx answers every request (respx 0.20.2 does not match
URLs under httpx 0.28, so one catch-all route records the calls and the tests read the URL). The P-256 key is made here.
"""

import json

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from core.config import settings
from core.services import apns

TOKEN = "ab" * 32
NOW = 1_800_000_000

_priv = ec.generate_private_key(ec.SECP256R1())
P8 = _priv.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
PUB = _priv.public_key()
KEY = {
    "team_id": "TEAM123456",
    "sandbox": {"key_id": "SANDKEY123", "p8": P8},
    "production": {"key_id": "PRODKEY123", "p8": P8},
}


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(apns, "_now", lambda: now[0])
    monkeypatch.setattr(apns, "_tokens", {})
    monkeypatch.setattr(apns, "_warned", False)
    monkeypatch.setattr(settings, "APNS_KEY", json.dumps(KEY))
    monkeypatch.setattr(settings, "APNS_TOPIC", "co.isol8.mobile")
    return now


def apple(*responses: httpx.Response):
    """A fake Apple that answers with `responses` in turn (the last one repeats)."""
    answers = list(responses) or [httpx.Response(200)]

    def answer(request):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    m = respx.mock(assert_all_called=False)
    route = m.route().mock(side_effect=answer)
    return m, route


async def send(env="SEALED", apns_env="sandbox", alert_id="a1"):
    return await apns.send_alert(TOKEN, apns_env, alert_id, env, "device-mac1")


async def test_payload_and_headers(clock):
    m, route = apple()
    with m:
        assert await send() == "sent"
        req = route.calls.last.request
    assert req.method in ("POST", b"POST")  # respx 0.20.2 hands httpx 0.28 requests over as bytes
    assert str(req.url) == f"https://api.sandbox.push.apple.com/3/device/{TOKEN}"
    assert req.headers["apns-push-type"] == "alert"
    assert req.headers["apns-topic"] == "co.isol8.mobile"
    assert req.headers["apns-priority"] == "10"
    assert req.headers["apns-expiration"] == str(NOW + 180)
    assert req.headers["apns-collapse-id"] == "a1"
    assert req.headers["authorization"].startswith("bearer ")
    assert json.loads(req.content) == {
        "aps": {"alert": {"title": "Spark", "body": "Spark needs you"}, "mutable-content": 1},
        "e": "SEALED",
        "f": "device-mac1",
    }


async def test_jwt_header_and_claims_reused_under_20_min_and_remade_after_50(clock):
    m, route = apple()
    with m:
        await send()
        first = route.calls.last.request.headers["authorization"].removeprefix("bearer ")
        clock[0] += 20 * 60
        await send()
        assert route.calls.last.request.headers["authorization"].removeprefix("bearer ") == first
        clock[0] += 31 * 60
        await send()
        third = route.calls.last.request.headers["authorization"].removeprefix("bearer ")
    assert third != first
    no_iat = {"verify_iat": False}  # NOW is in the future
    assert jwt.get_unverified_header(first) == {"alg": "ES256", "kid": "SANDKEY123", "typ": "JWT"}
    assert jwt.decode(first, PUB, algorithms=["ES256"], options=no_iat) == {"iss": "TEAM123456", "iat": NOW}
    assert jwt.decode(third, PUB, algorithms=["ES256"], options=no_iat)["iat"] == NOW + 51 * 60


async def test_sandbox_vs_production_host(clock):
    m, route = apple()
    with m:
        await send(apns_env="production")
        prod = route.calls.last.request
        await send(apns_env="sandbox")
        sand = route.calls.last.request
    assert prod.url.host == "api.push.apple.com" and sand.url.host == "api.sandbox.push.apple.com"
    assert jwt.get_unverified_header(prod.headers["authorization"][7:])["kid"] == "PRODKEY123"


async def test_410_is_gone(clock):
    m, _ = apple(httpx.Response(410, json={"reason": "Unregistered", "timestamp": NOW * 1000}))
    with m:
        assert await send() == "gone"


async def test_400_bad_device_token_is_gone(clock):
    m, _ = apple(httpx.Response(400, json={"reason": "BadDeviceToken"}))
    with m:
        assert await send() == "gone"


async def test_other_400_is_failed_with_no_retry(clock):
    m, route = apple(httpx.Response(400, json={"reason": "BadTopic"}))
    with m:
        assert await send() == "failed"
        assert route.call_count == 1


async def test_403_expired_provider_token_remakes_the_jwt_next_time_and_returns_failed(clock):
    m, route = apple(httpx.Response(403, json={"reason": "ExpiredProviderToken"}), httpx.Response(200))
    with m:
        assert await send() == "failed"
        first = route.calls.last.request.headers["authorization"]
        clock[0] += 1
        assert await send() == "sent"
        second = route.calls.last.request.headers["authorization"]
        assert route.call_count == 2 and first != second


async def test_unreachable_apple_is_failed(clock):
    m, _ = apple()
    m.routes.clear()
    m.route().mock(side_effect=httpx.ConnectError("down"))
    with m:
        assert await send() == "failed"


async def test_over_4_kb_is_refused_without_a_request(clock):
    m, route = apple()
    with m:
        assert await send(env="x" * 4_096) == "failed"
        assert route.call_count == 0


async def test_an_alert_of_alert_sealed_max_fits(clock):
    """The engine keeps a sealed alert within ALERT_SEALED_MAX (2,900); with a 64-character device id it still fits."""
    m, _ = apple()
    with m:
        assert await apns.send_alert(TOKEN, "sandbox", "a" * 64, "x" * 2_900, "d" * 64) == "sent"


@pytest.mark.parametrize("value", ["", "Xy7#placeholder-from-cdk", json.dumps({"team_id": "T"}), "[]"])
async def test_unconfigured_key_is_unconfigured_with_one_warning(clock, monkeypatch, caplog, value):
    monkeypatch.setattr(settings, "APNS_KEY", value)
    m, route = apple()
    with m, caplog.at_level("WARNING", logger="core.services.apns"):
        assert await send() == "unconfigured"
        assert await send() == "unconfigured"
        assert route.call_count == 0
    assert len([r for r in caplog.records if r.name == "core.services.apns"]) == 1


async def test_a_bad_p8_is_unconfigured(clock, monkeypatch):
    monkeypatch.setattr(settings, "APNS_KEY", json.dumps({**KEY, "sandbox": {"key_id": "K", "p8": "not a key"}}))
    m, route = apple()
    with m:
        assert await send() == "unconfigured"
        assert route.call_count == 0


async def test_nothing_secret_is_logged(clock, caplog):
    """apns's own lines (httpx's URL line is silenced app-wide by core/observability/logging.py)."""
    m, _ = apple(httpx.Response(400, json={"reason": "BadTopic"}))
    with m, caplog.at_level("DEBUG", logger="core.services.apns"):
        await send(env="SEALED-ENVELOPE")
    text = " ".join(r.getMessage() for r in caplog.records if r.name == "core.services.apns")
    assert "BadTopic" in text
    assert TOKEN not in text and "SEALED-ENVELOPE" not in text and "bearer" not in text.lower()
