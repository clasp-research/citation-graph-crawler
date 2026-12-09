"""IACR Cryptology ePrint Archive title listing.

ePrint has no title-search API, but /complete/compact lists every paper's id,
title and authors on one page (~7 MB, ~1 s). We store it in the project
database and match mangled reference strings against it locally. Only
metadata is used (CC-0 per eprint.iacr.org/robots.txt); never PDFs.
"""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import datetime, timezone

import httpx

from .. import db
from ..title_match import key

LISTING_URL = "https://eprint.iacr.org/complete/compact"
MAX_AGE_DAYS = 7
ENTRY = re.compile(
    r'<a href="/(\d{4}/\d+)">[^<]*</a></div>\s*'
    r'<div class="ms-5 mb-1"><strong>(.*?)</strong>(?:<br>\s*<em>(.*?)</em>)?',
    re.S,
)


def parse_listing(page: str) -> list[tuple[str, str, str]]:
    """(eprint_id, title, authors) for every paper on the listing page."""
    out = []
    for eid, title, authors in ENTRY.findall(page):
        title = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
        if title:
            out.append((eid, title, html.unescape(authors or "").strip()))
    return out


def refresh(conn: sqlite3.Connection, client: httpx.Client | None = None) -> int:
    """Download the listing and replace the stored copy. Returns the paper count."""
    client = client or httpx.Client(headers={"User-Agent": "citecrawl/0.1"}, timeout=120)
    r = client.get(LISTING_URL)
    r.raise_for_status()
    entries = parse_listing(r.text)
    if len(entries) < 1000:  # page layout changed? keep the old copy rather than wipe it
        raise RuntimeError(f"ePrint listing parsed only {len(entries)} papers; not replacing stored copy")
    with conn:
        conn.execute("DELETE FROM eprint_titles")
        conn.executemany(
            "INSERT OR REPLACE INTO eprint_titles (eprint_id, title, authors, title_key) VALUES (?,?,?,?)",
            [(eid, t, a, key(t)) for eid, t, a in entries],
        )
    db.set_setting(conn, "eprint_fetched_at", db.now())
    return len(entries)


def age_days(conn: sqlite3.Connection) -> float | None:
    ts = db.get_setting(conn, "eprint_fetched_at")
    if not ts:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 86400


def is_stale(conn: sqlite3.Connection) -> bool:
    age = age_days(conn)
    return age is None or age > MAX_AGE_DAYS


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM eprint_titles").fetchone()[0]


class EprintIndex:
    """Local title lookup: exact match on the spacing/case/punctuation-insensitive
    key, then a fuzzy match among titles sharing the key's first 12 characters."""

    def __init__(self, conn: sqlite3.Connection):
        self.by_key: dict[str, sqlite3.Row] = {}
        self.buckets: dict[str, list[sqlite3.Row]] = {}
        for row in conn.execute("SELECT eprint_id, title, authors, title_key FROM eprint_titles"):
            self.by_key[row["title_key"]] = row
            self.buckets.setdefault(row["title_key"][:12], []).append(row)

    def __len__(self) -> int:
        return len(self.by_key)

    def entry(self, raw: str) -> sqlite3.Row | None:
        """The listing row (eprint_id, title, authors) a reference string matches."""
        from difflib import SequenceMatcher

        from ..title_match import ACCEPT_RATIO, strip_prefix
        k = key(strip_prefix(raw))
        if len(k) < 15:
            return None
        if k in self.by_key:
            return self.by_key[k]
        best, best_ratio = None, ACCEPT_RATIO
        for row in self.buckets.get(k[:12], ()):
            r = SequenceMatcher(None, k, row["title_key"]).ratio()
            if r >= best_ratio:
                best, best_ratio = row, r
        return best

    def lookup(self, raw: str) -> str | None:
        row = self.entry(raw)
        return row["title"] if row else None


# ------------------------------------------------------------------ stubs for papers S2 lacks

STUB_PREFIX = "eprint:"
VENUE = "IACR Cryptology ePrint Archive"


def is_stub(paper_id: str) -> bool:
    return paper_id.startswith(STUB_PREFIX)


def split_authors(authors: str | None) -> list[str]:
    """'A, B, and C' / 'A and B' -> ['A', 'B', 'C']"""
    if not authors:
        return []
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", authors)
    return [p.strip() for p in parts if p.strip()]


def stub_paper(eprint_id: str, title: str, authors: str | None):
    """A paper record for an ePrint paper Semantic Scholar doesn't have. It can be
    reviewed and exported, but not crawled (its references/citations come from S2)."""
    from ..models import Paper
    return Paper(id=STUB_PREFIX + eprint_id, title=title, authors=split_authors(authors),
                 year=int(eprint_id.split("/")[0]), venue=VENUE,
                 url=f"https://eprint.iacr.org/{eprint_id}")


def stub_for_id(conn: sqlite3.Connection, eprint_id: str):
    row = conn.execute("SELECT title, authors FROM eprint_titles WHERE eprint_id = ?", (eprint_id,)).fetchone()
    return stub_paper(eprint_id, row["title"], row["authors"]) if row else None


# ------------------------------------------------------------------ ePrint ids as seeds

EPRINT_ID = re.compile(
    r"^\s*(?:eprint:\s*|(?:https?://)?eprint\.iacr\.org/)?((?:19|20)\d{2})/(\d{1,5})(?:\.pdf)?/?\s*$", re.I)


def parse_eprint_id(identifier: str) -> str | None:
    """'2021/370', 'eprint:2021/370' or an eprint.iacr.org URL -> '2021/370'."""
    m = EPRINT_ID.match(identifier)
    return f"{m.group(1)}/{int(m.group(2)):03d}" if m else None


def title_for(conn: sqlite3.Connection, eprint_id: str) -> str | None:
    row = conn.execute("SELECT title FROM eprint_titles WHERE eprint_id = ?", (eprint_id,)).fetchone()
    return row["title"] if row else None


def resolve_ids(conn: sqlite3.Connection, s2, eprint_ids: list[str]):
    """ePrint ids -> S2 papers via their titles: one batched S2 title search for
    all of them, one-by-one lookups for any it misses. Returns {eprint_id: Paper | None}."""
    from ..title_match import match_titles
    from .semantic_scholar import S2Error

    titles = {eid: title_for(conn, eid) for eid in eprint_ids}
    known = {t: t for t in titles.values() if t}
    found = match_titles(list(known), known.get, s2.bulk_search, s2.search_title,
                         is_retryable_error=lambda e: isinstance(e, S2Error))
    return {eid: (found.get(t) if t else None) for eid, t in titles.items()}
