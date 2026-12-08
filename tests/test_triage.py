from types import SimpleNamespace

import pytest

from citecrawl import crawler, db, triage
from citecrawl.review.tui import render_card

from .conftest import FakeSource

MODEL = "fake/model"


def fake_completion(answers):
    """answers: paper title -> raw model text (or an Exception to raise)."""
    def completion(model, messages, max_tokens):
        user = messages[1]["content"]
        for title, ans in answers.items():
            if f"Title: {title}\n" in user:
                if isinstance(ans, Exception):
                    raise ans
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=ans))])
        raise AssertionError("unexpected paper")
    return completion


@pytest.fixture
def project(conn):
    src = FakeSource({"s": ["a", "b", "c"], "d": ["s"]})
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    db.set_setting(conn, "topic", "Things about s.")
    return conn


def test_parse_verdict_tolerates_fences():
    assert triage.parse_verdict('```json\n{"label": "Relevant", "reason": "x"}\n```') == ("relevant", "x")
    with pytest.raises(ValueError):
        triage.parse_verdict('{"label": "maybe"}')
    with pytest.raises(ValueError):
        triage.parse_verdict("I think it is relevant")


def test_prompt_includes_topic_seeds_and_connections(project):
    system = triage.build_system_prompt(project, "Things about s.")
    assert "Things about s." in system and "Paper s" in system and '"unsure"' in system
    a = db.get_paper(project, "a")
    msg = triage.paper_message(project, a)
    assert "Title: Paper a" in msg and "no abstract available" in msg and "is cited by: Paper s" in msg


def test_hybrid_run(project):
    answers = {
        "Paper a": '{"label": "relevant", "reason": "on topic"}',
        "Paper b": '{"label": "irrelevant", "reason": "off topic"}',
        "Paper c": '{"label": "unsure", "reason": "no abstract"}',
        "Paper d": "garbage",
    }
    rows = triage.candidates(project, MODEL)
    assert {r["id"] for r in rows} == {"a", "b", "c", "d"}
    res = triage.run(project, rows, MODEL, "sys", "hybrid", completion=fake_completion(answers))
    st = {p: db.get_state(project, p)["status"] for p in "abcd"}
    assert st == {"a": "relevant", "b": "irrelevant", "c": "unsure", "d": "pending"}
    assert [f[0] for f in res.failures] == ["d"]
    # relevant LLM verdicts get expanded; unsure ones are queued for the human
    assert "a" in {r["paper_id"] for r in db.to_expand(project)}
    assert {r["id"] for r in db.review_queue(project, limit=10)} == {"c", "d"}
    # already-judged papers aren't sent again for the same model
    assert [r["id"] for r in triage.candidates(project, MODEL)] == ["d"]
    # the review card shows the suggestion
    card = render_card(project, db.get_paper(project, "c"))
    assert "llm:fake/model" in card and "UNSURE" in card and "no abstract" in card


def test_auto_mode_treats_unsure_as_irrelevant(project):
    answers = {t: '{"label": "unsure", "reason": "hmm"}' for t in ("Paper a", "Paper b", "Paper c", "Paper d")}
    triage.run(project, triage.candidates(project, MODEL), MODEL, "sys", "auto",
               completion=fake_completion(answers))
    assert db.status_counts(project)["irrelevant"] == 4
    assert "auto mode" in db.latest_llm_judgment(project, "a")["reason"]


def test_human_verdict_overrides_llm(project):
    triage.run(project, [db.get_paper(project, "a")], MODEL, "sys",
               completion=fake_completion({"Paper a": '{"label": "irrelevant", "reason": "no"}'}))
    assert db.get_state(project, "a")["status"] == "irrelevant"
    db.judge(project, "a", "relevant")
    triage.run(project, [db.get_paper(project, "a")], MODEL, "sys",
               completion=fake_completion({"Paper a": '{"label": "irrelevant", "reason": "no"}'}))
    assert db.get_state(project, "a")["status"] == "relevant"


def test_fatal_error_stops_run(project):
    class AuthenticationError(Exception):
        pass
    answers = {t: AuthenticationError("bad key") for t in ("Paper a", "Paper b", "Paper c", "Paper d")}
    with pytest.raises(AuthenticationError):
        triage.run(project, triage.candidates(project, MODEL), MODEL, "sys",
                   completion=fake_completion(answers), concurrency=1)


def test_estimate_uses_litellm_prices(project):
    rows = triage.candidates(project, MODEL)
    sys_prompt = triage.build_system_prompt(project, "t")
    est = triage.estimate(project, rows, "anthropic/claude-opus-5-5", sys_prompt)
    assert est.papers == 4 and est.input_tokens > 0 and est.cost and est.cost > 0
    assert triage.estimate(project, rows, "ollama/llama3.1", sys_prompt).cost == 0
    assert triage.estimate(project, rows, "nonexistent/model-xyz", sys_prompt).cost is None
