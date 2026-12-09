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
    refs_elided: bool = False   # publisher withheld S2's reference list
    refs_unresolved: int = 0    # S2-listed references with no S2 record
    refs_recovered: int = 0     # extra references found via the fallback
    refs_title_matched: int = 0 # unresolved references matched to S2 by title
    refs_eprint_stubs: int = 0  # ePrint references S2 lacks, stored as stubs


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
        if is_uncrawlable(paper.id):
            db.mark_expanded(conn, paper.id)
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
        if is_uncrawlable(paper.id):
            db.mark_expanded(conn, paper.id)  # nothing to fetch: counts as crawled
        return status == "pending"
    db.lower_depth(conn, paper.id, depth)
    if state["status"] == "deferred" and status == "pending":
        # Previously cut by a citation cap, now reached through an uncapped path.
        db.set_status(conn, paper.id, "pending")
        return True
    return False


RefFallback = Callable[[sqlite3.Row], "list[Paper] | None"]


TitleMatcher = Callable[[list[str]], "dict[str, Paper]"]


def _references(conn, source, paper_id: str, res: ExpandResult,
                ref_fallback: RefFallback | None,
                title_matcher: TitleMatcher | None = None) -> list[Paper]:
    """S2's references, topped up from the fallback when S2's list is withheld or
    has entries it couldn't match to a paper."""
    if hasattr(source, "reference_report"):
        report = source.reference_report(paper_id)
        refs = list(report.papers)
        unresolved_titles = list(report.unresolved_titles)
        res.refs_elided, res.refs_unresolved = report.elided, report.unresolved
        needs_fallback = report.elided or report.unresolved > 0 or report.listed == 0
    else:
        refs = list(source.references(paper_id))
        unresolved_titles = []
        needs_fallback = False
    if needs_fallback and ref_fallback is not None:
        extra = ref_fallback(db.get_paper(conn, paper_id)) or []
        known = {r.id for r in refs}
        added = [p for p in extra if p.id not in known and p.id != paper_id]
        res.refs_recovered = len({p.id for p in added})
        refs += added
    if title_matcher is not None and unresolved_titles:
        from .title_match import same_title
        # Don't spend requests on strings the fallback already recovered.
        pending = [t for t in unresolved_titles
                   if not any(same_title(t, r.title) for r in refs)]
        if pending:
            known = {r.id for r in refs}
            matched = {p.id: p for p in title_matcher(pending).values()
                       if p.id not in known and p.id != paper_id}
            res.refs_title_matched = sum(not is_uncrawlable(i) for i in matched)
            res.refs_eprint_stubs = sum(is_uncrawlable(i) for i in matched)
            refs += matched.values()
    return refs


def expand(conn: sqlite3.Connection, source: CitationSource, paper_id: str,
           max_citations: int | None = None,
           ref_fallback: RefFallback | None = None,
           title_matcher: TitleMatcher | None = None) -> ExpandResult:
    state = db.get_state(conn, paper_id)
    depth = state["depth"] + 1
    res = ExpandResult(paper_id)

    # Network first, then all writes in one short transaction, so the write lock
    # is never held during API calls or rate-limit waits (other processes, like
    # `review`, need it too).
    refs = _references(conn, source, paper_id, res, ref_fallback, title_matcher)
    citers = list(source.citations(paper_id))

    for ref in refs:
        res.references += 1
        db.add_edge(conn, paper_id, ref.id)
        res.new_pending += _record_neighbour(conn, ref, paper_id, depth, "pending")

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
          on_progress: Callable[[int, int, sqlite3.Row], None] | None = None,
          ref_fallback: RefFallback | None = None, refetch: bool = False,
          on_expanded: Callable[[ExpandResult], None] | None = None,
          title_matcher: TitleMatcher | None = None) -> CrawlResult:
    """Expand every seed/relevant paper that hasn't been expanded yet (one round).
    With refetch=True, also re-expand ones already done (S2 responses are cached,
    so this mainly re-runs the reference fallback)."""
    result = CrawlResult()
    todo = db.to_expand(conn, max_depth, include_expanded=refetch)
    for i, row in enumerate(todo):
        if on_progress:
            on_progress(i, len(todo), row)
        e = expand(conn, source, row["paper_id"], max_citations, ref_fallback, title_matcher)
        result.expanded.append(e)
        if on_expanded:
            on_expanded(e)
    return result


def make_ref_fallback(s2, openalex) -> RefFallback:
    """OpenAlex reference DOIs -> S2 papers via one batch request per 500."""
    def fallback(row) -> list[Paper] | None:
        dois = openalex.reference_dois(row["doi"], row["arxiv_id"])
        if not dois:
            return None
        return [p for p in s2.get_papers([f"DOI:{d}" for d in dois]) if p is not None]
    return fallback


def is_uncrawlable(paper_id: str) -> bool:
    from .sources.eprint import is_stub
    return is_stub(paper_id)


def make_title_matcher(s2, eprint_index) -> TitleMatcher:
    """ePrint-matched references -> S2 papers; ones S2 doesn't have become
    ePrint stub records (reviewable, not crawlable)."""
    from .sources.eprint import stub_paper
    from .sources.semantic_scholar import S2Error
    from .title_match import match_titles

    def matcher(titles: list[str]):
        found = match_titles(titles, eprint_index.lookup, s2.bulk_search, s2.search_title,
                             is_retryable_error=lambda e: isinstance(e, S2Error))
        for raw in titles:
            if raw not in found and (row := eprint_index.entry(raw)) is not None:
                found[raw] = stub_paper(row["eprint_id"], row["title"], row["authors"])
        return found
    return matcher


def promote_deferred(conn: sqlite3.Connection) -> int:
    cur = conn.execute("UPDATE paper_state SET status = 'pending' WHERE status = 'deferred'")
    conn.commit()
    return cur.rowcount
