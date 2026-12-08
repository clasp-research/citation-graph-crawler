import json
import sqlite3

from citecrawl import db, dedup
from citecrawl.models import Paper

AUTH = ["S. Dziembowski", "Shahriar Ebrahimi", "Parisa Hassanizadeh"]


def _add(conn, pid, title, status, year=2025, authors=AUTH, doi=None):
    db.upsert_paper(conn, Paper(id=pid, title=title, year=year, authors=authors, doi=doi))
    db.insert_state(conn, pid, status, 0 if status == "seed" else 2, None)


def test_retitled_preprint_is_possible_duplicate_and_still_reviewed(conn):
    _add(conn, "pub", "VIMz: Private Proofs of Image Manipulation using Folding-based zkSNARKs", "seed")
    _add(conn, "pre", "VIMz: Verifiable Image Manipulation using Folding-based zkSNARKs", "pending", 2024)
    _add(conn, "other", "HyperVerITAS: Verifying Image Transformations at Scale", "pending")
    _add(conn, "survey", "A survey of folding-based zero-knowledge proofs", "pending", authors=["X. Li"])
    assert dedup.sweep(conn) == 0
    st = db.get_state(conn, "pre")
    assert st["status"] == "pending" and st["possible_duplicate_of"] == "pub"
    assert db.get_state(conn, "other")["possible_duplicate_of"] is None
    assert db.get_state(conn, "survey")["possible_duplicate_of"] is None
    queue = {r["id"]: r for r in db.review_queue(conn, limit=10)}
    assert set(queue) == {"pre", "other", "survey"}
    from citecrawl.review.tui import render_card
    assert "POSSIBLE DUPLICATE" in render_card(conn, queue["pre"])
    assert "POSSIBLE DUPLICATE" not in render_card(conn, queue["other"])


def test_heuristic_duplicates_from_old_version_are_unhidden(conn):
    _add(conn, "pub", "VIMz: Private Proofs of Image Manipulation using Folding-based zkSNARKs", "seed")
    _add(conn, "pre", "VIMz: Verifiable Image Manipulation using Folding-based zkSNARKs", "pending", 2024)
    conn.execute("UPDATE paper_state SET status='duplicate', duplicate_of='pub' WHERE paper_id='pre'")
    dedup.sweep(conn)
    st = db.get_state(conn, "pre")
    assert (st["status"], st["duplicate_of"], st["possible_duplicate_of"]) == ("pending", None, "pub")


def test_same_title_different_authors_is_not_duplicate(conn):
    _add(conn, "a", "Deep Learning for Image Forensics: A Comprehensive Study", "relevant")
    _add(conn, "b", "Deep Learning for Image Forensics: A Comprehensive Study Revisited", "pending",
         authors=["Someone Else"])
    assert dedup.sweep(conn) == 0


def test_same_doi_is_duplicate(conn):
    _add(conn, "a", "Title One", "irrelevant", doi="10.1/X")
    _add(conn, "b", "Completely different", "pending", doi="10.1/x", authors=[])
    assert dedup.sweep(conn) == 1
    st = db.get_state(conn, "b")
    assert st["status"] == "duplicate" and st["duplicate_of"] == "a"
    assert db.review_queue(conn, limit=10) == []


def test_migrates_v0_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE papers (id TEXT PRIMARY KEY, doi TEXT, arxiv_id TEXT, dblp_key TEXT,
            title TEXT, abstract TEXT, year INTEGER, venue TEXT, authors_json TEXT, url TEXT,
            citation_count INTEGER, fetched_at TEXT);
        CREATE TABLE paper_state (paper_id TEXT PRIMARY KEY REFERENCES papers(id),
            status TEXT NOT NULL CHECK (status IN ('seed','pending','relevant','irrelevant','unsure','deferred')),
            depth INTEGER NOT NULL, discovered_from TEXT, expanded_at TEXT);
        INSERT INTO papers (id, title) VALUES ('a', 'A');
        INSERT INTO paper_state VALUES ('a', 'seed', 0, NULL, '2026-01-01');
    """)
    old.close()
    conn = db.connect(path)
    row = db.get_state(conn, "a")
    assert row["status"] == "seed" and row["expanded_at"] == "2026-01-01" and row["duplicate_of"] is None
    assert row["possible_duplicate_of"] is None
    conn.execute("UPDATE paper_state SET status='duplicate' WHERE paper_id='a'")  # new CHECK allows it
