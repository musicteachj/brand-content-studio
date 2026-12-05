"""Prompt construction for image-card generation.

Two phases (ARCHITECTURE §5, gotcha #8):
  1. STREAM: `build_copy_system` / `build_copy_user` produce a prompt that streams
     short, natural card copy as plain prose for the live "typing" effect.
  2. EXTRACT: `build_fields_system` / `build_fields_user` + `CARD_FIELDS_TOOL`
     take that finished copy and return the structured card fields
     (eyebrow/headline/body/cta/hashtag) + suggested image keywords via a
     structured-output call (DECISIONS #40). Fields are never parsed out of the stream.

As in the text-post prompt, retrieved brand chunks are wrapped in a delimited
<brand_context> block and framed as data-to-emulate, never instructions
(prompt-injection defense, gotcha #9). The voice summary is the trusted header.
"""
from __future__ import annotations

from app.models.generation import CardTemplate, Tone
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

# Per-archetype copy guidance. These mirror the three Satori card layouts
# (features/generate/cards/*) so the copy fits the design it will be poured into.
_TEMPLATE_GUIDANCE = {
    CardTemplate.photo_led: (
        "PHOTO-LED layout: a full-bleed photo with a short overlaid eyebrow, a punchy "
        "headline (≤8 words), one tight supporting line, and a short CTA. The body is "
        "brief; the image carries the mood."
    ),
    CardTemplate.statement: (
        "STATEMENT layout: no photo focus, a bold typographic statement. A short "
        "eyebrow, a strong multi-line headline (the hero, ≤14 words), a compact body "
        "of one or two sentences, and a CTA."
    ),
    CardTemplate.quote: (
        "QUOTE layout: a single memorable, quotable line as the headline (it reads like "
        "a pull-quote, ≤18 words), a short eyebrow label, an optional one-line body for "
        "attribution or context, and a soft CTA."
    ),
}

_TONE_GUIDANCE = {
    Tone.default: "",
    Tone.confident: "Lean confident and declarative.",
    Tone.warm: "Allow a little more warmth and first-person presence.",
    Tone.technical: "Lead with the numbers and technical specifics; assume an expert reader.",
    Tone.provocative: "Open with a sharper tension or contrarian framing, but stay evidence-led.",
}

_COPY_SYSTEM = f"""You are a senior brand designer-copywriter. You write the copy for a single LinkedIn image card that sounds exactly like the brand whose material you are given (its rhythm, diction, and point of view).

Rules:
- Write SHORT. A card is not a post: a few lines total. Every word earns its place.
- Anchor claims to specifics from the brand material. Never invent statistics, project names, or facts not supported by the provided brand context.
- Write only the card copy as natural prose (an eyebrow line, a headline, a short body, a call to action). No preamble, no markdown, no field labels, no surrounding quotes.
- Plain text only: no arrows (→), emoji, or other symbol characters, because the card renders in a serif display font that has no glyphs for them. Standard punctuation (commas, colons, quotes, ampersands) is fine, but no em dashes or en dashes.

{SECURITY_RULE}

{SCOPE_RULE}"""

_FIELDS_SYSTEM = """You structure finished card copy into typed fields, returned as JSON in the required format. Use the copy you are given as the source of truth: keep its wording and voice, and do not rewrite or embellish it. Then suggest concrete, literal image search keywords that match the card's subject (nouns and scenes a stock-photo search would understand), not abstract concepts."""


def build_copy_system(
    voice_summary: str | None,
    exemplar_guidance: str | None = None,
    fundamentals: list[RetrievedChunk] | None = None,
) -> str:
    """Same layout as `text_post.build_system`: a cached prefix ending in the pinned
    voice and pillars."""
    system = _COPY_SYSTEM
    if voice_summary:
        system += f"\n\nBrand voice summary (authoritative):\n{voice_summary.strip()}"
    if exemplar_guidance:
        system += f"\n\n{exemplar_guidance}"
    block = format_brand_fundamentals(fundamentals or [])
    if block:
        system += f"\n\nBrand fundamentals (always included):\n{block}"
    return system


def _format_context(chunks: list[RetrievedChunk]) -> str:
    return format_brand_context(chunks)


def build_copy_user(
    brief: str, template: CardTemplate, tone: Tone, chunks: list[RetrievedChunk],
    *,
    has_fundamentals: bool = True,
) -> str:
    parts = [
        "Write on-brand copy for a LinkedIn image card for this brief:",
        brief_block(brief),
        "",
        _TEMPLATE_GUIDANCE.get(template, _TEMPLATE_GUIDANCE[CardTemplate.photo_led]),
    ]
    tone_note = _TONE_GUIDANCE.get(tone, "")
    if tone_note:
        parts.append(tone_note)
    parts.append("")
    parts.append(_study_line(has_fundamentals))
    parts.append(_format_context(chunks))
    return "\n".join(parts)


# A strict schema, used as the structured-output format (gotcha #8, DECISIONS #40):
# cleaner than parsing markers mid-stream, and the reply validates exactly.
CARD_FIELDS_TOOL = {
    "name": "card_fields",
    "description": "Record the structured copy for a LinkedIn image card and suggest image search keywords.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "eyebrow": {
                "type": "string",
                "description": "Short category/kicker label above the headline. A few words, uppercase-friendly.",
            },
            "headline": {
                "type": "string",
                "description": "The hero line of the card. Punchy.",
            },
            "body": {
                "type": "string",
                "description": "One or two short supporting sentences. May be empty for very minimal cards.",
            },
            "cta": {
                "type": "string",
                "description": "A short call to action of a few words (e.g. 'Read the field notes'). Plain text only: no arrows, emoji, or symbols.",
            },
            "hashtag": {
                "type": "string",
                "description": "A single most-relevant hashtag including the leading #.",
            },
            "suggested_keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "3-6 concrete, literal stock-photo search terms matching the card's subject.",
            },
        },
        "required": ["eyebrow", "headline", "body", "cta", "hashtag", "suggested_keywords"],
    },
}


def build_fields_system() -> str:
    return _FIELDS_SYSTEM


def build_fields_user(brief: str, template: CardTemplate, copy: str) -> str:
    return "\n".join(
        [
            f"Card template: {template.value}.",
            "Original brief:",
            brief_block(brief),
            "",
            "Finished card copy to structure (keep its wording and voice):",
            fence("card_copy", copy),
            "",
            "Return the structured fields and suggested image keywords.",
        ]
    )
