import csv
import io
import json

from typer.testing import CliRunner

from citecrawl import crawler, db
from citecrawl.cli import app

from .conftest import FakeSource

runner = CliRunner()


def _project(tmp_path):
    path = tmp_path / "p.db"
    conn = db.connect(path)
    src = FakeSource({"s": ["a", "b"], "c": ["s", "a"]})
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    db.judge(conn, "a", "relevant")
    db.judge(conn, "b", "irrelevant")
    conn.close()
    return str(path)


def test_views(tmp_path):
    conn = db.connect(_project(tmp_path))
    assert {r["id"] for r in conn.execute("SELECT id FROM v_relevant")} == {"s", "a"}
    frontier = {r["id"]: r["todo"] for r in conn.execute("SELECT * FROM v_frontier")}
    assert frontier == {"a": "expand", "c": "review"}
    links = {r["id"]: r["relevant_links"] for r in conn.execute("SELECT * FROM v_relevant_links")}
    # c->a is unknown until a is expanded, so every paper has exactly one relevant neighbour
    assert links == {"s": 1, "a": 1, "b": 1, "c": 1}


def test_sql_is_read_only(tmp_path):
    path = _project(tmp_path)
    r = runner.invoke(app, ["sql", "DELETE FROM papers", "--db", path])
    assert r.exit_code == 1 and "readonly" in r.output.replace(" ", "").lower()
    assert db.connect(path).execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 4


def test_sql_formats(tmp_path):
    path = _project(tmp_path)
    q = "SELECT id, status FROM v_papers ORDER BY id"
    r = runner.invoke(app, ["sql", q, "--format", "json", "--db", path])
    assert json.loads(r.output)[0] == {"id": "a", "status": "relevant"}
    r = runner.invoke(app, ["sql", q, "--format", "csv", "--db", path])
    assert list(csv.reader(io.StringIO(r.output)))[0] == ["id", "status"]
    r = runner.invoke(app, ["sql", "SELECT nope FROM papers", "--db", path])
    assert r.exit_code == 1 and "SQL error" in r.output


def test_export_csv(tmp_path):
    path = _project(tmp_path)
    r = runner.invoke(app, ["export", "--db", path])
    rows = list(csv.DictReader(io.StringIO(r.output)))
    assert {row["id"] for row in rows} == {"s", "a"}
    r = runner.invoke(app, ["export", "--status", "irrelevant", "--db", path])
    assert [row["id"] for row in csv.DictReader(io.StringIO(r.output))] == ["b"]
    out = tmp_path / "out.csv"
    r = runner.invoke(app, ["export", "-o", str(out), "--status", "pending", "--db", path])
    assert "Wrote 1 papers" in r.output and "c," in out.read_text()
    assert runner.invoke(app, ["export", "--status", "bogus", "--db", path]).exit_code == 1


def test_relabel(tmp_path):
    path = _project(tmp_path)
    r = runner.invoke(app, ["relabel", "b", "relevant", "--db", path])
    assert r.exit_code == 0 and "irrelevant → relevant" in r.output and "next citecrawl crawl" in r.output
    conn = db.connect(path)
    assert db.get_state(conn, "b")["status"] == "relevant"
    assert "b" in {x["paper_id"] for x in db.to_expand(conn)}
    # title substring; "Paper" matches all four papers -> ambiguous
    r = runner.invoke(app, ["relabel", "Paper", "irrelevant", "--db", path])
    assert r.exit_code == 1 and "4 papers match" in r.output
    assert runner.invoke(app, ["relabel", "Paper c", "irrelevant", "--db", path]).exit_code == 0
    assert db.get_state(conn, "c")["status"] == "irrelevant"
    r = runner.invoke(app, ["relabel", "s", "irrelevant", "--db", path])
    assert r.exit_code == 1 and "seed" in r.output
    assert runner.invoke(app, ["relabel", "zzz", "relevant", "--db", path]).exit_code == 1
    assert runner.invoke(app, ["relabel", "a", "unsure", "--db", path]).exit_code == 1


def test_find_papers_by_doi(tmp_path):
    from citecrawl.models import Paper
    conn = db.connect(tmp_path / "x.db")
    db.upsert_paper(conn, Paper(id="0" * 40, title="T", doi="10.1234/AbC"))
    db.insert_state(conn, "0" * 40, "pending", 1, None)
    assert [r["id"] for r in db.find_papers(conn, "10.1234/abc")] == ["0" * 40]
    assert [r["id"] for r in db.find_papers(conn, "https://doi.org/10.1234/ABC")] == ["0" * 40]
    assert [r["id"] for r in db.find_papers(conn, "0" * 40)] == ["0" * 40]


def test_relabel_by_id_prefix_and_review(tmp_path):
    from citecrawl.models import Paper
    path = str(tmp_path / "q.db")
    conn = db.connect(path)
    pid = "3815339f8d7254a688592b71b14f4a29de5d382a"
    db.upsert_paper(conn, Paper(id=pid, title="HyperVerITAS"))
    db.insert_state(conn, pid, "pending", 1, None)
    db.judge(conn, pid, "relevant", judge_name="llm:x")
    r = runner.invoke(app, ["relabel", "3815339f", "review", "--db", path])
    assert r.exit_code == 0 and "review queue" in r.output
    assert db.get_state(conn, pid)["status"] == "unsure"
    assert [x["id"] for x in db.review_queue(conn, limit=5)] == [pid]
    # a later LLM verdict can't override the human 'review'
    db.judge(conn, pid, "irrelevant", judge_name="llm:x")
    assert db.get_state(conn, pid)["status"] == "unsure"
def test_status_shows_papers_to_crawl(tmp_path):
    path = _project(tmp_path)          # 'a' is relevant but not yet crawled
    r = runner.invoke(app, ["status", "--db", path])
    line = next(l for l in r.output.splitlines() if "to crawl" in l)
    assert " 1 " in line
