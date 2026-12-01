"""Human operator diagnostics for the platform-admin console."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Annotated, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from core.auth import AuthContext, require_platform_admin
from core.services.ops import envelope as env
from core.services.ops import spark_people

router = APIRouter()


@router.get("/spark")
async def get_spark(
    days: Literal["7", "30", "90"] = "7",
    team: Literal["0", "1"] = "0",
    _auth: AuthContext = Depends(require_platform_admin),
):
    """Spark product metrics (PostHog HogQL), 5 min cache. Unconfigured PostHog -> unavailable envelope."""
    from core.services.ops import spark_metrics

    data, state, errors = await spark_metrics.compute(include_team=team == "1", days=int(days))
    return env.envelope(data, source_state=state, errors=errors)


Admin = Annotated[AuthContext, Depends(require_platform_admin)]
UserId = Annotated[str, Path(pattern=spark_people.USER_ID, max_length=80)]


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/spark/people")
async def search_spark_people(
    email: Annotated[str, Query(min_length=1, max_length=254)], response: Response, _auth: Admin
):
    _private(response)
    return await spark_people.search(email)


@router.get("/spark/people/{user_id}")
async def get_spark_person(
    user_id: UserId,
    response: Response,
    _auth: Admin,
    before: Annotated[str | None, Query(pattern=spark_people.CURSOR)] = None,
):
    _private(response)
    person = await spark_people.person(user_id, before)
    if person is None:
        raise HTTPException(404, "Spark account not found")
    return person


@router.get("/spark/traces/{user_id}/{day}")
async def get_spark_traces(
    user_id: UserId,
    day: Annotated[str, Path(pattern=spark_people.DAY)],
    response: Response,
    _auth: Admin,
):
    _private(response)
    try:
        date.fromisoformat(day)
    except ValueError:
        raise HTTPException(422, "Invalid UTC day") from None
    try:
        return await asyncio.wait_for(spark_people.traces(user_id, day), timeout=22)
    except (BotoCoreError, ClientError, TimeoutError):
        raise HTTPException(503, "Trace store unavailable") from None


@router.get("/spark/tools")
async def get_spark_tools(response: Response, _auth: Admin, team: Literal["0", "1"] = "0"):
    _private(response)
    try:
        return await asyncio.wait_for(spark_people.top_tools(team == "1"), timeout=22)
    except (BotoCoreError, ClientError, TimeoutError):
        raise HTTPException(503, "Trace store unavailable") from None
