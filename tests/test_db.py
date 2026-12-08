from citecrawl import db
from citecrawl.models import Paper


def _add(conn, pid, status="pending"):
    db.upsert_paper(conn, Paper(id=pid, title=pid))
    db.insert_state(conn, pid, status, 1, None)


def test_upsert_keeps_existing_values(conn):
    db.upsert_paper(conn, Paper(id="a", title="T", abstract="abs"))
    db.upsert_paper(conn, Paper(id="a", title="T2", abstract=None))
    row = db.get_paper(conn, "a")
    assert row["title"] == "T2" and row["abstract"] == "abs"


def test_human_beats_auto_and_latest_wins(conn):
    _add(conn, "a")
    assert db.judge(conn, "a", "irrelevant", judge_name="llm:x") == "irrelevant"
    assert db.judge(conn, "a", "relevant") == "relevant"
    assert db.judge(conn, "a", "unsure", judge_name="llm:x") == "relevant"
    assert db.judge(conn, "a", "irrelevant") == "irrelevant"


def test_undo(conn):
    _add(conn, "a")
    db.judge(conn, "a", "relevant")
    db.judge(conn, "a", "irrelevant")
    assert db.undo_last_judgment(conn, "a") == "relevant"
    assert db.undo_last_judgment(conn, "a") == "pending"


def test_seed_status_is_sticky(conn):
    _add(conn, "s", "seed")
    assert db.judge(conn, "s", "irrelevant") == "seed"


def test_review_queue_orders_by_relevant_links(conn):
    _add(conn, "s", "seed")
    _add(conn, "r", "relevant")
    for p in ("x", "y"):
        _add(conn, p)
    db.add_edge(conn, "x", "s")
    db.add_edge(conn, "y", "s")
    db.add_edge(conn, "r", "y")
    assert [r["id"] for r in db.review_queue(conn, limit=5)] == ["y", "x"]
    assert db.relevant_links(conn, "y") == 2
    assert {d for d, _ in db.found_via(conn, "y")} == {"cites", "cited_by"}
