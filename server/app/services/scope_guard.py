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
    """Pass a model text stream through, raising `OffBrief` if it carries the token.
    Closing this generator closes `stream` at once (the routes rely on that on disconnect)."""
    async with aclosing(stream):
        pending = ""
        async for delta in stream:
            pending += delta
            if OFF_BRIEF_TOKEN in pending:
                drained = len(pending)
                try:
                    async for rest in stream:  # drain: the call settles at its real cost
                        drained += len(rest)
                        if drained > DRAIN_LIMIT_CHARS:
                            logger.info("Closed an off-brief reply still writing after the token")
                            break  # aclosing closes the stream; the line keeps its reservation
                except Exception:  # noqa: BLE001 (a cap or deadline after the token)
                    logger.info("The stream failed after an off-brief token", exc_info=True)
                raise OffBrief()
            held = _token_prefix_len(pending)
            ready, pending = pending[: len(pending) - held], pending[len(pending) - held :]
            if ready:
                yield ready
        if pending:
            yield pending


def check_fill_values(values: Mapping[str, object]) -> None:
    """Raise `OffBrief` when a structured template fill set any field to the token."""
    if any(isinstance(v, str) and OFF_BRIEF_TOKEN in v for v in values.values()):
        raise OffBrief()
