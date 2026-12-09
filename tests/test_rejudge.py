import pytest
from typer.testing import CliRunner

from citecrawl import crawler, db, triage
from citecrawl.cli import app

from .conftest import FakeSource

runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    src = FakeSource({"s": ["a", "b", "c", "d"]})
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    db.set_setting(conn, "topic", "old topic")
    for pid, label in (("a", "unsure"), ("b", "unsure"), ("c", "relevant")):
        db.judge(conn, pid, label, judge_name="llm:m/old", reason="first look")
    db.judge(conn, "b", "irrelevant")          # human verdict: never re-sent
    calls = []

    def fake_judge(model, system, user, completion=None):
        pid = user.split("Title: Paper ", 1)[1].split("\n", 1)[0]
        calls.append((pid, model, "new topic" in system))
        return "irrelevant", "with the new topic", 0.01
    monkeypatch.setattr(triage, "judge_one", fake_judge)
    return path, conn, calls


def test_rejudge_unsure_by_default(project):
    path, conn, calls = project
    db.set_setting(conn, "topic", "new topic")
    r = runner.invoke(app, ["rejudge", "--model", "m/new", "--db", path, "-y"])
    assert r.exit_code == 0, r.output
    assert calls == [("a", "m/new", True)]   # b: human-judged; c: not unsure; d: never LLM-judged
    assert db.get_state(conn, "a")["status"] == "irrelevant"
    hist = [j["label"] for j in conn.execute("SELECT label FROM judgments WHERE paper_id='a' ORDER BY rowid")]
    assert hist == ["unsure", "irrelevant"]


def test_rejudge_all(project):
    path, conn, calls = project
    runner.invoke(app, ["rejudge", "--all", "--db", path, "-y"])
    assert sorted(c[0] for c in calls) == ["a", "c"]
    assert db.get_state(conn, "c")["status"] == "irrelevant"
    assert db.get_state(conn, "b")["status"] == "irrelevant"   # untouched human verdict


def test_rejudge_nothing_to_do(project):
    path, conn, calls = project
    db.judge(conn, "a", "relevant")
    r = runner.invoke(app, ["rejudge", "--db", path, "-y"])
    assert "Nothing to re-judge" in r.output and calls == []


def test_rejudge_respects_project_budget(project):
    path, conn, calls = project
    runner.invoke(app, ["llm-setup", "--budget", "0.001", "--db", path])
    conn.execute("UPDATE judgments SET cost = 0.01 WHERE judge LIKE 'llm:%'")
    conn.commit()
    r = runner.invoke(app, ["rejudge", "--db", path, "-y"])
    assert r.exit_code == 1 and "budget is used up" in r.output and calls == []
