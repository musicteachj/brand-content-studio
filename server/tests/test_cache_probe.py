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
