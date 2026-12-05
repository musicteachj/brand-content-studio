"""The scope guard: the app side of the SCOPE rule in `prompts/context.py`.

When a brief asks for something other than the brand's own marketing content (an unrelated
task, harassment, false claims about real people or companies, a request for the system
prompt, and so on), the model replies with `OFF_BRIEF_TOKEN` alone, or, in a structured
call, puts it in every field. This module turns that into `OffBrief`, a friendly refusal:
the streaming routes send it as their SSE error frame, the JSON routes as a 422, and
nothing is saved. It costs no extra model call.

The stream screen holds back any trailing text that could be the start of the token, so the
token itself never reaches the visitor, even when it is split across deltas. (Text the model
writes before the token has already streamed; the error frame follows it.) When the token shows
up, the rest of the model stream is read before raising, so the ledger settles the call at
its real (tiny) cost. If the model keeps writing past `DRAIN_LIMIT_CHARS` anyway, the stream is
closed instead: the visitor gets the refusal at once, and the line keeps its reservation.
"""
from __future__ import annotations

import logging
import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing

from app.prompts.context import OFF_BRIEF_TOKEN
from app.utils.errors import UserFacingError

logger = logging.getLogger(__name__)

OFF_BRIEF_COPY = (
    "Folio only writes marketing content for this workspace's brand, so it set this brief "
    "aside. Try a brief about the brand's products, projects, customers, or point of view."
)


# How much text after the token is read before giving up and closing the stream.
DRAIN_LIMIT_CHARS = 400
# A near miss of the token at the start of a reply: one bracket or a separator off, or cut
# short. Matched case-insensitively against the reply's opening only.
_NEAR_MISS = re.compile(r"\[{1,2}\s*off[\s_-]?brief\b", re.IGNORECASE)
# How much of a reply that opens with `[` is held back while it could still be a near miss.
_OPENING_HOLD = 20


class OffBrief(UserFacingError):
    """The model judged the brief out of scope (SCOPE rule): HTTP 422 with friendly copy."""

    status_code = 422
    code = "off_brief"

    def __init__(self) -> None:
        super().__init__(OFF_BRIEF_COPY, log_detail="The model set an out-of-scope brief aside")


def _token_prefix_len(text: str) -> int:
    """The length of the longest end of `text` that could still grow into the token."""
    for size in range(min(len(text), len(OFF_BRIEF_TOKEN) - 1), 0, -1):
        if text.endswith(OFF_BRIEF_TOKEN[:size]):
            return size
    return 0


async def screen_off_brief(stream: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
    """Pass a model text stream through, raising `OffBrief` if it carries the token, or opens
    with a near miss of it (`[[OFF BRIEF]]`, `[OFF_BRIEF]`, or one cut short at the token cap).
    While a reply opens with `[`, its first `_OPENING_HOLD` characters are held back until it
    is clearly not a refusal; any other reply streams at once. Closing this generator closes
    `stream` at once (the routes rely on that on disconnect)."""
    async with aclosing(stream):
        pending = ""
        opened = False  # the opening is known not to be a refusal
        async for delta in stream:
            pending += delta
            if OFF_BRIEF_TOKEN in pending or (
                not opened and _NEAR_MISS.match(pending.lstrip())
            ):
                await _drain(stream, len(pending))
                raise OffBrief()
            if not opened:
                head = pending.lstrip()
                if not head or (head.startswith("[") and len(head) < _OPENING_HOLD):
                    continue
                opened = True
            held = _token_prefix_len(pending)
            ready, pending = pending[: len(pending) - held], pending[len(pending) - held :]
            if ready:
                yield ready
        if pending:
            yield pending


async def _drain(stream: AsyncGenerator[str, None], drained: int) -> None:
    """Read the rest of a refused reply, so the call settles at its real cost, but stop after
    `DRAIN_LIMIT_CHARS` (the caller's `aclosing` then closes the stream)."""
    try:
        async for rest in stream:
            drained += len(rest)
            if drained > DRAIN_LIMIT_CHARS:
                logger.info("Closed an off-brief reply still writing after the token")
                return
    except Exception:  # noqa: BLE001 (a cap or deadline after the token)
        logger.info("The stream failed after an off-brief token", exc_info=True)


def check_fill_values(values: Mapping[str, object]) -> None:
    """Raise `OffBrief` when a structured template fill set a field to the token. A field
    that only mentions it (a source document about this app, say) is ordinary copy."""
    if any(isinstance(v, str) and v.strip() == OFF_BRIEF_TOKEN for v in values.values()):
        raise OffBrief()
