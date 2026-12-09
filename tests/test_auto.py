import pytest
from typer.testing import CliRunner

from citecrawl import cli, crawler, db, triage
from citecrawl.cli import app

from .conftest import FakeSource

runner = CliRunner()

# s cites a, b; a cites c, d; c cites e; b cites x
GRAPH = {"s": ["a", "b"], "a": ["c", "d"], "c": ["e"], "b": ["x"]}
VERDICTS = {"a": "relevant", "b": "irrelevant", "c": "relevant", "d": "unsure", "e": "irrelevant", "x": "relevant"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    path = tmp_path / "p.db"
    conn = db.connect(path)
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    db.set_setting(conn, "topic", "stuff about s")
    conn.close()
    monkeypatch.setattr(cli, "source", lambda conn, on_wait=None: src)
    calls = []

    def fake_judge(model, system, user, completion=None):
        pid = user.split("Title: Paper ", 1)[1].split("\n", 1)[0]
        calls.append(pid)
        return VERDICTS[pid], f"because {pid}", 0.50
    monkeypatch.setattr(triage, "judge_one", fake_judge)
    return str(path), src, calls


def run_auto(path, *extra, input=None):
    return runner.invoke(app, ["auto", "--db", path, "--no-openalex", "--no-notify", "--concurrency", "1", *extra],
                         input=input)


def test_preflight_shows_settings_and_can_be_declined(project):
    path, src, calls = project
    r = run_auto(path, "--model", "anthropic/claude-opus-5-5", "--budget", "7", input="n\n")
    assert "stuff about s" in r.output and "anthropic/claude-opus-5-5" in r.output
    assert "$7.00" in r.output and "hybrid" in r.output and "Start?" in r.output
    assert calls == [] and src.calls == []


def test_loops_until_only_human_review_left(project):
    path, src, calls = project
    r = run_auto(path, "--model", "fake/model", "-y")
    assert r.exit_code == 0, r.output
    # b was irrelevant -> x never discovered; a and c relevant -> expanded
    assert src.expanded() == {"s", "a", "c"}
    assert sorted(calls) == ["a", "b", "c", "d", "e"]
    conn = db.connect(path)
    st = {r["paper_id"]: r["status"] for r in conn.execute("SELECT * FROM paper_state")}
    assert st == {"s": "seed", "a": "relevant", "b": "irrelevant", "c": "relevant", "d": "unsure", "e": "irrelevant"}
    assert "done" in r.output and "1 papers are waiting for your review" in r.output
    assert "[d" in r.output or "r1" in r.output  # timestamped round-prefixed log lines


def test_budget_stops_run(project):
    path, src, calls = project
    # each fake verdict costs $0.50; budget $0.75 -> stops after 2 verdicts
    r = run_auto(path, "--model", "anthropic/claude-opus-5-5", "--budget", "0.75", "-y")
    assert r.exit_code == 0, r.output
    assert "budget reached" in r.output and len(calls) == 2


def test_human_verdicts_are_respected(project):
    path, src, calls = project
    conn = db.connect(path)
    crawler.crawl(conn, src)          # a, b pending
    db.judge(conn, "a", "irrelevant")  # human gets there first
    r = run_auto(path, "--model", "fake/model", "-y")
    assert r.exit_code == 0, r.output
    assert "a" not in calls and db.get_state(conn, "a")["status"] == "irrelevant"
    assert src.expanded() == {"s"}


def test_requires_topic(tmp_path):
    path = tmp_path / "p.db"
    db.connect(path).close()
    r = runner.invoke(app, ["auto", "--db", str(path), "-y"])
    assert r.exit_code == 1 and "topic" in r.output
