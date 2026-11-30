"""The relay's one route on the backend: `POST /api/v1/os/relay/push`.

Spark's relay (the Cloudflare Worker in apps/relay) cannot speak HTTP/2 to Apple, so when a phone has no live socket
and the engine asked for an alert, the relay hands the alert here and `core/services/apns.py` sends it. No Clerk token:
the caller is the relay, proven by the shared `X-Relay-Secret` (403 otherwise). The envelope is sealed for the phone;
it is never logged.

Answers 200 `{"result": "sent" | "gone" | "failed"}` ("gone": the relay clears the device's push token), or 503
`{"result": "unconfigured"}` while no Apple key is stored."""

import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from core.config import settings
from core.services import apns

router = APIRouter()


def _relay(x_relay_secret: str = Header(default="")) -> None:
    if not settings.RELAY_SECRET or not hmac.compare_digest(x_relay_secret.encode(), settings.RELAY_SECRET.encode()):
        raise HTTPException(status_code=403, detail="forbidden")


class Push(BaseModel):
    model_config = ConfigDict(extra="ignore")

    token: str = Field(pattern=r"^[0-9a-fA-F]{64,200}$")
    apnsEnv: Literal["sandbox", "production"]
    alertId: str = Field(pattern=r"^[\x21-\x7e]{1,64}$")  # apns-collapse-id: at most 64 bytes
    env: str = Field(min_length=1, max_length=4_000)
    from_: str = Field(alias="from", pattern=r"^[A-Za-z0-9-]{8,64}$")


@router.post("/relay/push", dependencies=[Depends(_relay)], include_in_schema=False)
async def relay_push(p: Push):
    result = await apns.send_alert(p.token, p.apnsEnv, p.alertId, p.env, p.from_)
    return JSONResponse({"result": result}, status_code=503 if result == "unconfigured" else 200)
