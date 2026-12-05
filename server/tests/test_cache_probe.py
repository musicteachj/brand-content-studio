"""The free half of the prompt caching probe (evals/cache_probe.py): it sends nothing without
--confirm-paid-run, never overwrites a report, and renders what it measured. No model call."""
from datetime import date

from evals import cache_probe
from evals.cache_probe import BRIEFS, Call, render_report


def test_without_confirmation_nothing_is_sent(capsys):
    assert cache_probe.main([]) == 0
    assert "Nothing sent" in capsys.readouterr().out


def test_never_overwrites_a_report_without_force(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cache_probe, "REPORT_DIR", tmp_path)
    (tmp_path / f"cache-probe-{date.today():%Y-%m-%d}.md").write_text("earlier run")
    assert cache_probe.main(["--confirm-paid-run"]) == 2
    assert "pass --force" in capsys.readouterr().err


def test_every_probe_prompt_has_a_cacheable_system_prefix():
    from app.services.ai_pricing import estimate_tokens

    for brief in BRIEFS:
        system, user = cache_probe._prompts(brief)
        assert "</brand_fundamentals>" in system
        assert brief.split()[0] in user and brief.split()[0] not in system[-200:]
        # Comfortably over Sonnet 5.5's 512-token minimum, even by this generous estimate.
        assert estimate_tokens(system) > 2_000


def test_report_compares_the_two_arms():
    calls = [
        Call("uncached", 1, 2100, 5200, 0, 0, 600, 12_400),
        Call("cached", 1, 2000, 900, 4300, 0, 610, 13_500),
        Call("cached", 2, 1500, 950, 0, 4300, 590, 7_300),
    ]
    report = render_report(calls, model="claude-sonnet-5-5")
    assert "| cached | 2 | 1500 ms | 950 | 0 | 4300 | 590 | $0.0073 |" in report
    assert "- **uncached:**" in report and "- **cached:**" in report
    assert "—" not in report


def test_a_call_without_usage_counts_renders_as_unavailable():
    calls = [Call("cached", 1, 900, None, None, None, None, 12_000)]
    report = render_report(calls, model="claude-sonnet-5-5")
    assert "| cached | 1 | 900 ms | n/a | n/a | n/a | n/a | $0.0120 |" in report


def test_an_arm_without_usage_counts_has_no_input_cost():
    calls = [
        Call("uncached", 1, 1000, 4400, 0, 0, 300, 10_000),
        Call("cached", 1, 900, None, None, None, None, 12_000),
    ]
    report = render_report(calls, model="claude-sonnet-5-5")
    assert "- **cached:** input-side cost n/a," in report
    assert "- **uncached:** input-side cost $0.0088," in report


def test_known_cache_reads_pass_even_if_one_call_lacks_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_probe, "REPORT_DIR", tmp_path)
    calls = [
        Call("uncached", 1, 1000, 4400, 0, 0, 300, 10_000),
        Call("cached", 1, 900, 1000, 3400, 0, 300, 12_000),
        Call("cached", 2, 800, 1000, 0, 3400, 300, 5_000),
        Call("cached", 3, 800, None, None, None, None, 5_000),
    ]
    assert cache_probe.verdict(calls) == 0
    assert cache_probe.verdict(calls[:2] + calls[3:]) == 3  # nothing proves a read: unknown
    assert cache_probe.verdict([*calls[:2], Call("cached", 2, 800, 4400, 0, 0, 300, 9_000)]) == 1


def test_the_progress_line_matches_the_report_wording():
    line = cache_probe.progress_line(Call("cached", 2, 800, None, None, None, None, 5_000))
    assert "input n/a, write n/a, read n/a" in line and "None" not in line


def test_one_cached_call_is_unknown_not_a_failure():
    calls = [Call("uncached", 1, 1000, 4400, 0, 0, 300, 10_000), Call("cached", 1, 900, 1000, 3400, 0, 300, 12_000)]
    assert cache_probe.verdict(calls) == 3


def test_a_missing_time_to_first_text_reads_n_a():
    call = Call("cached", 1, None, 900, 0, 3400, 200, 6_000)
    assert "ttft n/a," in cache_probe.progress_line(call)
    report = render_report([call], model="claude-sonnet-5-5")
    assert "| cached | 1 | n/a | 900 |" in report and "None" not in report


def test_fewer_than_two_cached_calls_gives_its_own_reason():
    one = [Call("cached", 1, 900, 1000, 3400, 0, 300, 12_000)]
    assert "fewer than two cached calls" in cache_probe.verdict_message(one)
    unknown = one + [Call("cached", 2, 800, None, None, None, None, 5_000)]
    assert "no token counts" in cache_probe.verdict_message(unknown)
