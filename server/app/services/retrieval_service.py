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
# A safety cap on how many pinned chunks are fetched to choose from (only a workspace's owner
# can upload). Below it the pick is the same on every request whatever the store's order;
# above it, Chroma's unpromised order decides which ones are considered.
PINNED_FETCH_CAP = 1000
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
        kind, filename = str(meta.get("asset_kind", "")), str(meta.get("filename", ""))
        by_kind.setdefault(kind, {}).setdefault(filename, []).append(chunk)
    queues = [_interleave(list(by_kind[k].values())) for k in sorted(by_kind, key=_kind_rank)]
    picked: list[RetrievedChunk] = []
    while len(picked) < limit and any(queues):
        for queue in queues:
            if queue and len(picked) < limit:
                picked.append(queue.pop(0))
    return sorted(picked, key=pinned_sort_key)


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
        # Every pinned chunk, so the store's own order (which Chroma doesn't promise) can't
        # change which ones are kept, and so the cached prompt.
        store.get_by_kinds(namespace, PINNED_KINDS, limit=PINNED_FETCH_CAP),
        _semantic(),
    )

    # Pinned fundamentals first (a fair, fixed pick of PINNED_LIMIT), then semantic hits by
    # descending score, deduped.
    fundamentals = pick_pinned(fundamentals)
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
