"""Anonymous generation metrics: each streamed generation records one event (type, outcome,
time to first text, total time, model cost) and `/api/metrics` serves 30-day aggregates."""
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.database import get_database
from app.main import app
from app.models.common import utcnow
from app.routes import metrics as metrics_route
from app.services import generation_metrics as gm
from app.services.claude_calls import ModelDeclined
from app.services.scope_guard import OffBrief
from app.utils.errors import LiveAIUnavailable
from tests.conftest import TEST_DB_NAME


class _Line:
    def __init__(self, micros: int | None) -> None:
        self.actual_micros = micros


class _Action:
    def __init__(self, *micros: int | None) -> None:
        self.lines = [_Line(m) for m in micros]
        self.finalized = 0

    async def finalize(self) -> None:
        self.finalized += 1


def _events(*items: dict, raises: BaseException | None = None):
    async def gen() -> AsyncGenerator[dict, None]:
        for item in items:
            yield item
        if raises is not None:
            raise raises

    return gen()


def _tracker(db, *, kind="text", action=None) -> gm.GenerationTracker:
    return gm.GenerationTracker(db=db, kind=kind, action=action or _Action(1000, 2000), started=0.0)


async def _run(db, events, *, kind="text", action=None) -> list[dict]:
    seen: list[dict] = []
    tracker = _tracker(db, kind=kind, action=action)
    async for event in tracker.track(events):
        seen.append(event)
    await tracker.on_close()  # the response's close hook, after the body
    return seen


@pytest.mark.asyncio
async def test_a_complete_generation_records_one_anonymous_event(test_db):
    events = _events({"text": "Hemp"}, {"text": "crete"}, {"meta": {"generation_id": "g"}})
    seen = await _run(test_db, events, kind="card")
    assert [e for e in seen if "text" in e] == [{"text": "Hemp"}, {"text": "crete"}]  # passed through
    docs = await test_db.generation_metrics.find({}, {"_id": 0}).to_list(None)
    assert len(docs) == 1
    doc = docs[0]
    assert doc["kind"] == "card" and doc["result"] == "complete"
    assert doc["cost_micros"] == 3000
    assert doc["ttft_ms"] is not None and doc["total_ms"] >= doc["ttft_ms"]
    # Anonymous: nothing about who asked or what they asked for.
    assert set(doc) == {"at", "kind", "result", "ttft_ms", "total_ms", "cost_micros"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "result"),
    [
        (OffBrief(), "off_brief"),
        (ModelDeclined("cyber"), "declined"),
        (LiveAIUnavailable(log_detail="x"), "unavailable"),
        (RuntimeError("boom"), "error"),
    ],
)
async def test_a_failed_generation_records_its_outcome(test_db, exc, result):
    with pytest.raises(type(exc)):
        await _run(test_db, _events(raises=exc))
    doc = await test_db.generation_metrics.find_one({})
    assert doc["result"] == result
    assert doc["ttft_ms"] is None


@pytest.mark.asyncio
async def test_an_error_frame_is_an_error(test_db):
    await _run(test_db, _events({"error": "The model returned an empty response."}))
    assert (await test_db.generation_metrics.find_one({}))["result"] == "error"


@pytest.mark.asyncio
async def test_a_visitor_who_leaves_is_recorded_as_left(test_db):
    tracker = _tracker(test_db, action=_Action(500))
    tracked = tracker.track(_events({"text": "a"}, {"text": "b"}, {"meta": {}}))
    assert await tracked.__anext__() == {"text": "a"}
    await tracked.aclose()
    await tracker.on_close()
    docs = await test_db.generation_metrics.find({}).to_list(None)
    assert len(docs) == 1  # the close hook doesn't record a second event
    assert docs[0]["result"] == "left" and docs[0]["cost_micros"] == 500


@pytest.mark.asyncio
async def test_a_close_right_after_the_final_frame_is_still_complete(test_db):
    # The visitor's tab closes as the meta frame goes out: the generation was saved.
    tracker = _tracker(test_db)
    tracked = tracker.track(_events({"text": "a"}, {"meta": {"generation_id": "g"}}))
    assert await tracked.__anext__() == {"text": "a"}
    assert "meta" in await tracked.__anext__()
    await tracked.aclose()
    assert (await test_db.generation_metrics.find_one({}))["result"] == "complete"


@pytest.mark.asyncio
async def test_a_visitor_who_leaves_before_the_stream_starts_is_recorded(test_db):
    action = _Action(0)
    tracker = _tracker(test_db, action=action)
    tracker.track(_events({"text": "never read"}))  # the body is never read
    await tracker.on_close()
    assert action.finalized == 1  # the ledger is still settled
    doc = await test_db.generation_metrics.find_one({})
    assert doc["result"] == "left" and doc["ttft_ms"] is None


@pytest.mark.asyncio
async def test_a_recording_failure_never_breaks_the_stream(test_db, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(gm, "_insert", broken)
    # (the close hook's own record is best-effort too)
    seen = await _run(test_db, _events({"text": "ok"}, {"meta": {}}))
    assert seen[-1] == {"meta": {}}


def test_percentile_is_nearest_rank():
    assert gm.percentile([], 50) is None
    assert gm.percentile([7], 90) == 7
    assert gm.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 50) == 5
    assert gm.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9


async def _seed(db, rows: list[tuple[str, str, int | None, int, int, int]]) -> None:
    now = utcnow()
    await db.generation_metrics.insert_many(
        [
            {"at": now - timedelta(days=age), "kind": k, "result": r, "ttft_ms": t,
             "total_ms": total, "cost_micros": c}
            for (k, r, t, total, c, age) in rows
        ]
    )


@pytest.mark.asyncio
async def test_summary_aggregates_the_last_30_days(test_db):
    await _seed(
        test_db,
        [
            ("text", "complete", 800, 4000, 10_000, 1),
            ("text", "complete", 1200, 6000, 20_000, 2),
            ("card", "complete", 1000, 9000, 30_000, 3),
            ("text", "off_brief", None, 900, 1_000, 4),
            ("document", "declined", None, 1500, 2_000, 5),
            ("text", "left", 700, 1000, 5_000, 6),
            ("text", "complete", 99, 99, 99, 45),  # too old: outside the window
        ],
    )
    s = await gm.summarize(test_db)
    assert s["window_days"] == 30
    assert s["generations"] == 6
    assert s["outcomes"]["complete"] == 3 and s["outcomes"]["left"] == 1
    # Refusals over finished generations (a visitor who left isn't counted either way).
    assert s["refusal_rate"] == pytest.approx(2 / 5)
    assert s["time_to_first_text"] == {"p50_ms": 1000, "p90_ms": 1200}
    assert s["total_time"] == {"p50_ms": 6000, "p90_ms": 9000}
    assert s["median_cost_usd"] == pytest.approx(0.02)
    assert s["total_cost_usd"] == pytest.approx(0.068)
    assert s["by_type"]["text"]["generations"] == 4
    assert s["by_type"]["text"]["completed"] == 2
    assert s["by_type"]["card"]["median_cost_usd"] == pytest.approx(0.03)
    assert s["by_type"]["post_pack"]["generations"] == 0


@pytest.mark.asyncio
async def test_an_empty_window_has_no_rates(test_db):
    s = await gm.summarize(test_db)
    assert s["generations"] == 0
    assert s["refusal_rate"] is None
    assert s["time_to_first_text"] == {"p50_ms": None, "p90_ms": None}
    assert s["median_cost_usd"] is None


@pytest_asyncio.fixture
async def client(test_db, monkeypatch):
    monkeypatch.setattr(settings, "database_name", TEST_DB_NAME)
    metrics_route.clear_metrics_cache()
    app.dependency_overrides[get_database] = lambda: test_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    metrics_route.clear_metrics_cache()


@pytest.mark.asyncio
async def test_metrics_endpoint_is_public_cached_and_aggregate_only(client, test_db):
    await _seed(test_db, [("text", "complete", 800, 4000, 10_000, 1)])
    r = await client.get("/api/metrics")  # no sign-in
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=60"
    body = r.json()
    assert body["generations"] == 1
    assert "kind" not in body and "at" not in body  # no raw events
    # Cached: a new event doesn't show until the cache expires.
    await _seed(test_db, [("text", "complete", 800, 4000, 10_000, 1)])
    assert (await client.get("/api/metrics")).json()["generations"] == 1


@pytest.mark.asyncio
async def test_counts_and_total_cover_the_whole_window_past_the_sample_cap(test_db, monkeypatch):
    monkeypatch.setattr(gm, "MAX_EVENTS", 2)
    await _seed(test_db, [("text", "complete", 1000, 5000, 10_000, d) for d in (1, 2, 3, 4)])
    s = await gm.summarize(test_db)
    assert s["generations"] == 4
    assert s["outcomes"]["complete"] == 4
    assert s["total_cost_usd"] == pytest.approx(0.04)
    assert s["by_type"]["text"]["generations"] == 4


@pytest.mark.asyncio
async def test_the_ttl_index_follows_a_changed_retention(test_db, monkeypatch):
    await gm.ensure_metrics_indexes(test_db)
    monkeypatch.setattr(gm, "RETENTION", timedelta(days=14))
    await gm.ensure_metrics_indexes(test_db)  # would raise IndexOptionsConflict
    info = await test_db.generation_metrics.index_information()
    assert info["at_1"]["expireAfterSeconds"] == 14 * 86400
    await test_db.generation_metrics.drop_index("at_1")


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_refresh(client, test_db, monkeypatch):
    import asyncio

    calls = 0
    real = metrics_route.summarize

    async def counting(db):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await real(db)

    monkeypatch.setattr(metrics_route, "summarize", counting)
    await asyncio.gather(*(client.get("/api/metrics") for _ in range(5)))
    assert calls == 1


@pytest.mark.asyncio
async def test_a_slow_insert_never_holds_the_stream_open(test_db, monkeypatch):
    import anyio

    async def slow(*args, **kwargs):
        await anyio.sleep(30)

    monkeypatch.setattr(gm, "_insert", slow)
    monkeypatch.setattr(gm, "RECORD_TIMEOUT_S", 0.05)
    with anyio.fail_after(2):  # without the bound this would wait 30 s before [DONE]
        seen = await _run(test_db, _events({"text": "ok"}, {"meta": {}}))
    assert seen[-1] == {"meta": {}}
