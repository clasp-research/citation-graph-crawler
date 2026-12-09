import sqlite3
import time

from citecrawl import crawler, db

from .conftest import FakeSource


def test_opening_project_doesnt_need_write_lock(tmp_path):
    path = tmp_path / "p.db"
    writer = db.connect(path)
    src = FakeSource({"s": ["a"]})
    crawler.add_seed(writer, src, "s")
    crawler.crawl(writer, src)
    writer.execute("UPDATE paper_state SET depth = depth WHERE 1")  # open, uncommitted write txn
    assert writer.in_transaction

    start = time.monotonic()
    reader = sqlite3.connect(str(path), timeout=0.5)  # would fail fast if a write were needed
    reader.close()
    conn = db.connect(path)
    assert [r["id"] for r in db.review_queue(conn, limit=5)] == ["a"]
    assert time.monotonic() - start < 5
    writer.rollback()


def test_crawler_holds_no_transaction_during_network_calls(conn):
    class WatchingSource(FakeSource):
        def _check(self):
            assert not conn.in_transaction, "write lock held during a network call"

        def references(self, pid):
            self._check()
            return super().references(pid)

        def citations(self, pid):
            self._check()
            return super().citations(pid)

    src = WatchingSource({"s": ["a", "b"], "c": ["s"], "a": ["d"]})
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    db.judge(conn, "a", "relevant")
    crawler.crawl(conn, src)
    assert src.expanded() == {"s", "a"}
