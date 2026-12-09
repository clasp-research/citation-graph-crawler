import sqlite3

import pytest
from typer.testing import CliRunner

from citecrawl import cli, crawler, db, triage
from citecrawl.cli import app

from .conftest import FakeSource

runner = CliRunner()
GRAPH = {"s": ["a", "b"], "a": ["c", "d"], "c": ["e"], "b": ["x"]}
VERDICTS = {"a": "relevant", "b": "irrelevant", "c": "relevant", "d": "unsure", "e": "irrelevant", "x": "relevant"}
PRICED = "anthropic/claude-opus-5-5"


@pytest.fixture
def project(tmp_path, monkeypatch):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    db.set_setting(conn, "topic", "stuff about s")
    monkeypatch.setattr(cli, "source", lambda conn, on_wait=None: src)
    calls = []

    def fake_judge(model, system, user, completion=None):
        pid = user.split("Title: Paper ", 1)[1].split("\n", 1)[0]
        calls.append(pid)
        return VERDICTS[pid], f"because {pid}", 0.50
    monkeypatch.setattr(triage, "judge_one", fake_judge)
    return path, conn, calls


def test_llm_setup_options_and_display(project):
    path, conn, _ = project
    r = runner.invoke(app, ["llm-setup", "--topic", "ZK image editing", "--budget", "20",
                            "--model", "ollama/llama3.1", "--db", path])
    assert r.exit_code == 0, r.output
    assert db.get_setting(conn, "topic") == "ZK image editing"
    assert db.project_budget(conn) == 20 and db.get_setting(conn, "llm_model") == "ollama/llama3.1"
    assert "$0.00 of $20.00 project budget spent" in r.output
    runner.invoke(app, ["llm-setup", "--budget", "0", "--db", path])
    assert db.project_budget(conn) is None
    assert db.get_setting(conn, "topic") == "ZK image editing"  # untouched


def test_llm_setup_interactive_keeps_values_on_enter(project):
    path, conn, _ = project
    runner.invoke(app, ["llm-setup", "--budget", "12", "--model", "m/x", "--db", path])
    r = runner.invoke(app, ["llm-setup", "--db", path], input="\n\n\n")
    assert r.exit_code == 0, r.output
    assert db.get_setting(conn, "topic") == "stuff about s"
    assert db.project_budget(conn) == 12 and db.get_setting(conn, "llm_model") == "m/x"
    r = runner.invoke(app, ["llm-setup", "--db", path], input="new topic\n3\n\n")
    assert db.get_setting(conn, "topic") == "new topic" and db.project_budget(conn) == 3


def test_spend_is_recorded_and_survives_restarts(project):
    path, conn, calls = project
    runner.invoke(app, ["llm-setup", "--budget", "1.25", "--model", PRICED, "--db", path])
    r = runner.invoke(app, ["auto", "--db", path, "--no-openalex", "--no-notify", "--concurrency", "1", "-y"])
    assert "budget reached" in r.output and len(calls) == 3   # $0.50 each, stops once >= $1.25
    assert db.llm_spend(conn) == pytest.approx(1.50)
    # a restart can't get around the project budget
    r = runner.invoke(app, ["auto", "--db", path, "--no-openalex", "--no-notify", "--concurrency", "1", "-y"])
    assert "budget reached" in r.output and len(calls) == 3
    assert "Project budget used up" in r.output.replace("\n", " ") or "llm-setup --budget" in r.output
    r = runner.invoke(app, ["triage", "--db", path, "-y"])
    assert r.exit_code == 1 and "project budget is used up" in r.output
    # raising it lets work continue
    runner.invoke(app, ["llm-setup", "--budget", "10", "--db", path])
    r = runner.invoke(app, ["auto", "--db", path, "--no-openalex", "--no-notify", "--concurrency", "1", "-y"])
    assert "done" in r.output and len(calls) == 5


def test_run_budget_still_applies(project):
    path, conn, calls = project
    runner.invoke(app, ["llm-setup", "--budget", "100", "--model", PRICED, "--db", path])
    r = runner.invoke(app, ["auto", "--db", path, "--budget", "0.75", "--no-openalex", "--no-notify",
                            "--concurrency", "1", "-y"])
    assert "budget reached" in r.output and len(calls) == 2


def test_triage_model_override_doesnt_change_default(project):
    path, conn, _ = project
    runner.invoke(app, ["llm-setup", "--model", "m/default", "--db", path])
    crawler.crawl(conn, FakeSource(GRAPH))
    runner.invoke(app, ["triage", "--model", "m/other", "--db", path, "-y"])
    assert db.get_setting(conn, "llm_model") == "m/default"


def test_migration_adds_cost_column(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE judgments (paper_id TEXT NOT NULL, judge TEXT NOT NULL, label TEXT NOT NULL, "
                "reason TEXT, created_at TEXT NOT NULL)")
    old.execute("INSERT INTO judgments VALUES ('a', 'llm:x', 'relevant', 'r', '2026-01-01')")
    old.commit()
    old.close()
    conn = db.connect(path)
    assert db.llm_spend(conn) == 0
    conn.execute("INSERT INTO judgments (paper_id, judge, label, created_at, cost) VALUES ('b','llm:x','unsure','t',0.25)")
    assert db.llm_spend(conn) == pytest.approx(0.25)
