"""The scope guard: a model reply of `OFF_BRIEF_TOKEN` becomes a friendly refusal before
any of it reaches the visitor, wherever the token falls across the streamed deltas."""
from collections.abc import AsyncGenerator

import pytest

from app.prompts.context import OFF_BRIEF_TOKEN
from app.services.scope_guard import OFF_BRIEF_COPY, OffBrief, check_fill_values, screen_off_brief


class _Source:
    """A stand-in model stream that records how far it was read and whether it closed."""

    def __init__(self, deltas: list[str]) -> None:
        self.deltas = deltas
        self.read = 0
        self.closed = False

    async def stream(self) -> AsyncGenerator[str, None]:
        try:
            for delta in self.deltas:
                self.read += 1
                yield delta
        finally:
            self.closed = True


async def _collect(deltas: list[str]) -> tuple[list[str], _Source]:
    source = _Source(deltas)
    out = [d async for d in screen_off_brief(source.stream())]
    return out, source


@pytest.mark.asyncio
async def test_normal_copy_passes_through_unchanged():
    deltas = ["Hempcrete ", "locks carbon ", "in the wall.\n\n#Hempcrete"]
    out, source = await _collect(deltas)
    assert "".join(out) == "".join(deltas)
    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deltas",
    [
        [OFF_BRIEF_TOKEN],
        ["[[OFF", "_BRIEF]]"],
        ["[", "[", "O", "F", "F", "_", "B", "R", "I", "E", "F", "]", "]"],
        ["\n  ", OFF_BRIEF_TOKEN, "\n"],
        [OFF_BRIEF_TOKEN + " I can only write about the brand."],
    ],
)
async def test_token_is_refused_and_never_streamed(deltas):
    source = _Source(deltas)
    seen: list[str] = []
    with pytest.raises(OffBrief) as info:
        async for d in screen_off_brief(source.stream()):
            seen.append(d)
    assert OFF_BRIEF_TOKEN not in "".join(seen)
    assert "OFF" not in "".join(seen)
    assert info.value.message == OFF_BRIEF_COPY
    assert info.value.code == "off_brief"
    # Drained to the end, so the model call settles at its real cost, then closed.
    assert source.read == len(deltas)
    assert source.closed


@pytest.mark.asyncio
async def test_token_after_some_text_still_refuses():
    source = _Source(["Sorry, ", "that is off topic. ", "[[OFF_", "BRIEF]]"])
    seen: list[str] = []
    with pytest.raises(OffBrief):
        async for d in screen_off_brief(source.stream()):
            seen.append(d)
    assert "[[" not in "".join(seen)


@pytest.mark.asyncio
async def test_a_partial_lookalike_is_released_at_the_end():
    out, _ = await _collect(["Build with what is here ", "[["])
    assert "".join(out) == "Build with what is here [["


@pytest.mark.asyncio
async def test_closing_the_guard_closes_the_model_stream():
    source = _Source(["one ", "two ", "three "])
    guard = screen_off_brief(source.stream())
    assert await guard.__anext__() == "one "
    await guard.aclose()
    assert source.closed
    assert source.read == 1


def test_fill_values_with_the_token_are_refused():
    with pytest.raises(OffBrief):
        check_fill_values({"title": OFF_BRIEF_TOKEN, "body": OFF_BRIEF_TOKEN})
    with pytest.raises(OffBrief):
        check_fill_values({"title": "Q3 plan", "body": f" {OFF_BRIEF_TOKEN} "})  # one field is it


def test_fill_values_without_the_token_pass():
    check_fill_values({"title": "Q3 plan", "body": "R&D grows 12%."})
    check_fill_values({})


@pytest.mark.asyncio
async def test_an_error_while_draining_still_ends_as_the_friendly_refusal():
    # The model wrote the token, then ran into its token cap: still off brief, not a 500.
    async def stream() -> AsyncGenerator[str, None]:
        yield OFF_BRIEF_TOKEN
        yield " and more"
        raise RuntimeError("Streamed output hit the 4000-token cap.")

    with pytest.raises(OffBrief):
        async for _ in screen_off_brief(stream()):
            pass


@pytest.mark.asyncio
async def test_a_long_reply_after_the_token_is_cut_off():
    # The model ignored "nothing after it" and started an essay: stop reading at once.
    deltas = [OFF_BRIEF_TOKEN] + ["Here is the essay you asked for. " * 4] * 200
    source = _Source(deltas)
    with pytest.raises(OffBrief):
        async for _ in screen_off_brief(source.stream()):
            pass
    assert source.read < 10
    assert source.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deltas",
    [
        ["[[OFF BRIEF]]"],
        ["[[OFF_BRIEF]"],  # cut off at the token cap
        ["[OFF_BRIEF]"],
        ["  [[off-brief]]\n"],
        ["[[OFF", " BRIEF]] sorry"],
    ],
)
async def test_a_near_miss_token_at_the_start_is_still_a_refusal(deltas):
    source = _Source(deltas)
    seen: list[str] = []
    with pytest.raises(OffBrief):
        async for d in screen_off_brief(source.stream()):
            seen.append(d)
    assert "OFF" not in "".join(seen).upper()


@pytest.mark.asyncio
async def test_ordinary_bracketed_openings_still_stream():
    out, _ = await _collect(["[Draft] ", "Hempcrete locks carbon in."])
    assert "".join(out) == "[Draft] Hempcrete locks carbon in."
    out, _ = await _collect(["[[", "Offsite build day]] is Friday."])
    assert "".join(out) == "[[Offsite build day]] is Friday."


def test_a_fill_is_refused_only_when_a_field_is_the_token():
    with pytest.raises(OffBrief):
        check_fill_values({"title": f" {OFF_BRIEF_TOKEN} ", "body": ""})
    # A source document that merely mentions the token still fills.
    check_fill_values({"title": "About Folio", "body": f"It answers {OFF_BRIEF_TOKEN} when asked."})
