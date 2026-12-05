"""Public, aggregate AI metrics: `GET /api/metrics` (no sign-in).

Thirty-day aggregates of the anonymous generation events (`services/generation_metrics`):
how many generations ran and how they ended, the refusal rate, the time to first text and
the total time (median and p90), and the model cost per generation, overall and by type.
No raw events and nothing per visitor. Cached in the process for `CACHE_SECONDS`, like
`/api/status`; a lock makes requests that arrive while the cache refreshes wait for that one
refresh, so the collection is read at most once a minute."""
import asyncio
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Response
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

from app.database import get_database
from app.services.generation_metrics import summarize

router = APIRouter()

CACHE_SECONDS = 60


class LatencyStats(BaseModel):
    p50_ms: int | None
    p90_ms: int | None


class TypeStats(BaseModel):
    generations: int
    completed: int
    time_to_first_text: LatencyStats
    median_cost_usd: float | None


class MetricsResponse(BaseModel):
    window_days: int
    since: datetime
    generations: int
    outcomes: dict[str, int]
    refusal_rate: float | None
    time_to_first_text: LatencyStats
    total_time: LatencyStats
    median_cost_usd: float | None
    total_cost_usd: float
    by_type: dict[str, TypeStats]


_cache: tuple[float, dict[str, Any]] | None = None
_refresh = asyncio.Lock()


def clear_metrics_cache() -> None:
    global _cache
    _cache = None


@router.get("", response_model=MetricsResponse)
async def get_metrics(
    response: Response, db: AsyncIOMotorDatabase = Depends(get_database)
) -> MetricsResponse:
    global _cache
    response.headers["Cache-Control"] = f"public, max-age={CACHE_SECONDS}"
    cached = _cache
    if cached is None or not _fresh(cached):
        async with _refresh:
            cached = _cache  # another request may have refreshed it while this one waited
            if cached is None or not _fresh(cached):
                cached = _cache = (time.monotonic(), await summarize(db))
    return MetricsResponse(**cached[1])


def _fresh(cache: tuple[float, dict[str, Any]]) -> bool:
    return time.monotonic() - cache[0] < CACHE_SECONDS
