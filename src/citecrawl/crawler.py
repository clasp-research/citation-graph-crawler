"""Expansion logic: seed papers, then fetch neighbours of seed/relevant papers."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from . import db
from .models import Paper
from .sources.base import CitationSource


@dataclass
class ExpandResult:
    paper_id: str
    references: int = 0
    citations: int = 0
    new_pending: int = 0
    deferred: int = 0


@dataclass
class CrawlResult:
    expanded: list[ExpandResult] = field(default_factory=list)

    @property
    def new_pending(self) -> int:
        return sum(e.new_pending for e in self.expanded)

    @property
    def deferred(self) -> int:
        return sum(e.deferred for e in self.expanded)


def add_seed(conn: sqlite3.Connection, source: CitationSource, identifier: str) -> Paper | None:
    return _store_seed(conn, source.resolve(identifier))


def add_seeds(conn: sqlite3.Connection, source: CitationSource,
              identifiers: list[str]) -> list[Paper | None]:
    """Resolve and store several seeds, batching lookups when the source supports it."""
    if hasattr(source, "resolve_many"):
        papers = source.resolve_many(identifiers)
    else:
        papers = [source.resolve(i) for i in identifiers]
    return [_store_seed(conn, p) for p in papers]


def _store_seed(conn: sqlite3.Connection, paper: Paper | None) -> Paper | None:
    if paper is None:
        return None
    db.upsert_paper(conn, paper)
    if db.get_state(conn, paper.id) is None:
        db.insert_state(conn, paper.id, "seed", 0, None)
    else:
        db.set_status(conn, paper.id, "seed")
        conn.execute("UPDATE paper_state SET depth = 0 WHERE paper_id = ?", (paper.id,))
    conn.commit()
    return paper


def _record_neighbour(conn, paper: Paper, parent_id: str, depth: int, status: str) -> bool:
    """Store a newly found neighbour. Returns True if it became newly pending."""
    db.upsert_paper(conn, paper)
    state = db.get_state(conn, paper.id)
    if state is None:
        db.insert_state(conn, paper.id, status, depth, parent_id)
        return status == "pending"
    db.lower_depth(conn, paper.id, depth)
    if state["status"] == "deferred" and status == "pending":
        # Previously cut by a citation cap, now reached through an uncapped path.
        db.set_status(conn, paper.id, "pending")
        return True
    return False


def expand(conn: sqlite3.Connection, source: CitationSource, paper_id: str,
           max_citations: int | None = None) -> ExpandResult:
    state = db.get_state(conn, paper_id)
    depth = state["depth"] + 1
    res = ExpandResult(paper_id)

    for ref in source.references(paper_id):
        res.references += 1
        db.add_edge(conn, paper_id, ref.id)
        res.new_pending += _record_neighbour(conn, ref, paper_id, depth, "pending")

    citers = list(source.citations(paper_id))
    res.citations = len(citers)
    for c in citers:
        db.upsert_paper(conn, c)
        db.add_edge(conn, c.id, paper_id)

    keep = {c.id for c in citers}
    if max_citations is not None and len(citers) > max_citations:
        # Edges are already stored, so relevant_links reflects all known links.
        ranked = sorted(
            citers,
            key=lambda c: (db.relevant_links(conn, c.id), c.citation_count or 0),
            reverse=True,
        )
        keep = {c.id for c in ranked[:max_citations]}

    for c in citers:
        status = "pending" if c.id in keep else "deferred"
        is_new = db.get_state(conn, c.id) is None
        res.new_pending += _record_neighbour(conn, c, paper_id, depth, status)
        res.deferred += is_new and status == "deferred"

    db.mark_expanded(conn, paper_id)
    conn.commit()
    return res


def crawl(conn: sqlite3.Connection, source: CitationSource, max_depth: int | None = None,
          max_citations: int | None = None,
          on_progress: Callable[[int, int, sqlite3.Row], None] | None = None) -> CrawlResult:
    """Expand every seed/relevant paper that hasn't been expanded yet (one round)."""
    result = CrawlResult()
    todo = db.to_expand(conn, max_depth)
    for i, row in enumerate(todo):
        if on_progress:
            on_progress(i, len(todo), row)
        result.expanded.append(expand(conn, source, row["paper_id"], max_citations))
    return result


def promote_deferred(conn: sqlite3.Connection) -> int:
    cur = conn.execute("UPDATE paper_state SET status = 'pending' WHERE status = 'deferred'")
    conn.commit()
    return cur.rowcount
