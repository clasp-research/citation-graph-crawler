import asyncio

from typer.testing import CliRunner

from citecrawl import crawler, db, dedup
from citecrawl.cli import app
from citecrawl.graph import build_graph
from citecrawl.models import Paper

runner = CliRunner()
AUTH = ["S. Dziembowski", "Shahriar Ebrahimi", "Parisa Hassanizadeh"]


def add(conn, pid, title, status, year=2025, venue=None, doi=None, cites=0, authors=AUTH, abstract=None):
    db.upsert_paper(conn, Paper(id=pid, title=title, year=year, venue=venue, doi=doi,
                                citation_count=cites, authors=authors, abstract=abstract))
    db.insert_state(conn, pid, status, 0 if status == "seed" else 1, None)


def vimz(conn):
    """Published VIMz (seed) + ePrint preprint (relevant), each with its own citers."""
    add(conn, "pub", "VIMz: Private Proofs of Image Manipulation using Folding-based zkSNARKs", "seed",
        venue="PoPETs", doi="10.56553/popets-2025-0065", cites=5)
    add(conn, "pre", "VIMz: Verifiable Image Manipulation using Folding-based zkSNARKs", "relevant",
        year=2024, venue="IACR Cryptology ePrint Archive", cites=9, abstract="We present VIMz…")
    for pid in ("r1", "r2", "r3"):
        add(conn, pid, f"Related paper {pid}", "relevant", authors=["X Y"])
    db.add_edge(conn, "r1", "pub")
    db.add_edge(conn, "r2", "pre")
    db.add_edge(conn, "r3", "pre")
    db.add_edge(conn, "r3", "pub")  # cites both versions: counts once after merge
    conn.commit()


def test_merge_combines_citations_and_keeps_raw_edges(conn):
    vimz(conn)
    assert db.relevant_links(conn, "pub") == 2
    assert db.merge(conn, "pub", "pre") == "pub"
    assert db.relevant_links(conn, "pub") == 3
    st = db.get_state(conn, "pre")
    assert st["status"] == "duplicate" and st["duplicate_of"] == "pub"
    assert conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 4          # raw untouched
    assert conn.execute("SELECT COUNT(*) FROM canon_edges").fetchone()[0] == 3     # r3 counted once
    p = db.get_paper(conn, "pub")
    assert p["abstract"] == "We present VIMz…" and p["citation_count"] == 9 and p["doi"].startswith("10.56553")
    # a citation found later to the merged-away version counts toward the kept one
    add(conn, "r4", "Another related paper", "relevant", authors=["Q"])
    db.add_edge(conn, "r4", "pre")
    assert db.relevant_links(conn, "pub") == 4


def test_graph_shows_one_node(conn):
    vimz(conn)
    db.merge(conn, "pub", "pre")
    g = build_graph(conn)
    ids = {n["id"] for n in g["nodes"]}
    assert "pub" in ids and "pre" not in ids
    assert next(n for n in g["nodes"] if n["id"] == "pub")["cited_by_relevant"] == 3


def test_stronger_verdict_wins(conn):
    add(conn, "k", "Some Long Paper Title About Things", "pending", doi="10.1/k")
    add(conn, "d", "Some Long Paper Title About Things v2", "pending", venue="arXiv")
    db.judge(conn, "d", "relevant", judge_name="llm:x", reason="on topic")
    db.merge(conn, "k", "d")
    assert db.get_state(conn, "k")["status"] == "relevant"
    # a human 'irrelevant' beats an LLM 'relevant'
    add(conn, "h", "Third Version Of The Long Paper Title", "pending")
    db.judge(conn, "h", "irrelevant")
    db.merge(conn, "k", "h")
    assert db.get_state(conn, "k")["status"] == "irrelevant"
    # chains are flattened: anything merged into 'h' points at 'k' (h is itself merged)
    assert db.canonical(conn, "h") == "k" and db.canonical(conn, "d") == "k"
    # a seed always wins
    add(conn, "s", "Seed version", "seed")
    db.merge(conn, "k", "s")
    assert db.get_state(conn, "k")["status"] == "seed"


def test_merging_into_a_merged_paper_follows_the_chain(conn):
    add(conn, "a", "A", "relevant")
    add(conn, "b", "B", "pending")
    add(conn, "c", "C", "pending")
    db.merge(conn, "a", "b")
    assert db.merge(conn, "b", "c") == "a"
    assert db.canonical(conn, "c") == "a"


def test_preferred_keeps_seed_then_published(conn):
    vimz(conn)
    keep, dup = dedup.preferred(db.get_paper(conn, "pre"), db.get_paper(conn, "pub"))
    assert keep["id"] == "pub"
    add(conn, "j", "Journal version", "pending", doi="10.1/j", venue="Journal of Things", year=2023)
    add(conn, "x", "arXiv version", "relevant", venue="arXiv.org", year=2024)
    keep, dup = dedup.preferred(db.get_paper(conn, "x"), db.get_paper(conn, "j"))
    assert keep["id"] == "j"


def test_confirmed_duplicates_become_merges(conn):
    add(conn, "a", "Title One", "relevant", doi="10.1/X")
    add(conn, "b", "Completely different", "pending", doi="10.1/x", authors=[])
    add(conn, "c", "Citer", "relevant", authors=["Z"])
    db.add_edge(conn, "c", "b")
    conn.commit()
    assert dedup.sweep(conn) == 1
    assert tuple(conn.execute("SELECT keep_id, reason FROM merges WHERE dup_id='b'").fetchone()) == ("a", "confirmed")
    assert db.relevant_links(conn, "a") == 1


def test_find_suspects_includes_decided_pairs(conn):
    vimz(conn)
    pairs = dedup.find_suspects(conn)
    assert {tuple(sorted((a["id"], b["id"]))) for a, b in pairs} == {("pre", "pub")}
    db.mark_not_duplicates(conn, "pub", "pre")
    assert dedup.find_suspects(conn) == []


def test_duplicates_command(tmp_path):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    vimz(conn)
    r = runner.invoke(app, ["duplicates", "--db", path], input="l\n")
    assert "← suggested" in r.output and "Keep [1] / keep [2]" in r.output
    assert db.get_state(conn, "pre")["status"] == "relevant"
    r = runner.invoke(app, ["duplicates", "--db", path], input="\n")   # Enter = keep 1
    assert "Merged 1 pair" in r.output and db.canonical(conn, "pre") == "pub"
    assert "No suspected duplicates" in runner.invoke(app, ["duplicates", "--db", path]).output


def test_duplicates_command_swap_and_reject(tmp_path):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    vimz(conn)
    runner.invoke(app, ["duplicates", "--db", path], input="x\n2\n")  # invalid answer, then keep 2
    assert db.canonical(conn, "pub") == "pre" and db.get_state(conn, "pre")["status"] == "seed"
    path2 = str(tmp_path / "q.db")
    conn2 = db.connect(path2)
    vimz(conn2)
    runner.invoke(app, ["duplicates", "--db", path2], input="n\n")
    assert db.is_not_duplicate(conn2, "pub", "pre") and db.canonical(conn2, "pre") == "pre"


def test_review_d_key_merges(conn):
    from citecrawl.review.tui import ReviewApp
    add(conn, "orig", "VIMz: Private Proofs of Image Manipulation using Folding-based zkSNARKs", "relevant",
        doi="10.1/v", venue="PoPETs")
    add(conn, "cand", "VIMz: Verifiable Image Manipulation using Folding-based zkSNARKs", "pending",
        year=2024, venue="IACR Cryptology ePrint Archive")
    add(conn, "other", "Unrelated pending paper", "pending", authors=["Q"])
    conn.commit()
    dedup.sweep(conn)
    assert db.get_state(conn, "cand")["possible_duplicate_of"] == "orig"

    async def run():
        app = ReviewApp(conn)
        async with app.run_test() as pilot:
            while app.current["id"] != "cand":
                await pilot.press("right")
            await pilot.press("d")
            assert app.current is not None and app.current["id"] == "other"
            await pilot.press("d")       # not flagged: no-op
            assert app.current["id"] == "other"
            await pilot.press("q")

    asyncio.run(run())
    assert db.canonical(conn, "cand") == "orig" and db.get_state(conn, "orig")["status"] == "relevant"


def test_existing_duplicate_rows_adopted_as_merges(tmp_path):
    path = tmp_path / "p.db"
    conn = db.connect(path)
    add(conn, "a", "A", "relevant")
    add(conn, "b", "B", "pending")
    conn.execute("UPDATE paper_state SET status='duplicate', duplicate_of='a' WHERE paper_id='b'")
    conn.execute("DROP TABLE merges")
    conn.execute("PRAGMA user_version = 1")  # force the schema step on next open
    conn.commit()
    conn.close()
    conn = db.connect(path)
    assert db.canonical(conn, "b") == "a"


def test_find_suspects_skips_irrelevant_by_default(conn):
    add(conn, "x", "LegoSNARK: Modular Design and Composition of Succinct Zero Knowledge Proofs", "irrelevant",
        venue="CCS", doi="10.1/lego")
    add(conn, "y", "LegoSNARK: Modular Design and Composition of Succinct Zero-Knowledge Proofs", "irrelevant",
        venue="IACR Cryptology ePrint Archive")
    assert dedup.find_suspects(conn) == []
    assert len(dedup.find_suspects(conn, include_irrelevant=True)) == 1
