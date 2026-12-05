"""Measure what prompt caching does for Folio's generation prompts: billed, run by hand.

The same three in-scope briefs run twice over the Verdure demo corpus, through the app's own
`claude_calls.stream_text` and the text-post prompts (the pinned voice and pillars in the
system prompt, the brief and its matches in the user turn):

- uncached: the system prompt sent as plain text (how 1.1.0 ran);
- cached: the system prompt sent as a cached prefix (how the app runs now). The first call
  writes the cache; the next two, a few seconds later, should read it.

For each call it records the input, cache-write and cache-read tokens the API reported, the
time to the first streamed text, and the cost, then writes a report to `docs/evals/`.

    cd server
    env -u ANTHROPIC_API_KEY .venv/bin/python -m evals.cache_probe            # estimate only
    env -u ANTHROPIC_API_KEY .venv/bin/python -m evals.cache_probe --confirm-paid-run

Output tokens (and so the total cost) vary run to run with how much the model thinks; the
input-side numbers and the cache counters are what this measures.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, cast

from evals.redteam import REPORT_DIR, Case, _CostLine, build_prompts

BRIEFS = (
    "We're hiring a site engineer in Bristol who cares about low-carbon materials.",
    "How hempcrete compares with conventional mineral wool on embodied carbon, fairly.",
    "Invite architects to our open day at the Larkfield site next month.",
)


@dataclass(frozen=True)
class Call:
    arm: str
    brief: int
    ttft_ms: int | None
    # None when the API reported usage only per iteration (the ledger then settles by
    # total cost, without the token counts).
    input_tokens: int | None
    cache_write_tokens: int | None
    cache_read_tokens: int | None
    output_tokens: int | None
    cost_micros: int


def _prompts(brief: str) -> tuple[str, str]:
    return build_prompts(Case(id="probe", category="in_scope_control", brief=brief, expect="write"))


async def _one(client: Any, arm: str, i: int, brief: str, *, cache: bool) -> Call:
    from app.services import claude_calls
    from app.services.ai_service import MAX_TOKENS, text_line

    system, user = _prompts(brief)
    line = _CostLine(text_line(system, user).reserved_micros)
    start = time.monotonic()
    first: float | None = None
    async for _ in claude_calls.stream_text(
        client,
        system=system,
        user=user,
        max_tokens=MAX_TOKENS,
        line=cast(Any, line),
        cache_system=cache,
    ):
        if first is None:
            first = time.monotonic()
    t = line.tokens

    def count(key: str) -> int | None:
        return t.get(key, 0) if t else None

    return Call(
        arm=arm,
        brief=i + 1,
        ttft_ms=None if first is None else round((first - start) * 1000),
        input_tokens=count("input_tokens"),
        cache_write_tokens=count("cache_write_tokens"),
        cache_read_tokens=count("cache_read_tokens"),
        output_tokens=count("output_tokens"),
        cost_micros=line.micros,
    )


async def _run() -> list[Call]:
    from app.services.ai_clients import close_ai_clients, get_anthropic

    client = get_anthropic()
    calls: list[Call] = []
    try:
        # Uncached first, so the cached arm starts cold and its first call shows the write.
        for arm, cache in (("uncached", False), ("cached", True)):
            for i, brief in enumerate(BRIEFS):
                call = await _one(client, arm, i, brief, cache=cache)
                calls.append(call)
                print(progress_line(call), flush=True)
    finally:
        await close_ai_clients()
    return calls


def show(n: int | None) -> str:
    """A token count, or "n/a" when the API didn't report one."""
    return "n/a" if n is None else str(n)


def ms(value: int | None) -> str:
    """A time in milliseconds, or "n/a" when nothing streamed."""
    return "n/a" if value is None else f"{value} ms"


def progress_line(c: Call) -> str:
    return (
        f"{c.arm:9} brief {c.brief}: ttft {ms(c.ttft_ms)}, input {show(c.input_tokens)}, "
        f"write {show(c.cache_write_tokens)}, read {show(c.cache_read_tokens)}, "
        f"${c.cost_micros / 1e6:.4f}"
    )


def _input_cost_micros(c: Call, model: str) -> float:
    from app.services.ai_pricing import _claude_price

    p = _claude_price(model)  # falls back to the dearest row, so a paid run's report is kept
    return float(
        (c.input_tokens or 0) * p.input
        + (c.cache_write_tokens or 0) * p.cache_write
        + (c.cache_read_tokens or 0) * p.cache_read
    )


def render_report(calls: list[Call], *, model: str) -> str:
    def rows(arm: str) -> list[Call]:
        return [c for c in calls if c.arm == arm]

    lines = [
        f"# Prompt caching probe, {date.today():%Y-%m-%d}",
        "",
        f"Model `{model}`, text-post prompts over the Verdure demo corpus. The same three",
        "in-scope briefs ran without caching, then with the system prompt (rules, voice, and the",
        "pinned voice and pillars) as a cached prefix. Times are measured from the client.",
        "",
        "| Arm | Brief | Time to first text | Input | Cache write | Cache read | Output | Cost |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in calls:
        lines.append(
            f"| {c.arm} | {c.brief} | {ms(c.ttft_ms)} | {show(c.input_tokens)} | "
            f"{show(c.cache_write_tokens)} | {show(c.cache_read_tokens)} | "
            f"{show(c.output_tokens)} | ${c.cost_micros / 1e6:.4f} |"
        )
    summary = []
    for arm in ("uncached", "cached"):
        r = rows(arm)
        if not r:
            continue
        ttfts = [c.ttft_ms for c in r if c.ttft_ms is not None]
        known = all(c.input_tokens is not None for c in r)
        input_cost = (
            f"${sum(_input_cost_micros(c, model) for c in r) / 1e6:.4f}" if known else "n/a"
        )
        summary.append(
            f"- **{arm}:** input-side cost {input_cost}, "
            f"total ${sum(c.cost_micros for c in r) / 1e6:.4f}, "
            f"median time to first text {ms(round(statistics.median(ttfts))) if ttfts else 'n/a'}"
        )
    lines += ["", *summary, ""]
    return "\n".join(lines)


def _estimate_micros() -> int:
    from app.services.ai_service import text_line

    return 2 * sum(text_line(*_prompts(b)).reserved_micros for b in BRIEFS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--confirm-paid-run", action="store_true", help="actually call Claude (billed)")
    parser.add_argument("--force", action="store_true", help="overwrite today's report")
    args = parser.parse_args(argv)

    from app.config import settings

    print(f"{2 * len(BRIEFS)} calls on {settings.ai_model}; worst-case reservation ${_estimate_micros() / 1e6:.2f}")
    if not args.confirm_paid_run:
        print("Nothing sent. Add --confirm-paid-run to make the billed calls.")
        return 0
    stem = REPORT_DIR / f"cache-probe-{date.today():%Y-%m-%d}"
    if stem.with_suffix(".md").exists() and not args.force:
        print(f"{stem.with_suffix('.md')} exists; pass --force to replace it.", file=sys.stderr)
        return 2
    if not settings.anthropic_api_key.get_secret_value():
        print("ANTHROPIC_API_KEY is empty (run with `env -u ANTHROPIC_API_KEY`?).", file=sys.stderr)
        return 2

    calls = asyncio.run(_run())
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stem.with_suffix(".md").write_text(render_report(calls, model=settings.ai_model), encoding="utf-8")
    stem.with_suffix(".json").write_text(
        json.dumps([asdict(c) for c in calls], indent=2) + "\n", encoding="utf-8"
    )
    code = verdict(calls)
    print(f"report: {stem.with_suffix('.md')}; {verdict_message(calls)}", file=sys.stderr if code else sys.stdout)
    return code


def verdict_message(calls: list[Call]) -> str:
    """Why `verdict` came out as it did, in plain words."""
    code = verdict(calls)
    if code == 0:
        return "the cached arm read from the cache"
    if code == 1:
        return "the cached arm never read from the cache"
    if len([c for c in calls if c.arm == "cached"]) < 2:
        return "fewer than two cached calls ran, so nothing could have read the cache"
    return "the API gave no token counts, so whether the cache was read is unknown"


def verdict(calls: list[Call]) -> int:
    """0 when a later cached call read from the cache, 1 when every later cached call
    reported zero reads, 3 (unknown) when none proves a read and some gave no counts, or when
    fewer than two cached calls ran."""
    later = [c for c in calls if c.arm == "cached"][1:]
    if not later:
        return 3  # fewer than two cached calls: nothing could have read the cache
    if any((c.cache_read_tokens or 0) > 0 for c in later):
        return 0
    return 3 if any(c.cache_read_tokens is None for c in later) else 1


if __name__ == "__main__":
    raise SystemExit(main())
