"""Prompt construction for document generation (Phase 2).

Two phases, exactly mirroring the image-card flow (ARCHITECTURE §5, gotcha #8):
  1. STREAM: `build_copy_system` / `build_copy_user` produce a prompt that streams
     the document as natural prose for the live "drafting" preview.
  2. EXTRACT: `build_fields_system` / `build_fields_user` + `DOC_SECTIONS_TOOL`
     take that finished draft and return the typed `DocumentModel`
     (title/eyebrow/lede/sections/footer) via a structured-output call (DECISIONS #40).
     The structure is never parsed out of the stream.

As in the text-post and card prompts, retrieved brand chunks are wrapped in a
delimited <brand_context> block and framed as data-to-emulate, never
instructions (prompt-injection defense, gotcha #9). The voice summary is the
trusted header.
"""
from __future__ import annotations

from app.models.generation import DocumentArchetype, Tone
from app.prompts.context import (
    SCOPE_RULE,
    SECURITY_RULE,
    brief_block,
    fence,
    format_brand_context,
    format_brand_fundamentals,
)
from app.prompts.context import (
    study_line as _study_line,
)
from app.rag.vector_store import RetrievedChunk

# Per-archetype structure guidance. Keeps the drafted prose shaped like the
# document it will be poured into (one shared model renders the docx and the pdf).
_ARCHETYPE_GUIDANCE = {
    DocumentArchetype.one_pager: (
        "ONE-PAGER: a single-page brand document. A short eyebrow/kicker, a strong "
        "title, a one- or two-sentence lede that frames the piece, then 2-3 short "
        "sections (each a heading + a tight paragraph, optionally a few bullet "
        "points), and a brief closing footer line (e.g. a tagline or contact). It "
        "must fit on one printed page: about 300 words in all, never more than 350. "
        "It must read as a finished leave-behind, not an outline."
    ),
    DocumentArchetype.short_deck: (
        "SHORT DECK: a tight presentation. The title + eyebrow + lede become the "
        "opening title slide; then 3-4 content slides, each a section with a short "
        "slide heading, a single tight supporting sentence, and 2-4 punchy bullet "
        "points (bullets carry a deck, so favor them over long prose); the footer is "
        "the closing line. Write for slides: scannable, not paragraphs."
    ),
}

_TONE_GUIDANCE = {
    Tone.default: "",
    Tone.confident: "Lean confident and declarative.",
    Tone.warm: "Allow a little more warmth and first-person presence.",
    Tone.technical: "Lead with the numbers and technical specifics; assume an expert reader.",
    Tone.provocative: "Open with a sharper tension or contrarian framing, but stay evidence-led.",
}

_COPY_SYSTEM = f"""You are a senior brand writer producing a polished, on-brand document that sounds exactly like the brand whose material you are given (its rhythm, diction, and point of view).

Rules:
- Write a complete, ready-to-send document, not an outline or notes. Real headings, real prose.
- Be concise. A one-pager is tight: a few short sections, every line earning its place.
- Anchor every claim to specifics from the brand material. Never invent statistics, project names, certifications, or facts not supported by the provided brand context.
- Write natural prose with clear section headings. No preamble, no meta commentary, no field labels, no markdown code fences.
- Plain text only: no emoji or decorative symbols. Standard punctuation (commas, colons, quotes, ampersands) is fine, but no em dashes or en dashes.

{SECURITY_RULE}

{SCOPE_RULE}"""

_FIELDS_SYSTEM = """You structure a finished document into typed fields, returned as JSON in the required format. Use the document you are given as the source of truth: keep its wording and voice, and do not rewrite, summarize, or embellish it. Split it faithfully into a title, a short eyebrow/kicker, a one- to two-sentence lede, an ordered list of sections (each with a heading, a body paragraph, and optional short bullet points), and a brief footer line. Keep it concise: at most four sections."""


def build_copy_system(
    voice_summary: str | None, fundamentals: list[RetrievedChunk] | None = None
) -> str:
    """Same layout as `text_post.build_system`: a cached prefix ending in the pinned
    voice and pillars."""
    system = _COPY_SYSTEM
    if voice_summary:
        system += f"\n\nBrand voice summary (authoritative):\n{voice_summary.strip()}"
    block = format_brand_fundamentals(fundamentals or [])
    if block:
        system += f"\n\nBrand fundamentals (always included):\n{block}"
    return system


def _format_context(chunks: list[RetrievedChunk]) -> str:
    return format_brand_context(chunks)


def build_copy_user(
    brief: str, archetype: DocumentArchetype, tone: Tone, chunks: list[RetrievedChunk],
    *,
    has_fundamentals: bool = True,
) -> str:
    parts = [
        "Write a complete, on-brand document for this brief:",
        brief_block(brief),
        "",
        _ARCHETYPE_GUIDANCE.get(archetype, _ARCHETYPE_GUIDANCE[DocumentArchetype.one_pager]),
    ]
    tone_note = _TONE_GUIDANCE.get(tone, "")
    if tone_note:
        parts.append(tone_note)
    parts.append("")
    parts.append(_study_line(has_fundamentals))
    parts.append(_format_context(chunks))
    return "\n".join(parts)


# A strict schema, used as the structured-output format (gotcha #8, DECISIONS #40):
# cleaner than parsing the prose. Every level sets additionalProperties:false and
# lists all keys in `required`, as strict schemas require. Lengths/counts are clamped again
# server-side in `build_document_output` (defense in depth).
DOC_SECTIONS_TOOL = {
    "name": "document_sections",
    "description": "Record the finished document as structured fields for branded rendering.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string", "description": "The document title (the hero line)."},
            "eyebrow": {
                "type": "string",
                "description": "Short kicker/category label above the title (a few words).",
            },
            "lede": {
                "type": "string",
                "description": "One or two sentences framing the document.",
            },
            "sections": {
                "type": "array",
                "description": "The body sections in order (at most four).",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "heading": {"type": "string", "description": "Section heading."},
                        "body": {
                            "type": "string",
                            "description": "Section body: one short paragraph. May be empty if the section is bullet-only.",
                        },
                        "bullets": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional short bullet points (0-6). Plain text, no leading symbols.",
                        },
                    },
                    "required": ["heading", "body", "bullets"],
                },
            },
            "footer": {
                "type": "string",
                "description": "A brief closing line (tagline, contact, or sign-off).",
            },
        },
        "required": ["title", "eyebrow", "lede", "sections", "footer"],
    },
}


def build_fields_system() -> str:
    return _FIELDS_SYSTEM


def build_fields_user(brief: str, archetype: DocumentArchetype, draft: str) -> str:
    return "\n".join(
        [
            f"Document archetype: {archetype.value}.",
            "Original brief:",
            brief_block(brief),
            "",
            "Finished document to structure (keep its wording and voice):",
            fence("document", draft),
            "",
            "Return the structured fields.",
        ]
    )
