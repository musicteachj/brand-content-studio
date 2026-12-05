"""Anonymous generation metrics, served in aggregate at `GET /api/metrics`.

Each streamed generation (text, card, LinkedIn post, document) records one event in
`generation_metrics`: its type, how it ended, the time to its first text, its total time,
and its model cost from the ledger lines. Nothing about who asked or what they asked for is
kept: no brief, no session, no workspace. Events expire after `RETENTION` (a TTL index).

Outcomes: `complete`; `off_brief` (the scope guard set the brief aside); `declined` (the
model refused); `unavailable` (the provider was down or the stream ran past its deadline);
`error` (anything else, including an empty reply); `left` (the stream ended early: the
visitor closed it, or the server restarted during a deploy).
Times are measured on the server from when the route starts its work (after the sign-in
and workspace checks), so the retrieval and the ledger reservation count toward the time to
first text. Costs come from the ledger lines: a generation cut short counts at its reserved
(worst-case) cost, as the ledger does, since the provider may have billed it.

Recording never breaks or holds up a generation: a failed insert is logged and dropped, and
the stream stops waiting for an insert after `RECORD_TIMEOUT_S` (it may still land later). `left` covers any stream that ended
early without an outcome: a visitor who closed it, or a server restart during a deploy.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

import anyio
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import OperationFailure

from app.models.common import utcnow
from app.services.claude_calls import ModelDeclined
from app.services.scope_guard import OffBrief
from app.utils.errors import LiveAIUnavailable

logger = logging.getLogger(__name__)

Kind = Literal["text", "card", "post_pack", "document"]
Result = Literal["complete", "off_brief", "declined", "unavailable", "error", "left"]
KINDS: tuple[Kind, ...] = ("text", "card", "post_pack", "document")
RESULTS: tuple[Result, ...] = ("complete", "off_brief", "declined", "unavailable", "error", "left")
RETENTION = timedelta(days=30)
WINDOW_DAYS = 30
# The latency and cost percentiles sample at most this many completed generations, newest
# first; the counts and the total cost always cover the whole window.
MAX_EVENTS = 20_000
# The longest the end of a stream waits for its metrics insert. Past it the stream stops
# waiting, so a slow database never holds the visitor's final frame (the insert may still land).
RECORD_TIMEOUT_S = 2.0
_INDEX_OPTIONS_CONFLICT = 85


class _Line(Protocol):
    actual_micros: int | None


class _Action(Protocol):
    @property
    def lines(self) -> Sequence[_Line]: ...

    async def finalize(self) -> None: ...


async def ensure_metrics_indexes(database: AsyncIOMotorDatabase) -> None:
    """A TTL index expires events after `RETENTION`, and the summary reads by time. When
    `RETENTION` changes, the existing index is updated in place (`create_index` would refuse
    the new option and stop the app at startup)."""
    seconds = int(RETENTION.total_seconds())
    try:
        await database.generation_metrics.create_index("at", expireAfterSeconds=seconds)
    except OperationFailure as exc:
        if exc.code != _INDEX_OPTIONS_CONFLICT:
            raise
        await database.command(
            "collMod",
            "generation_metrics",
            index={"keyPattern": {"at": 1}, "expireAfterSeconds": seconds},
        )


def _ms(start: float, end: float | None) -> int | None:
    return None if end is None else max(0, round((end - start) * 1000))


async def _insert(db: AsyncIOMotorDatabase, doc: dict[str, Any]) -> None:
    await db.generation_metrics.insert_one(doc)


class GenerationTracker:
    """Records one event for a streamed generation. `track` wraps the route's SSE events;
    `on_close` is the response's close hook (it replaces the route's `action.finalize`).

    The route's own generator is closed before the event is written, so its ledger lines
    have settled and the cost is final. A visitor who leaves before the body is first read
    never starts `track`; `on_close` records that generation as `left`."""

    def __init__(self, *, db: AsyncIOMotorDatabase, kind: Kind, action: _Action, started: float):
        self.db = db
        self.kind: Kind = kind
        self.action = action
        self.started = started
        self._recorded = False
        self._began = False

    async def track(self, events: AsyncGenerator[dict, None]) -> AsyncGenerator[dict, None]:
        self._began = True
        first_text: float | None = None
        result: Result = "error"
        try:
            async with aclosing(events):
                async for event in events:
                    if first_text is None and "text" in event:
                        first_text = time.monotonic()
                    if "meta" in event:
                        result = "complete"
                    yield event
        except OffBrief:
            result = "off_brief"
            raise
        except ModelDeclined:
            result = "declined"
            raise
        except LiveAIUnavailable:
            result = "unavailable"
            raise
        except (GeneratorExit, asyncio.CancelledError):
            # A close right after the final frame went out is still a saved generation.
            if result != "complete":
                result = "left"
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await self._record(result, first_text)

    async def on_close(self) -> None:
        with anyio.CancelScope(shield=True):
            await self.action.finalize()
            if not self._began:
                await self._record("left", None)

    async def _record(self, result: Result, first_text: float | None) -> None:
        if self._recorded:
            return
        self._recorded = True
        doc = {
            "at": utcnow(),
            "kind": self.kind,
            "result": result,
            "ttft_ms": _ms(self.started, first_text),
            "total_ms": _ms(self.started, time.monotonic()),
            "cost_micros": sum(line.actual_micros or 0 for line in self.action.lines),
        }
        try:
            with anyio.move_on_after(RECORD_TIMEOUT_S, shield=True) as scope:
                await _insert(self.db, doc)
            if scope.cancelled_caught:
                # Motor runs the insert on an executor thread, so it may still land later; this
                # only stops waiting. (A native async driver would abort it instead.)
                logger.warning("Gave up waiting for a generation metric insert after %s s", RECORD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 (metrics must never break a generation)
            logger.warning("Could not record a generation metric", exc_info=True)


def percentile(values: Sequence[int], pct: int) -> int | None:
    """Nearest-rank percentile (an actual observed value), or None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def _latency(values: Sequence[int]) -> dict[str, int | None]:
    return {"p50_ms": percentile(values, 50), "p90_ms": percentile(values, 90)}


def _usd(micros: int | None) -> float | None:
    return None if micros is None else round(micros / 1_000_000, 4)


async def summarize(db: AsyncIOMotorDatabase, *, now: datetime | None = None) -> dict[str, Any]:
    """Aggregates over the last `WINDOW_DAYS`. Counts and the total cost come from a MongoDB
    `$group` over the whole window; the latency and cost percentiles use completed generations
    only (at most `MAX_EVENTS`, newest first). The refusal rate counts every generation that
    finished (a visitor who left is neither a refusal nor a success)."""
    since = (now or utcnow()) - timedelta(days=WINDOW_DAYS)
    window = {"at": {"$gte": since}}
    groups = await db.generation_metrics.aggregate(
        [
            {"$match": window},
            {
                "$group": {
                    "_id": {"kind": "$kind", "result": "$result"},
                    "count": {"$sum": 1},
                    "cost": {"$sum": "$cost_micros"},
                }
            },
        ]
    ).to_list(None)
    sample = (
        await db.generation_metrics.find(
            {**window, "result": "complete"},
            {"_id": 0, "kind": 1, "ttft_ms": 1, "total_ms": 1, "cost_micros": 1},
        )
        .sort("at", -1)
        .limit(MAX_EVENTS)
        .to_list(None)
    )

    outcomes = {r: 0 for r in RESULTS}
    per_kind = {k: 0 for k in KINDS}
    total = 0
    total_cost = 0
    for g in groups:
        kind, result, count = g["_id"].get("kind"), g["_id"].get("result"), int(g["count"])
        total += count
        total_cost += int(g.get("cost") or 0)
        if result in outcomes:
            outcomes[result] += count
        if kind in per_kind:
            per_kind[kind] += count
    finished = total - outcomes["left"]
    refused = outcomes["off_brief"] + outcomes["declined"]

    def ints(rows: list[dict], field: str) -> list[int]:
        return [d[field] for d in rows if isinstance(d.get(field), int)]

    by_type: dict[str, dict[str, Any]] = {}
    for kind in KINDS:
        done = [d for d in sample if d.get("kind") == kind]
        completed = sum(
            int(g["count"]) for g in groups if g["_id"] == {"kind": kind, "result": "complete"}
        )
        by_type[kind] = {
            "generations": per_kind[kind],
            "completed": completed,
            "time_to_first_text": _latency(ints(done, "ttft_ms")),
            "median_cost_usd": _usd(percentile(ints(done, "cost_micros"), 50)),
        }
    return {
        "window_days": WINDOW_DAYS,
        "since": since,
        "generations": total,
        "outcomes": outcomes,
        "refusal_rate": refused / finished if finished else None,
        "time_to_first_text": _latency(ints(sample, "ttft_ms")),
        "total_time": _latency(ints(sample, "total_ms")),
        "median_cost_usd": _usd(percentile(ints(sample, "cost_micros"), 50)),
        "total_cost_usd": _usd(total_cost) or 0.0,
        "by_type": by_type,
    }
