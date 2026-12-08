import asyncio

from citecrawl import crawler, db
from citecrawl.review.tui import ReviewApp

from .conftest import FakeSource


def test_review_keys_label_skip_undo(conn):
    src = FakeSource({"s": ["a", "b"], "c": ["s"]}, citation_counts={"a": 3, "b": 2, "c": 1})
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)

    async def run():
        app = ReviewApp(conn)
        async with app.run_test() as pilot:
            assert app.current["id"] == "a"
            await pilot.press("up")
            assert app.current["id"] == "b"
            await pilot.press("right")
            assert app.current["id"] == "c"
            await pilot.press("down")
            # queue exhausted -> cycles back to skipped b
            assert app.current["id"] == "b"
            await pilot.press("left")
            assert app.current["id"] == "c"
            await pilot.click("#relevant")
            assert app.current["id"] == "b"
            await pilot.press("q")

    asyncio.run(run())
    st = {r["paper_id"]: r["status"] for r in conn.execute("SELECT * FROM paper_state")}
    assert st == {"s": "seed", "a": "relevant", "b": "pending", "c": "relevant"}
