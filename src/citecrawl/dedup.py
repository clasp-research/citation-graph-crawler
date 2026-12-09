"""Detect papers that Semantic Scholar stores as separate records but are the
same work (typically a preprint and its published version, often retitled).

Compared against already-decided papers (seed, relevant, irrelevant):
- confirmed (same DOI or arXiv id): status 'duplicate', never shown for review.
- possible (similar title + shared authors, or identical title): stays in the
  review queue with `possible_duplicate_of` set so the UI can warn.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from typing import Iterable

from . import db

DECIDED = ("seed", "relevant", "irrelevant")
OPEN = ("pending", "deferred")

TITLE_JACCARD = 0.5     # min overlap of significant title words
AUTHOR_OVERLAP = 0.5    # min fraction of the shorter author list shared
MAX_YEAR_GAP = 2


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def title_tokens(title: str | None) -> frozenset[str]:
    return frozenset(t for t in _norm(title or "").split() if len(t) >= 3)


def surnames(authors_json: str | None) -> frozenset[str]:
    names = json.loads(authors_json) if authors_json else []
    return frozenset(_norm(n).split()[-1] for n in names if _norm(n))


def match(a: sqlite3.Row, b: sqlite3.Row) -> str | None:
    """'confirmed' (same DOI/arXiv id), 'possible' (heuristic), or None."""
    if a["id"] == b["id"]:
        return None
    for col in ("doi", "arxiv_id"):
        if a[col] and b[col] and a[col].lower() == b[col].lower():
            return "confirmed"
    if a["year"] and b["year"] and abs(a["year"] - b["year"]) > MAX_YEAR_GAP:
        return None
    if _norm(a["title"] or "") and _norm(a["title"] or "") == _norm(b["title"] or ""):
        return "possible"
    ta, tb = title_tokens(a["title"]), title_tokens(b["title"])
    if min(len(ta), len(tb)) < 3 or len(ta & tb) / len(ta | tb) < TITLE_JACCARD:
        return None
    sa, sb = surnames(a["authors_json"]), surnames(b["authors_json"])
    if not sa or not sb:
        return None
    return "possible" if len(sa & sb) / min(len(sa), len(sb)) >= AUTHOR_OVERLAP else None


def _rows(conn, statuses: Iterable[str]) -> list[sqlite3.Row]:
    statuses = tuple(statuses)
    return conn.execute(
        f"SELECT p.*, s.status, s.depth, s.possible_duplicate_of FROM papers p JOIN paper_state s ON s.paper_id = p.id "
        f"WHERE s.status IN ({','.join('?' * len(statuses))})",
        statuses,
    ).fetchall()


def sweep(conn: sqlite3.Connection, decided_ids: Iterable[str] | None = None) -> int:
    """Mark open papers that duplicate a decided paper. Limit the decided side to
    `decided_ids` if given (cheap path after a single judgment). Returns count marked."""
    if decided_ids is None:
        decided = _rows(conn, DECIDED)
    else:
        ids = list(decided_ids)
        decided = [r for r in _rows(conn, DECIDED) if r["id"] in set(ids)]
    if not decided:
        return 0

    # Inverted index on title tokens so we only compare plausible pairs.
    index: dict[str, list[int]] = defaultdict(list)
    ext: dict[tuple[str, str], int] = {}
    for i, d in enumerate(decided):
        for t in title_tokens(d["title"]):
            index[t].append(i)
        for col in ("doi", "arxiv_id"):
            if d[col]:
                ext[(col, d[col].lower())] = i

    _demote_unconfirmed(conn)
    marked = 0
    for cand in _rows(conn, OPEN):
        hits: Counter[int] = Counter()
        for col in ("doi", "arxiv_id"):
            if cand[col] and (col, cand[col].lower()) in ext:
                hits[ext[(col, cand[col].lower())]] += 1000
        for t in title_tokens(cand["title"]):
            for i in index.get(t, ()):
                hits[i] += 1
        possible = None
        for i, _ in hits.most_common(5):
            canon = decided[i]
            kind = match(cand, canon)
            if kind == "confirmed":
                keep, dup = preferred(cand, canon)
                db.merge(conn, keep["id"], dup["id"], reason="confirmed")
                marked += 1
                possible = None
                break
            if kind == "possible" and possible is None and not db.is_not_duplicate(conn, cand["id"], canon["id"]):
                possible = canon["id"]
        if possible and cand["possible_duplicate_of"] is None:
            conn.execute("UPDATE paper_state SET possible_duplicate_of = ? WHERE paper_id = ?",
                         (possible, cand["id"]))
    conn.commit()
    return marked


def _demote_unconfirmed(conn: sqlite3.Connection) -> None:
    """Older versions hid heuristic matches; put those back in the review queue
    with a warning instead."""
    rows = conn.execute(
        "SELECT s.paper_id, s.duplicate_of FROM paper_state s WHERE s.status = 'duplicate' "
        "AND NOT EXISTS (SELECT 1 FROM merges m WHERE m.dup_id = s.paper_id AND m.reason = 'human')"
    ).fetchall()
    changed = False
    for r in rows:
        a = conn.execute("SELECT * FROM papers WHERE id = ?", (r["paper_id"],)).fetchone()
        b = conn.execute("SELECT * FROM papers WHERE id = ?", (r["duplicate_of"],)).fetchone()
        if a is None or b is None or match(a, b) != "confirmed":
            conn.execute(
                "UPDATE paper_state SET status = 'pending', possible_duplicate_of = duplicate_of, "
                "duplicate_of = NULL WHERE paper_id = ?",
                (r["paper_id"],),
            )
            conn.execute("DELETE FROM merges WHERE dup_id = ?", (r["paper_id"],))
            changed = True
    if changed:
        db.rebuild_canon_edges(conn)


# ------------------------------------------------------------------ choosing / finding duplicates

PREPRINT_VENUES = re.compile(r"arxiv|corr|eprint|preprint|biorxiv|medrxiv|ssrn", re.I)


def preferred(a: sqlite3.Row, b: sqlite3.Row) -> tuple[sqlite3.Row, sqlite3.Row]:
    """(keep, dup): keep the seed if there is one, else the published version over
    a preprint, else the newer one, else the more cited, else the one already decided."""
    def key(r):
        venue = r["venue"] or ""
        published = bool(r["doi"]) and not PREPRINT_VENUES.search(venue) and not r["id"].startswith("eprint:")
        return (r["status"] == "seed", published, r["year"] or 0, r["citation_count"] or 0,
                db.STRENGTH.get(r["status"], 0), r["id"])
    return (a, b) if key(a) >= key(b) else (b, a)


SUSPECT_STATUSES = ("seed", "relevant", "unsure", "pending")


def find_suspects(conn: sqlite3.Connection, include_irrelevant: bool = False) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """Likely-duplicate pairs that haven't been merged or ruled out, among seed,
    relevant, pending and unsure papers (plus irrelevant ones if asked), most
    important first."""
    rows = _rows(conn, SUSPECT_STATUSES + (("irrelevant",) if include_irrelevant else ()))
    by_id = {r["id"]: r for r in rows}
    index: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        for t in title_tokens(r["title"]):
            index[t].append(i)
    pairs: dict[tuple[str, str], tuple] = {}
    for i, r in enumerate(rows):
        hits: Counter[int] = Counter()
        for t in title_tokens(r["title"]):
            for j in index.get(t, ()):
                if j > i:
                    hits[j] += 1
        for j, _ in hits.most_common(5):
            other = rows[j]
            if match(r, other) and not db.is_not_duplicate(conn, r["id"], other["id"]):
                pairs[tuple(sorted((r["id"], other["id"])))] = (r, other)
    # flagged possibles too (e.g. against papers outside SUSPECT_STATUSES)
    for r in rows:
        other_id = r["possible_duplicate_of"]
        if other_id and other_id in by_id and not db.is_not_duplicate(conn, r["id"], other_id):
            pairs.setdefault(tuple(sorted((r["id"], other_id))), (r, by_id[other_id]))
    rank = {"seed": 0, "relevant": 1, "unsure": 2, "pending": 3, "irrelevant": 4}
    return sorted(pairs.values(), key=lambda p: (min(rank[p[0]["status"]], rank[p[1]["status"]]),
                                                 p[0]["title"] or ""))
