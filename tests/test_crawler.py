from citecrawl import crawler, db

from .conftest import FakeSource

# s cites a, b; c cites s; a cites d; d cites e; b cites a
GRAPH = {"s": ["a", "b"], "c": ["s"], "a": ["d"], "d": ["e"], "b": ["a"]}


def statuses(conn):
    return {r["paper_id"]: r["status"] for r in conn.execute("SELECT * FROM paper_state")}


def test_first_round_finds_refs_and_citers(conn):
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    res = crawler.crawl(conn, src)
    assert res.new_pending == 3
    assert statuses(conn) == {"s": "seed", "a": "pending", "b": "pending", "c": "pending"}
    assert db.get_state(conn, "a")["depth"] == 1


def test_only_relevant_papers_expand_and_loop_terminates(conn):
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    db.judge(conn, "a", "relevant")
    db.judge(conn, "b", "irrelevant")
    db.judge(conn, "c", "irrelevant")
    res = crawler.crawl(conn, src)
    assert src.expanded() == {"s", "a"}
    # a's neighbours: d (new) plus s and b (already known, not re-queued)
    assert res.new_pending == 1
    assert statuses(conn)["b"] == "irrelevant"
    # edge b->a was saved even though b was already known
    assert conn.execute("SELECT 1 FROM edges WHERE citing_id='b' AND cited_id='a'").fetchone()
    db.judge(conn, "d", "irrelevant")
    assert crawler.crawl(conn, src).expanded == []
    assert db.status_counts(conn)["pending"] == 0


def test_max_depth(conn):
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src, max_depth=1)
    db.judge(conn, "a", "relevant")
    crawler.crawl(conn, src, max_depth=1)
    assert src.expanded() == {"s"}


def test_max_citations_defers_and_ranks(conn):
    graph = {f"c{i}": ["s"] for i in range(5)}
    graph["r"] = ["c3"]
    src = FakeSource(graph, citation_counts={"c0": 100, "c1": 50, "c2": 10, "c3": 0, "c4": 1})
    crawler.add_seed(conn, src, "s")
    crawler.add_seed(conn, src, "r")
    # expand r first so edge r->c3 exists and c3 ranks top despite 0 citations
    crawler.expand(conn, src, "r")
    res = crawler.expand(conn, src, "s", max_citations=2)
    st = statuses(conn)
    assert st["c3"] == "pending"  # was found uncapped via r
    assert res.deferred == 3
    assert [p for p in ("c0", "c1", "c2", "c4") if st[p] == "pending"] == ["c0"]
    assert crawler.promote_deferred(conn) == 3
