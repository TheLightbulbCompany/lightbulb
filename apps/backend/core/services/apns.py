"""Apple Push Notification service: one sealed alert to one phone, token-based auth over HTTP/2.

Spark's relay hands an alert over (`routers/os_relay.py`) when the phone has no live socket. The backend never sees the
alert's text: `e` is the engine's sealed envelope, which the phone's notification service extension opens
(`mutable-content`); the visible title and body here are only the generic fallback.

`APNS_KEY` (Secrets Manager `lightbulb/<env>/apns_key`) is JSON, one key per APNs environment (new team keys are
Sandbox-only or Production-only; a key made for both is listed under both):

    {"team_id": "<10 chars>", "sandbox": {"key_id": "<10 chars>", "p8": "<the .p8 PEM>"}, "production": {...}}

Anything else, such as the CDK placeholder, is "unconfigured": nothing is sent and one warning is logged.

Apple's rules followed (developer.apple.com/documentation/usernotifications: "Sending notification requests to APNs",
"Establishing a token-based connection to APNs", "Handling notification responses from APNs", read 2026-11-30):
HTTP/2 to api[.sandbox].push.apple.com; payload at most 4,096 bytes; `apns-collapse-id` at most 64 bytes; the ES256
provider token (`kid`, `iss` team id, `iat`) refreshed no more than every 20 minutes and no less than every 60; 410
(Unregistered, ExpiredToken) and 400 BadDeviceToken mean the device token is dead; ExpiredProviderToken means make a
new provider token. No retries: an alert is only a nudge, and the question still shows on the Mac.

Never logged: the device token, the provider token, the key, the envelope."""

import json
import logging
import time
from typing import Literal

import httpx
import jwt

from core.config import settings

logger = logging.getLogger(__name__)

Result = Literal["sent", "gone", "failed", "unconfigured"]

HOSTS = {"sandbox": "https://api.sandbox.push.apple.com", "production": "https://api.push.apple.com"}
PAYLOAD_MAX = 4_096
TOKEN_MAX_AGE_S = 50 * 60  # inside Apple's 20-60 minute window
EXPIRES_S = 180  # an alert older than this is stale: the question has likely moved on
_TIMEOUT_S = 10.0
_GONE = {"BadDeviceToken", "Unregistered", "ExpiredToken"}

_tokens: dict[str, tuple[str, int]] = {}  # apns_env -> (provider token, iat)
_warned = False


def _now() -> int:
    return int(time.time())


def _provider_token(apns_env: str, now: int) -> str | None:
    """The cached ES256 provider token for `apns_env`, remade after TOKEN_MAX_AGE_S; None when the key is unusable."""
    cached = _tokens.get(apns_env)
    if cached and now - cached[1] < TOKEN_MAX_AGE_S:
        return cached[0]
    try:
        key = json.loads(settings.APNS_KEY)
        team, env_key = key["team_id"], key[apns_env]
        token = jwt.encode(
            {"iss": team, "iat": now}, env_key["p8"], algorithm="ES256", headers={"kid": env_key["key_id"]}
        )
    except Exception:  # noqa: BLE001  not JSON, a missing field, a bad PEM: all mean "no usable key"
        return None
    _tokens[apns_env] = (token, now)
    return token


async def send_alert(token: str, apns_env: str, alert_id: str, env: str, from_device: str) -> Result:
    """Send one alert. `gone` tells the relay to clear the device's push token."""
    global _warned
    now = _now()
    provider = _provider_token(apns_env, now)
    if provider is None:
        if not _warned:
            _warned = True
            logger.warning("apns: APNS_KEY is not configured; phone alerts are not sent")
        return "unconfigured"
    payload = json.dumps(
        {
            "aps": {"alert": {"title": "Spark", "body": "Spark needs you"}, "mutable-content": 1},
            "e": env,
            "f": from_device,
        },
        separators=(",", ":"),
    ).encode()
    if len(payload) > PAYLOAD_MAX:
        logger.warning("apns: alert %s refused, %d bytes over Apple's limit", alert_id, len(payload))
        return "failed"
    headers = {
        "authorization": f"bearer {provider}",
        "apns-push-type": "alert",
        "apns-topic": settings.APNS_TOPIC,
        "apns-priority": "10",
        "apns-expiration": str(now + EXPIRES_S),
        "apns-collapse-id": alert_id,
        "content-type": "application/json",
    }
    # ponytail: one connection per alert (alerts are a few per person per day); keep a shared HTTP/2 client if volume grows.
    try:
        async with httpx.AsyncClient(http2=True, timeout=_TIMEOUT_S) as client:
            r = await client.post(f"{HOSTS[apns_env]}/3/device/{token}", content=payload, headers=headers)
    except httpx.HTTPError as e:
        logger.warning("apns: alert %s not sent: %s", alert_id, type(e).__name__)
        return "failed"
    if r.status_code == 200:
        return "sent"
    try:
        reason = r.json().get("reason", "")
    except ValueError:
        reason = ""
    logger.warning("apns: alert %s refused: %d %s (%s)", alert_id, r.status_code, reason, apns_env)
    if r.status_code == 410 or reason in _GONE:
        return "gone"
    if reason in ("ExpiredProviderToken", "InvalidProviderToken"):
        _tokens.pop(apns_env, None)  # the next alert makes a new one
    return "failed"
