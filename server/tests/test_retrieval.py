"""Retrieval: workspace-scoped, top-k with scores, pinned voice and pillars always included."""
import pytest

from app.services import retrieval_service
from tests.conftest import NS_A, NS_B, build_corpus_chunks
from tests.fakes import NullLine


@pytest.mark.asyncio
async def test_query_is_workspace_scoped(fake_store):
    # Ingest distinct corpora into two workspaces; query one, assert no cross-leak.
    await fake_store.upsert_chunks(NS_A, build_corpus_chunks(NS_A))
    await fake_store.upsert_chunks(NS_B, build_corpus_chunks(NS_B))

    result = await retrieval_service.retrieve(fake_store, NS_A, "hempcrete embodied carbon", k=6, line=NullLine())

    assert result.chunks, "expected hits in workspace A"
    for chunk in result.chunks:
        assert chunk["metadata"]["workspace_id"] == NS_A
        assert not chunk["id"].startswith(NS_B)


@pytest.mark.asyncio
async def test_retrieval_returns_topk_with_scores(ingested_store):
    result = await retrieval_service.retrieve(
        ingested_store, NS_A, "mycelium acoustic panels", k=4, line=NullLine()
    )
    semantic = [c for c in result.chunks if c["id"] not in {m["chunk_id"] for m in result.meta if m["pinned"]}]
    assert len(semantic) <= 4
    assert all(isinstance(c["score"], float) for c in result.chunks)
    # Every chunk has a debug-panel meta item with a preview.
    assert len(result.meta) == len(result.chunks)
    assert all(m["preview"] for m in result.meta)
    assert result.envelope()["embedding_model"]


@pytest.mark.asyncio
async def test_retrieval_always_pins_voice_and_pillars(ingested_store):
    # A brief with no lexical overlap must still pull BOTH voice and pillars,
    # neither pinned kind may crowd the other out (DECISIONS #16).
    result = await retrieval_service.retrieve(
        ingested_store, NS_A, "zzz unrelated gibberish qqq", k=6, line=NullLine()
    )
    kinds = {c["metadata"]["asset_kind"] for c in result.chunks}
    assert "voice" in kinds, "voice fundamentals must always be injected"
    assert "pillars" in kinds, "pillar fundamentals must always be injected"
    assert any(m["pinned"] for m in result.meta)


@pytest.mark.asyncio
async def test_different_briefs_retrieve_different_chunks(ingested_store):
    a = await retrieval_service.retrieve(ingested_store, NS_A, "hempcrete carbon sequestration", k=6, line=NullLine())
    b = await retrieval_service.retrieve(ingested_store, NS_A, "reclaimed timber cladding supply", k=6, line=NullLine())
    # Pinned fundamentals overlap, but the semantic hits should differ.
    a_semantic = {m["chunk_id"] for m in a.meta if not m["pinned"]}
    b_semantic = {m["chunk_id"] for m in b.meta if not m["pinned"]}
    assert a_semantic != b_semantic, "distinct briefs should retrieve distinct exemplars"


@pytest.mark.asyncio
async def test_result_splits_pinned_from_semantic_chunks(ingested_store):
    result = await retrieval_service.retrieve(
        ingested_store, NS_A, "hempcrete carbon", k=6, line=NullLine()
    )
    kinds = {c["metadata"]["asset_kind"] for c in result.pinned_chunks}
    assert kinds <= {"voice", "pillars"} and result.pinned_chunks
    assert result.pinned_chunks + result.semantic_chunks == result.chunks
    assert not {c["id"] for c in result.pinned_chunks} & {c["id"] for c in result.semantic_chunks}


@pytest.mark.asyncio
async def test_pinned_chunks_are_the_same_set_whatever_order_the_store_returns(monkeypatch):
    # More pinned chunks than PINNED_LIMIT, returned in a different order each time: the
    # same sorted subset must come back, or the cached system prompt would change.
    from app.services.retrieval_service import PINNED_LIMIT
    from tests.fakes import FakeVectorStore

    store = FakeVectorStore()
    chunks = [
        {"id": f"v:{i}", "text": f"voice {i}", "metadata": {"asset_kind": "voice", "filename": "v.md", "chunk_index": i}}
        for i in range(PINNED_LIMIT + 6)
    ]
    calls = {"n": 0}

    async def shuffled(namespace, kinds, limit=8, with_text=True):
        calls["n"] += 1
        ordered = chunks if calls["n"] % 2 else list(reversed(chunks))
        return [dict(c, score=1.0, text="" if not with_text else c["text"]) for c in ordered][:limit]

    async def by_ids(namespace, ids):
        by = {c["id"]: c for c in chunks}
        return [dict(by[i], score=1.0) for i in ids if i in by]

    monkeypatch.setattr(store, "get_by_kinds", shuffled)
    monkeypatch.setattr(store, "get_by_ids", by_ids)
    a = await retrieval_service.retrieve(store, NS_A, "brief", k=3, line=NullLine())
    b = await retrieval_service.retrieve(store, NS_A, "brief", k=3, line=NullLine())
    assert [c["id"] for c in a.pinned_chunks] == [c["id"] for c in b.pinned_chunks]
    assert len(a.pinned_chunks) == PINNED_LIMIT
    assert a.pinned_chunks[0]["id"] == "v:0"


@pytest.mark.asyncio
async def test_a_long_pillars_doc_never_crowds_out_the_voice_guide(monkeypatch):
    from app.services.retrieval_service import PINNED_LIMIT
    from tests.fakes import FakeVectorStore

    store = FakeVectorStore()
    pillars = [{"id": f"p:{i}", "text": f"pillar {i}", "metadata": {"asset_kind": "pillars", "filename": "p.md", "chunk_index": i}} for i in range(20)]
    voice = [{"id": f"v:{i}", "text": f"voice {i}", "metadata": {"asset_kind": "voice", "filename": "v.md", "chunk_index": i}} for i in range(3)]

    fetched_text_for: list[str] = []

    async def get_by_kinds(namespace, kinds, limit=8, with_text=True):
        # Every pinned chunk's metadata, no text, up to the safety cap.
        from app.services.retrieval_service import PINNED_META_CAP

        assert with_text is False and limit == PINNED_META_CAP
        return [dict(c, score=1.0, text="") for c in pillars + voice]

    async def by_ids(namespace, ids):
        fetched_text_for.extend(ids)
        by = {c["id"]: c for c in pillars + voice}
        return [dict(by[i], score=1.0) for i in ids if i in by]

    monkeypatch.setattr(store, "get_by_kinds", get_by_kinds)
    monkeypatch.setattr(store, "get_by_ids", by_ids)
    result = await retrieval_service.retrieve(store, NS_A, "brief", k=3, line=NullLine())
    kinds = [c["metadata"]["asset_kind"] for c in result.pinned_chunks]
    assert len(kinds) == PINNED_LIMIT
    assert kinds.count("voice") == 3  # all of the short voice guide
    assert kinds.count("pillars") == PINNED_LIMIT - 3
    assert len(fetched_text_for) == PINNED_LIMIT  # text only for the chunks kept
    assert all(c["text"] for c in result.pinned_chunks)


def test_each_pinned_document_gets_its_turn():
    from app.services.retrieval_service import pick_pinned

    def doc(kind, filename, n):
        return [{"id": f"{filename}:{i}", "text": "t", "metadata": {"asset_kind": kind, "filename": filename, "chunk_index": i}} for i in range(n)]

    chunks = doc("voice", "a-voice.md", 20) + doc("voice", "b-voice.md", 2) + doc("pillars", "p.md", 20)
    picked = pick_pinned(chunks, limit=8)
    files = [c["metadata"]["filename"] for c in picked]
    assert files.count("b-voice.md") == 2  # the short voice doc isn't crowded out by the long one
    assert files.count("p.md") == 4 and files.count("a-voice.md") == 2
    assert pick_pinned(list(reversed(chunks)), limit=8) == picked  # input order never matters


def test_two_documents_with_the_same_filename_each_get_their_turn():
    from app.services.retrieval_service import pick_pinned

    def doc(asset, n):
        return [{"id": f"{asset}:{i}", "text": "t", "metadata": {"asset_kind": "voice", "asset_id": asset, "filename": "brand-voice.md", "chunk_index": i}} for i in range(n)]

    def other(n):
        return [{"id": f"tone:{i}", "text": "t", "metadata": {"asset_kind": "voice", "asset_id": "tone", "filename": "tone.md", "chunk_index": i}} for i in range(n)]

    picked = pick_pinned(doc("old", 10) + doc("new", 10) + other(10), limit=6)
    assets = [c["metadata"]["asset_id"] for c in picked]
    assert assets.count("old") == 2 and assets.count("new") == 2 and assets.count("tone") == 2
    # Rendered with each document's chunks together, not interleaved across documents.
    same_name = [c["id"] for c in picked if c["metadata"]["filename"] == "brand-voice.md"]
    assert same_name == ["new:0", "new:1", "old:0", "old:1"]


@pytest.mark.asyncio
async def test_a_chunk_deleted_between_the_two_reads_is_replaced(monkeypatch):
    from app.services.retrieval_service import PINNED_LIMIT
    from tests.fakes import FakeVectorStore

    store = FakeVectorStore()
    chunks = [{"id": f"v:{i}", "text": f"voice {i}", "metadata": {"asset_kind": "voice", "asset_id": "v", "filename": "v.md", "chunk_index": i}} for i in range(PINNED_LIMIT + 4)]
    gone = {"v:0", "v:1"}  # deleted right after the first metadata read
    reads = {"n": 0}

    async def get_by_kinds(namespace, kinds, limit=8, with_text=True):
        reads["n"] += 1
        live = chunks if reads["n"] == 1 else [c for c in chunks if c["id"] not in gone]
        return [dict(c, score=1.0, text="") for c in live][: limit or None]

    async def by_ids(namespace, ids):
        by = {c["id"]: c for c in chunks if c["id"] not in gone}
        return [dict(by[i], score=1.0) for i in ids if i in by]

    monkeypatch.setattr(store, "get_by_kinds", get_by_kinds)
    monkeypatch.setattr(store, "get_by_ids", by_ids)
    result = await retrieval_service.retrieve(store, NS_A, "brief", k=3, line=NullLine())
    ids = [c["id"] for c in result.pinned_chunks]
    assert len(ids) == PINNED_LIMIT and not gone & set(ids)


@pytest.mark.asyncio
async def test_a_whole_document_deleted_between_the_reads_is_replaced(monkeypatch):
    from app.services.retrieval_service import PINNED_LIMIT
    from tests.fakes import FakeVectorStore

    store = FakeVectorStore()

    def doc(kind, asset, n):
        return [{"id": f"{asset}:{i}", "text": f"{asset} {i}", "metadata": {"asset_kind": kind, "asset_id": asset, "filename": f"{asset}.md", "chunk_index": i}} for i in range(n)]

    chunks = doc("voice", "A", 20) + doc("pillars", "B", 20) + doc("voice", "C", 20)
    deleted_asset = "A"  # the owner deletes all of A right after the first metadata read
    reads = {"n": 0}

    async def get_by_kinds(namespace, kinds, limit=8, with_text=True):
        reads["n"] += 1
        live = chunks if reads["n"] == 1 else [c for c in chunks if c["metadata"]["asset_id"] != deleted_asset]
        return [dict(c, score=1.0, text="") for c in live]

    async def by_ids(namespace, ids):
        by = {c["id"]: c for c in chunks if c["metadata"]["asset_id"] != deleted_asset}
        return [dict(by[i], score=1.0) for i in ids if i in by]

    monkeypatch.setattr(store, "get_by_kinds", get_by_kinds)
    monkeypatch.setattr(store, "get_by_ids", by_ids)
    result = await retrieval_service.retrieve(store, NS_A, "brief", k=3, line=NullLine())
    assets = {c["metadata"]["asset_id"] for c in result.pinned_chunks}
    assert len(result.pinned_chunks) == PINNED_LIMIT and "A" not in assets
