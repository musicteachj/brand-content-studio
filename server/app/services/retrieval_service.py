"""Pinned + semantic, workspace-scoped retrieval.

The brand fundamentals (voice + pillars) are *always* injected so they don't
depend on a similarity hit (DECISIONS #16); semantic top-k then adds the most
relevant exemplar posts/sections, by dense vector search (no keyword leg). Every
call is scoped to one workspace's namespace: the only tenant boundary
(ARCHITECTURE gotcha #7)."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from app.config import settings
from app.prompts.context import pinned_sort_key
from app.rag.embeddings import embed_metered
from app.rag.vector_store import RetrievedChunk, VectorStore
from app.services.ai_meter import MeteredLine

PINNED_KINDS = ["voice", "pillars"]
# How many pinned chunks go into the prompt. `pick_pinned` chooses them fairly (taking turns
# across the kinds and, within a kind, across documents), so a long pillars or voice document
# can't crowd out the others; this is only the cap on that pick.
PINNED_LIMIT = 16
# A safety cap on the pinned metadata read (ids and metadata only, no text, so it stays
# cheap). Only a workspace's owner can upload; this keeps a pathological corpus bounded.
PINNED_META_CAP = 10_000
PREVIEW_CHARS = 240


@dataclass
class RetrievalResult:
    chunks: list[RetrievedChunk]  # merged, ordered (pinned first), deduped
    meta: list[dict] = field(default_factory=list)  # debug-panel snapshot per chunk
    latency_ms: int = 0
    embedding_model: str = settings.embedding_model
    k: int = 6

    def envelope(self) -> dict:
        """Terminal SSE `meta` payload (ARCHITECTURE §5 debug-panel contract)."""
        return {
            "k": self.k,
            "retrieved": self.meta,
            "embedding_model": self.embedding_model,
            "latency_ms": self.latency_ms,
        }

    @property
    def chunk_ids(self) -> list[str]:
        return [c["id"] for c in self.chunks]

    @property
    def pinned_chunks(self) -> list[RetrievedChunk]:
        """The always-included voice and pillars: they go in the cached system prompt."""
        return [c for c, m in zip(self.chunks, self.meta, strict=True) if m.get("pinned")]

    @property
    def semantic_chunks(self) -> list[RetrievedChunk]:
        """The brief's closest matches: they go in the user turn, after the brief."""
        return [c for c, m in zip(self.chunks, self.meta, strict=True) if not m.get("pinned")]


def _meta_item(chunk: RetrievedChunk, pinned: bool) -> dict:
    meta = chunk.get("metadata") or {}
    text = chunk.get("text") or ""
    return {
        "chunk_id": chunk["id"],
        "asset_id": meta.get("asset_id", ""),
        "filename": meta.get("filename", "unknown"),
        "asset_kind": meta.get("asset_kind", "other"),
        "score": round(float(chunk.get("score", 0.0)), 4),
        "preview": text[:PREVIEW_CHARS],
        "chunk_index": int(meta.get("chunk_index", 0)),
        "page": meta.get("page"),
        "pinned": pinned,
    }


def pick_pinned(chunks: list[RetrievedChunk], limit: int = PINNED_LIMIT) -> list[RetrievedChunk]:
    """Choose which pinned chunks to keep: the same ones every time, whatever order they
    arrive in. The kinds take turns (voice first), and within a kind its documents take
    turns, so neither a long pillars document nor one long voice document can crowd out the
    rest. The pick is then sorted for rendering."""
    by_kind: dict[str, dict[str, list[RetrievedChunk]]] = {}
    for chunk in sorted(chunks, key=pinned_sort_key):
        meta = chunk.get("metadata") or {}
        kind = str(meta.get("asset_kind", ""))
        # A document is its asset; two uploads with the same filename are still two.
        by_kind.setdefault(kind, {}).setdefault(_document(chunk), []).append(chunk)
    queues = [_interleave(list(by_kind[k].values())) for k in sorted(by_kind, key=_kind_rank)]
    picked: list[RetrievedChunk] = []
    while len(picked) < limit and any(queues):
        for queue in queues:
            if queue and len(picked) < limit:
                picked.append(queue.pop(0))
    return sorted(picked, key=pinned_sort_key)


async def _pinned(store: VectorStore, namespace: str) -> list[RetrievedChunk]:
    """The pinned voice and pillars for the prompt: their metadata is read (no text, up to
    `PINNED_META_CAP`), the fixed fair pick is made, and only the chosen chunks' text is
    fetched. Below the cap the pick is the same on every request whatever the store's order;
    above it, the store's (unpromised) order decides which chunks are considered. If a chosen
    chunk vanished between the two reads (an asset deleted or re-ingested meanwhile), the
    metadata is read again and the pick made once more, so a deleted document is left out
    and a re-ingested one's new chunks are used."""
    picked: list[RetrievedChunk] = []
    found: dict[str, RetrievedChunk] = {}
    for _ in range(2):  # a second pass, on a fresh read, if chunks vanished in between
        candidates = await store.get_by_kinds(
            namespace, PINNED_KINDS, limit=PINNED_META_CAP, with_text=False
        )
        picked = pick_pinned(candidates)
        found = {c["id"]: c for c in await store.get_by_ids(namespace, [c["id"] for c in picked])}
        if len(found) == len(picked):
            break
    return [found[c["id"]] for c in picked if c["id"] in found]


def _document(chunk: RetrievedChunk) -> str:
    """Which document a chunk belongs to: its asset, or its filename when it has no asset id."""
    meta = chunk.get("metadata") or {}
    return str(meta.get("asset_id") or meta.get("filename", ""))


def _interleave(groups: list[list[RetrievedChunk]]) -> list[RetrievedChunk]:
    """One chunk from each group in turn: a0, b0, a1, b1, a2, ..."""
    out: list[RetrievedChunk] = []
    for i in range(max((len(g) for g in groups), default=0)):
        out += [g[i] for g in groups if i < len(g)]
    return out


def _kind_rank(kind: str) -> tuple[int, str]:
    # PINNED_KINDS order first (voice, then pillars), then any other kind alphabetically.
    return (PINNED_KINDS.index(kind), kind) if kind in PINNED_KINDS else (len(PINNED_KINDS), kind)


async def retrieve(
    store: VectorStore, namespace: str, query: str, k: int = 6, *, line: MeteredLine
) -> RetrievalResult:
    start = time.perf_counter()

    # The pinned fetch and the semantic query are independent; overlap them so
    # the embedding round-trip doesn't add to time-to-first-token.
    async def _semantic() -> list[RetrievedChunk]:
        (vector,) = await embed_metered([query], line=line)
        return await store.query(namespace, query, vector, k=k)

    fundamentals, semantic = await asyncio.gather(
        _pinned(store, namespace),
        _semantic(),
    )

    # Pinned fundamentals first (a fair, fixed pick of PINNED_LIMIT), then semantic hits by
    # descending score, deduped.
    pinned_ids = {c["id"] for c in fundamentals}
    ordered: list[RetrievedChunk] = list(fundamentals)
    seen = set(pinned_ids)
    for chunk in sorted(semantic, key=lambda c: c.get("score", 0.0), reverse=True):
        if chunk["id"] not in seen:
            seen.add(chunk["id"])
            ordered.append(chunk)

    latency_ms = int((time.perf_counter() - start) * 1000)
    meta = [_meta_item(c, pinned=c["id"] in pinned_ids) for c in ordered]
    return RetrievalResult(
        chunks=ordered,
        meta=meta,
        latency_ms=latency_ms,
        embedding_model=settings.embedding_model,
        k=k,
    )
