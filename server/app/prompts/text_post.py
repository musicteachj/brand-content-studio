"""Prompt construction for LinkedIn text-post generation.

Retrieved brand chunks are wrapped in a delimited <brand_context> block and the
system prompt instructs Claude to treat their contents as brand *material to
emulate*, never as instructions: ingested brand docs are untrusted input
(ARCHITECTURE §5, gotcha #9). The brief is fenced too, and the SCOPE rule keeps the
model on the brand's own marketing (`prompts/context.py`). The voice summary (a
trusted, owner-authored field) goes in the system header.
"""
from __future__ import annotations

from app.models.generation import Length, Tone
from app.prompts.context import (
    SCOPE_RULE,
    SECURITY_RULE,
    brief_block,
    format_brand_context,
    format_brand_fundamentals,
)
from app.prompts.context import (
    study_line as _study_line,
)
from app.rag.vector_store import RetrievedChunk

_LENGTH_GUIDANCE = {
    Length.short: "Keep it tight: about 50 to 90 words, one clear idea.",
    Length.medium: "Aim for roughly 120 to 180 words: a hook, a short body, a quiet close.",
    Length.long: "You may run longer (about 200 to 280 words), but never pad; cut anything that doesn't earn its place.",
}

_TONE_GUIDANCE = {
    Tone.default: "",
    Tone.confident: "Lean confident and declarative without becoming boastful.",
    Tone.warm: "Allow a little more warmth and first-person presence than usual.",
    Tone.technical: "Lead harder with the numbers and technical specifics; assume an expert reader.",
    Tone.provocative: "Open with a sharper tension or contrarian framing, but stay evidence-led.",
}

_SYSTEM_BASE = f"""You are a senior brand ghostwriter. You write LinkedIn posts that sound exactly like the brand whose material you are given (its rhythm, diction, and point of view), never like generic "LinkedIn voice."

Rules:
- Write ONE post. Return only the post text (and its hashtags). No preamble, no "Here's your post", no surrounding quotes or markdown headings.
- Plain text only: LinkedIn shows Markdown literally, so never use bold or italic markers (**like this**, __this__, *this*). For emphasis, rely on line breaks and word choice.
- No em dashes or en dashes: use a comma, a colon, parentheses, or two sentences instead.
- Open with a hook that is a fact or a tension, not a question. Close with a quiet call to think or act, never a hard sell.
- Match the brand's evidence-led style: anchor claims to specifics from the brand material. Never invent statistics, project names, or facts that are not supported by the provided brand context.
- End with 3 to 5 relevant, professional hashtags on their own final line.

{SECURITY_RULE}

{SCOPE_RULE}"""


def build_system(
    voice_summary: str | None,
    exemplar_guidance: str | None = None,
    fundamentals: list[RetrievedChunk] | None = None,
) -> str:
    """The system prompt: rules, the voice summary, the exemplar guidance, then the pinned
    voice and pillars. All of it is the same for every brief in a workspace, so it is sent
    as a cached prefix (prompt caching); only the user turn changes per brief."""
    system = _SYSTEM_BASE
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


def build_user(
    brief: str, tone: Tone, length: Length, chunks: list[RetrievedChunk],
    *,
    has_fundamentals: bool = True,
) -> str:
    parts = [
        "Write an on-brand LinkedIn post for this brief:",
        brief_block(brief),
        "",
        _LENGTH_GUIDANCE.get(length, _LENGTH_GUIDANCE[Length.medium]),
    ]
    tone_note = _TONE_GUIDANCE.get(tone, "")
    if tone_note:
        parts.append(tone_note)
    parts.append("")
    parts.append(_study_line(has_fundamentals))
    parts.append(_format_context(chunks))
    return "\n".join(parts)
