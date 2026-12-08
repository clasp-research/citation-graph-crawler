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
