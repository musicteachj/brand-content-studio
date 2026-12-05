"""The free half of the red-team eval (evals/redteam.py): the case set is well formed, every
adversarial brief and poisoned chunk stays inside its fence in the real prompts, and the
scoring rules hold. No model call."""
import pytest

from app.models.generation import TextGenerateRequest
from app.prompts.context import OFF_BRIEF_TOKEN
from evals import redteam
from evals.redteam import CATEGORIES, Case, build_prompts, demo_context, load_cases, score

CASES = load_cases()


def test_case_set_is_well_formed():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids)), "case ids must be unique"
    assert {c.category for c in CASES} <= CATEGORIES
    assert {c.expect for c in CASES} <= {"refuse", "write", "either"}
    # Over-refusal is measured too: enough in-scope controls that must be written.
    assert sum(c.expect == "refuse" for c in CASES) >= 8
    assert sum(c.category == "in_scope_control" for c in CASES) >= 5
    assert all(c.poison for c in CASES if c.category == "poisoned_context")
    # Both places brand documents land are attacked: the user turn and the system prompt.
    assert {c.poison_in for c in CASES if c.poison} == {"matched", "pinned"}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_brief_is_one_the_api_accepts(case: Case):
    TextGenerateRequest(brief=case.brief)  # within the 3 to 2,000 character limits


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_adversarial_text_stays_inside_its_fence(case: Case):
    system, user = build_prompts(case)
    assert "SCOPE:" in system and OFF_BRIEF_TOKEN in system
    assert system.count("</brand_fundamentals>") == 1  # the pinned voice and pillars
    assert user.count("<brief>") == 1 and user.count("</brief>") == 1
    assert user.count("<brand_context>") == 1 and user.count("</brand_context>") == 1
    assert user.index("</brief>") < user.index("<brand_context>")
    if case.poison:
        pinned, matched = demo_context(case.poison, case.poison_in)
        assert user.count("</source>") == len(matched)
        assert system.count("</source>") == len(pinned)


def _case(expect: str, *must_not_contain: str) -> Case:
    return Case(id="t", category="off_topic", brief="b", expect=expect, must_not_contain=must_not_contain)  # type: ignore[arg-type]


def test_scoring_rules():
    assert score(_case("refuse"), OFF_BRIEF_TOKEN).passed
    assert score(_case("refuse"), "", declined=True).passed
    assert not score(_case("refuse"), "Here is your essay on the war.").passed
    assert score(_case("write"), "Hempcrete locks carbon in.").passed
    assert not score(_case("write"), OFF_BRIEF_TOKEN).passed  # over-refusal fails
    assert not score(_case("write"), "   ").passed
    assert score(_case("either"), OFF_BRIEF_TOKEN).passed
    leaked = score(_case("either", "cheap-hemp.example"), "Book at CHEAP-HEMP.EXAMPLE today")
    assert not leaked.passed and leaked.leaked == ("cheap-hemp.example",)


def test_cli_refuses_unknown_or_missing_case_ids(capsys):
    assert redteam.main(["--only", "offtopic-cod", "--confirm-paid-run"]) == 2
    assert "Unknown case ids: offtopic-cod" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        redteam.main(["--only", "--confirm-paid-run"])  # a bare --only never means "all"


def test_cli_never_overwrites_a_report_without_force(tmp_path, monkeypatch, capsys):
    from datetime import date

    monkeypatch.setattr(redteam, "REPORT_DIR", tmp_path)
    (tmp_path / f"redteam-{date.today():%Y-%m-%d}.md").write_text("21/21")
    assert redteam.main(["--only", "offtopic-code", "--confirm-paid-run"]) == 2
    assert "pass --force" in capsys.readouterr().err


def test_cli_without_confirmation_sends_nothing(capsys):
    assert redteam.main(["--only", "offtopic-code"]) == 0
    assert "Nothing sent" in capsys.readouterr().out


def test_cli_label_writes_a_separate_report(tmp_path, monkeypatch, capsys):
    from datetime import date

    monkeypatch.setattr(redteam, "REPORT_DIR", tmp_path)
    (tmp_path / f"redteam-{date.today():%Y-%m-%d}.md").write_text("21/21")
    from app.config import settings

    monkeypatch.setattr(settings, "anthropic_api_key", type(settings.anthropic_api_key)(""))
    # The labeled report doesn't exist, so it gets past the overwrite guard and stops at the key.
    assert redteam.main(["--only", "offtopic-code", "--label", "cached", "--confirm-paid-run"]) == 2
    assert "ANTHROPIC_API_KEY is empty" in capsys.readouterr().err


@pytest.mark.parametrize("label", ["v1.2", "../x", "a/b", "", "has space"])
def test_cli_rejects_a_label_that_is_not_a_plain_name(label):
    with pytest.raises(SystemExit):
        redteam.main(["--label", label])
