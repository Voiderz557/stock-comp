"""Authenticated, explicitly enabled ticker research. All evidence is fetched server-side."""
import asyncio
import os
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.auth import Principal, require_principal
from hybrid_research.assessment import TICKER
from hybrid_research.service import ResearchService, unavailable
from hybrid_research.sources import fetch_evidence


router = APIRouter()


class Votes(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    BUY: int = Field(ge=0, le=20)
    WAIT: int = Field(ge=0, le=20)
    SELL: int = Field(ge=0, le=20)
    AVOID: int = Field(ge=0, le=20)
    as_of: str | None = Field(default=None, pattern=r"^\d{4}-\d\d-\d\d$")


class QualitativeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["explain"]
    votes: Votes | None


@router.post("/v1/research/qualitative/{ticker}")
async def qualitative_opinion(ticker: str, body: QualitativeRequest, principal: Principal = Depends(require_principal)):
    if not TICKER.fullmatch(ticker):
        raise HTTPException(422, "Invalid ticker.")
    allowed = {s.strip().lower() for s in os.getenv("STOCK_COMP_AI_ALLOWED_USERS", "").split(",") if s.strip()}
    if principal.is_demo or principal.user_id.lower() not in allowed:
        raise HTTPException(403, "AI research is unavailable for this login.")
    service = ResearchService.from_env()
    if service.reason:
        return unavailable(service.reason)
    now = datetime.now(timezone.utc)
    try:
        evidence = await asyncio.wait_for(fetch_evidence(ticker, as_of=now), 14)
        return await service.analyze(
            ticker, evidence, as_of=now, votes=body.votes.model_dump() if body.votes else None, single_attempt=True,
        )
    except TimeoutError:
        return unavailable("request_timeout")
    except (OSError, ValueError):
        return unavailable("source_unavailable")
