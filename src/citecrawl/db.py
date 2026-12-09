"""SQLite storage: schema and query helpers.

All state lives in one SQLite file per project. WAL mode lets the crawler and
review UI have the database open at the same time.
"""
from __future__ import annotations

import json
import zlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .models import Paper

# 'unsure' is reserved for automated judges (routed to a human); the review UI
# itself only records relevant / irrelevant.
STATUSES = ("seed", "pending", "relevant", "irrelevant", "unsure", "deferred", "duplicate")
LABELS = ("relevant", "irrelevant", "unsure")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS papers (
    id TEXT PRIMARY KEY,
    doi TEXT, arxiv_id TEXT, dblp_key TEXT,
    title TEXT, abstract TEXT, year INTEGER, venue TEXT,
    authors_json TEXT, url TEXT, citation_count INTEGER,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS edges (
    citing_id TEXT NOT NULL,
    cited_id TEXT NOT NULL,
    PRIMARY KEY (citing_id, cited_id)
);
CREATE INDEX IF NOT EXISTS edges_cited ON edges(cited_id);

-- Merges: dup_id is the same work as keep_id (chains are always flattened).
-- `edges` stays exactly as the APIs returned it; `canon_edges` is the same graph
-- with every id replaced by its merged-into id, and is what all counting reads.
CREATE TABLE IF NOT EXISTS merges (
    dup_id TEXT PRIMARY KEY,
    keep_id TEXT NOT NULL,
    reason TEXT,                   -- 'confirmed' (same DOI/arXiv id) or 'human'
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS merges_keep ON merges(keep_id);

CREATE TABLE IF NOT EXISTS canon_edges (
    citing_id TEXT NOT NULL,
    cited_id TEXT NOT NULL,
    PRIMARY KEY (citing_id, cited_id)
);
CREATE INDEX IF NOT EXISTS canon_edges_cited ON canon_edges(cited_id);

-- Pairs the user said are NOT duplicates (a < b), so `duplicates` won't ask again.
CREATE TABLE IF NOT EXISTS not_duplicates (
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    PRIMARY KEY (a, b)
);

CREATE TABLE IF NOT EXISTS judgments (
    paper_id TEXT NOT NULL,
    judge TEXT NOT NULL,
    label TEXT NOT NULL CHECK (label IN {LABELS!r}),
    reason TEXT,
    created_at TEXT NOT NULL,
    cost REAL                      -- LLM spend in dollars for this verdict (NULL for humans)
);
CREATE INDEX IF NOT EXISTS judgments_paper ON judgments(paper_id);

CREATE TABLE IF NOT EXISTS paper_state (
    paper_id TEXT PRIMARY KEY REFERENCES papers(id),
    status TEXT NOT NULL CHECK (status IN {STATUSES!r}),
    depth INTEGER NOT NULL,
    discovered_from TEXT,
    expanded_at TEXT,
    duplicate_of TEXT,             -- set when status = 'duplicate' (same DOI/arXiv id)
    possible_duplicate_of TEXT     -- heuristic match; still reviewed, with a warning
);
CREATE INDEX IF NOT EXISTS paper_state_status ON paper_state(status);

CREATE TABLE IF NOT EXISTS eprint_titles (   -- IACR ePrint listing, for --include-eprint
    eprint_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    authors TEXT,
    title_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS eprint_titles_key ON eprint_titles(title_key);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS api_cache (
    url TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
"""


# Convenience views for `citecrawl sql`. Recreated on every connect so they
# always match the current code.
VIEWS = """
DROP VIEW IF EXISTS v_papers;
CREATE VIEW v_papers AS
SELECT p.id, p.title,
       (SELECT group_concat(value, ', ') FROM json_each(p.authors_json)) AS authors,
       p.year, p.venue, p.citation_count, p.abstract, p.doi, p.arxiv_id, p.dblp_key, p.url,
       s.status, s.depth, s.discovered_from, s.expanded_at,
       s.duplicate_of, s.possible_duplicate_of
FROM papers p JOIN paper_state s ON s.paper_id = p.id;

DROP VIEW IF EXISTS v_relevant;
CREATE VIEW v_relevant AS
SELECT * FROM v_papers WHERE status IN ('seed', 'relevant');

DROP VIEW IF EXISTS v_frontier;
CREATE VIEW v_frontier AS
SELECT CASE WHEN status = 'pending' THEN 'review' ELSE 'expand' END AS todo, *
FROM v_papers
WHERE status = 'pending' OR (status IN ('seed', 'relevant') AND expanded_at IS NULL);

DROP VIEW IF EXISTS v_relevant_links;
CREATE VIEW v_relevant_links AS
SELECT p.id, p.title, p.year, s.status, COALESCE(l.n, 0) AS relevant_links
FROM papers p
JOIN paper_state s ON s.paper_id = p.id
LEFT JOIN (
    SELECT x.id, COUNT(*) AS n
    FROM (SELECT citing_id AS id, cited_id AS other FROM canon_edges
          UNION ALL
          SELECT cited_id AS id, citing_id AS other FROM canon_edges) x
    JOIN paper_state r ON r.paper_id = x.other AND r.status IN ('seed', 'relevant')
    GROUP BY x.id
) l ON l.id = p.id;
"""


SCHEMA_HASH = zlib.crc32((SCHEMA + VIEWS).encode()) & 0x7FFFFFFF


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Only touch the schema when it changed: opening a project must not need the
    # write lock, or `review` would block while `crawl`/`auto` is writing.
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_HASH:
        _migrate(conn)
        conn.executescript(SCHEMA)
        conn.executescript(VIEWS)
        conn.execute("""INSERT OR IGNORE INTO merges (dup_id, keep_id, reason, created_at)
                        SELECT paper_id, duplicate_of, 'confirmed', ? FROM paper_state
                        WHERE status = 'duplicate' AND duplicate_of IS NOT NULL""", (now(),))
        rebuild_canon_edges(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_HASH}")
        conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(paper_state)")]
    if cols and "duplicate_of" not in cols:
        # v0 -> v1: add 'duplicate' status + duplicate_of (CHECK can't be altered in place).
        conn.executescript("""
            ALTER TABLE paper_state RENAME TO paper_state_old;
            DROP INDEX IF EXISTS paper_state_status;
        """)
        conn.executescript(SCHEMA)
        conn.execute("""
            INSERT INTO paper_state (paper_id, status, depth, discovered_from, expanded_at)
            SELECT paper_id, status, depth, discovered_from, expanded_at FROM paper_state_old
        """)
        conn.execute("DROP TABLE paper_state_old")
        conn.commit()
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(paper_state)")]
    if cols and "possible_duplicate_of" not in cols:
        conn.execute("ALTER TABLE paper_state ADD COLUMN possible_duplicate_of TEXT")
        conn.commit()
    jcols = [r["name"] for r in conn.execute("PRAGMA table_info(judgments)")]
    if jcols and "cost" not in jcols:
        conn.execute("ALTER TABLE judgments ADD COLUMN cost REAL")
        conn.commit()


# ---------------------------------------------------------------- papers / edges

def upsert_paper(conn: sqlite3.Connection, p: Paper) -> None:
    """Insert or refresh a paper's metadata, never replacing known values with NULL."""
    conn.execute(
        """
        INSERT INTO papers (id, doi, arxiv_id, dblp_key, title, abstract, year, venue,
                            authors_json, url, citation_count, fetched_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            doi = COALESCE(excluded.doi, doi),
            arxiv_id = COALESCE(excluded.arxiv_id, arxiv_id),
            dblp_key = COALESCE(excluded.dblp_key, dblp_key),
            title = COALESCE(excluded.title, title),
            abstract = COALESCE(excluded.abstract, abstract),
            year = COALESCE(excluded.year, year),
            venue = COALESCE(excluded.venue, venue),
            authors_json = COALESCE(excluded.authors_json, authors_json),
            url = COALESCE(excluded.url, url),
            citation_count = COALESCE(excluded.citation_count, citation_count),
            fetched_at = excluded.fetched_at
        """,
        (p.id, p.doi, p.arxiv_id, p.dblp_key, p.title, p.abstract, p.year, p.venue,
         json.dumps(p.authors) if p.authors else None, p.url, p.citation_count, now()),
    )


def get_paper(conn: sqlite3.Connection, paper_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT p.*, s.status, s.depth, s.discovered_from, s.expanded_at, s.possible_duplicate_of "
        "FROM papers p LEFT JOIN paper_state s ON s.paper_id = p.id WHERE p.id = ?",
        (paper_id,),
    ).fetchone()


def add_edge(conn: sqlite3.Connection, citing_id: str, cited_id: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO edges (citing_id, cited_id) VALUES (?, ?)", (citing_id, cited_id)
    )
    a, b = canonical(conn, citing_id), canonical(conn, cited_id)
    if a != b:
        conn.execute("INSERT OR IGNORE INTO canon_edges (citing_id, cited_id) VALUES (?, ?)", (a, b))


def canonical(conn, paper_id: str) -> str:
    """The id a paper was merged into, or the paper itself."""
    row = conn.execute("SELECT keep_id FROM merges WHERE dup_id = ?", (paper_id,)).fetchone()
    return row[0] if row else paper_id


def rebuild_canon_edges(conn) -> None:
    conn.execute("DELETE FROM canon_edges")
    conn.execute("""
        INSERT OR IGNORE INTO canon_edges (citing_id, cited_id)
        SELECT COALESCE(m1.keep_id, e.citing_id), COALESCE(m2.keep_id, e.cited_id)
        FROM edges e
        LEFT JOIN merges m1 ON m1.dup_id = e.citing_id
        LEFT JOIN merges m2 ON m2.dup_id = e.cited_id
        WHERE COALESCE(m1.keep_id, e.citing_id) != COALESCE(m2.keep_id, e.cited_id)
    """)


# Verdict strength for merges: seed > relevant > unsure > irrelevant > pending > deferred,
# and a paper with a human verdict beats one judged only by an LLM.
STRENGTH = {"seed": 5, "relevant": 4, "unsure": 3, "irrelevant": 2, "pending": 1, "deferred": 0, "duplicate": -1}


def _verdict_key(conn, paper_id: str) -> tuple:
    status = get_state(conn, paper_id)["status"]
    human = conn.execute("SELECT 1 FROM judgments WHERE paper_id = ? AND judge = 'human' LIMIT 1",
                         (paper_id,)).fetchone() is not None
    return (status == "seed", human, STRENGTH.get(status, 0))


MERGE_FILL = ("doi", "arxiv_id", "dblp_key", "abstract", "venue", "year", "authors_json", "url")


def merge(conn, keep_id: str, dup_id: str, reason: str = "human") -> str:
    """Record that dup_id is the same work as keep_id. Returns the id kept.

    - dup becomes status 'duplicate' (hidden), anything merged into dup follows it
    - keep's empty metadata fields are filled from dup; citation_count takes the max
    - the stronger verdict of the two ends up on keep (see STRENGTH)
    - canon_edges is rebuilt, so dup's citation links count as keep's
    """
    keep_id, dup_id = canonical(conn, keep_id), canonical(conn, dup_id)
    if keep_id == dup_id:
        return keep_id
    if _verdict_key(conn, dup_id) > _verdict_key(conn, keep_id):
        dup_state = get_state(conn, dup_id)
        if dup_state["status"] == "seed":
            set_status(conn, keep_id, "seed")
            conn.execute("UPDATE paper_state SET depth = 0 WHERE paper_id = ?", (keep_id,))
        else:
            j = conn.execute(
                "SELECT judge, label, reason FROM judgments WHERE paper_id = ? "
                "ORDER BY (judge = 'human') DESC, rowid DESC LIMIT 1", (dup_id,)).fetchone()
            if j is not None:
                conn.execute(
                    "INSERT INTO judgments (paper_id, judge, label, reason, created_at) VALUES (?,?,?,?,?)",
                    (keep_id, j["judge"], j["label"], f"(merged from {dup_id}) {j['reason'] or ''}".strip(), now()))
                set_status(conn, keep_id, resolve_status(conn, keep_id))
            else:
                set_status(conn, keep_id, dup_state["status"])
    for col in MERGE_FILL:
        conn.execute(f"UPDATE papers SET {col} = COALESCE({col}, (SELECT {col} FROM papers WHERE id = ?)) "
                     "WHERE id = ?", (dup_id, keep_id))
    conn.execute("UPDATE papers SET citation_count = MAX(COALESCE(citation_count, 0), "
                 "COALESCE((SELECT citation_count FROM papers WHERE id = ?), 0)) WHERE id = ?", (dup_id, keep_id))
    conn.execute("UPDATE paper_state SET depth = MIN(depth, (SELECT depth FROM paper_state WHERE paper_id = ?)) "
                 "WHERE paper_id = ?", (dup_id, keep_id))

    conn.execute("UPDATE merges SET keep_id = ? WHERE keep_id = ?", (keep_id, dup_id))
    conn.execute("INSERT OR REPLACE INTO merges (dup_id, keep_id, reason, created_at) VALUES (?,?,?,?)",
                 (dup_id, keep_id, reason, now()))
    conn.execute("UPDATE paper_state SET status = 'duplicate', duplicate_of = ?, possible_duplicate_of = NULL "
                 "WHERE paper_id = ?", (keep_id, dup_id))
    conn.execute("UPDATE paper_state SET duplicate_of = ? WHERE duplicate_of = ?", (keep_id, dup_id))
    conn.execute("UPDATE paper_state SET possible_duplicate_of = ? WHERE possible_duplicate_of = ?", (keep_id, dup_id))
    conn.execute("UPDATE paper_state SET possible_duplicate_of = NULL WHERE paper_id = ? AND possible_duplicate_of = ?",
                 (keep_id, keep_id))
    rebuild_canon_edges(conn)
    conn.commit()
    return keep_id


def mark_not_duplicates(conn, a: str, b: str) -> None:
    a, b = sorted((a, b))
    conn.execute("INSERT OR IGNORE INTO not_duplicates (a, b) VALUES (?, ?)", (a, b))
    conn.execute("UPDATE paper_state SET possible_duplicate_of = NULL WHERE "
                 "(paper_id = ? AND possible_duplicate_of = ?) OR (paper_id = ? AND possible_duplicate_of = ?)",
                 (a, b, b, a))
    conn.commit()


def is_not_duplicate(conn, a: str, b: str) -> bool:
    a, b = sorted((a, b))
    return conn.execute("SELECT 1 FROM not_duplicates WHERE a = ? AND b = ?", (a, b)).fetchone() is not None


# ---------------------------------------------------------------- state

def get_state(conn: sqlite3.Connection, paper_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM paper_state WHERE paper_id = ?", (paper_id,)).fetchone()


def insert_state(conn, paper_id: str, status: str, depth: int, discovered_from: str | None) -> None:
    conn.execute(
        "INSERT INTO paper_state (paper_id, status, depth, discovered_from) VALUES (?,?,?,?)",
        (paper_id, status, depth, discovered_from),
    )


def set_status(conn, paper_id: str, status: str) -> None:
    conn.execute("UPDATE paper_state SET status = ? WHERE paper_id = ?", (status, paper_id))


def lower_depth(conn, paper_id: str, depth: int) -> None:
    conn.execute(
        "UPDATE paper_state SET depth = MIN(depth, ?) WHERE paper_id = ?", (depth, paper_id)
    )


def mark_expanded(conn, paper_id: str) -> None:
    conn.execute("UPDATE paper_state SET expanded_at = ? WHERE paper_id = ?", (now(), paper_id))


def to_expand(conn, max_depth: int | None = None, include_expanded: bool = False) -> list[sqlite3.Row]:
    """Seed/relevant papers not yet expanded, plus duplicates of them (a preprint's
    citers are real citers of the work)."""
    sql = """
        SELECT s.* FROM paper_state s
        LEFT JOIN paper_state c ON c.paper_id = s.duplicate_of
        WHERE (s.expanded_at IS NULL OR ?)
          AND (s.status IN ('seed','relevant')
               OR (s.status = 'duplicate' AND c.status IN ('seed','relevant')))
    """
    params: tuple = (int(include_expanded),)
    if max_depth is not None:
        sql += " AND s.depth < ?"
        params += (max_depth,)
    return conn.execute(sql + " ORDER BY s.depth, s.paper_id", params).fetchall()


def status_counts(conn) -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) n FROM paper_state GROUP BY status"):
        counts[row["status"]] = row["n"]
    return counts


# ---------------------------------------------------------------- judgments

def resolve_status(conn, paper_id: str) -> str:
    """Current status from judgment history: seeds stay seeds; a human judgment
    beats any automated one; otherwise the most recent judgment wins."""
    state = get_state(conn, paper_id)
    if state is not None and state["status"] == "seed":
        return "seed"
    row = conn.execute(
        "SELECT label FROM judgments WHERE paper_id = ? "
        "ORDER BY (judge = 'human') DESC, rowid DESC LIMIT 1",
        (paper_id,),
    ).fetchone()
    return row["label"] if row else "pending"


def judge(conn, paper_id: str, label: str, judge_name: str = "human", reason: str | None = None,
          cost: float | None = None) -> str:
    if label not in LABELS:
        raise ValueError(f"bad label {label!r}")
    conn.execute(
        "INSERT INTO judgments (paper_id, judge, label, reason, created_at, cost) VALUES (?,?,?,?,?,?)",
        (paper_id, judge_name, label, reason, now(), cost),
    )
    status = resolve_status(conn, paper_id)
    set_status(conn, paper_id, status)
    conn.commit()
    return status


def undo_last_judgment(conn, paper_id: str, judge_name: str = "human") -> str:
    conn.execute(
        "DELETE FROM judgments WHERE rowid = (SELECT MAX(rowid) FROM judgments "
        "WHERE paper_id = ? AND judge = ?)",
        (paper_id, judge_name),
    )
    status = resolve_status(conn, paper_id)
    set_status(conn, paper_id, status)
    conn.commit()
    return status


def find_papers(conn, identifier: str, limit: int = 20) -> list[sqlite3.Row]:
    """Find papers already in the database by S2 id, DOI, arXiv id, or title
    substring. No API calls."""
    from .sources.semantic_scholar import normalize_id

    base = ("SELECT p.*, s.status, s.depth, s.expanded_at FROM papers p "
            "JOIN paper_state s ON s.paper_id = p.id ")
    ident = identifier.strip().lower()
    if re.fullmatch(r"[0-9a-f]{6,39}", ident):  # short S2 id prefix, as shown in triage output
        rows = conn.execute(base + "WHERE p.id LIKE ?", (ident + "%",)).fetchall()
        if rows:
            return rows
    norm = normalize_id(identifier)
    if norm is not None:
        kind, _, value = norm.partition(":") if ":" in norm else ("ID", "", norm)
        col = {"ID": "p.id", "DOI": "lower(p.doi)", "ARXIV": "lower(p.arxiv_id)"}.get(kind)
        if col:
            return conn.execute(base + f"WHERE {col} = lower(?)", (value,)).fetchall()
    return conn.execute(
        base + "WHERE p.title LIKE ? ORDER BY COALESCE(p.citation_count, 0) DESC LIMIT ?",
        (f"%{identifier.strip()}%", limit),
    ).fetchall()


def llm_spend(conn) -> float:
    """Total recorded LLM spending for this project, in dollars."""
    return conn.execute("SELECT COALESCE(SUM(cost), 0) FROM judgments WHERE judge LIKE 'llm:%'").fetchone()[0]


def project_budget(conn) -> float | None:
    value = get_setting(conn, "llm_budget")
    return float(value) if value else None


def get_setting(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key: str, value: str | None) -> None:
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


def latest_llm_judgment(conn, paper_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM judgments WHERE paper_id = ? AND judge LIKE 'llm:%' "
        "ORDER BY rowid DESC LIMIT 1",
        (paper_id,),
    ).fetchone()


# ---------------------------------------------------------------- review queue

RELEVANT_LINKS_SQL = """
    (SELECT COUNT(*) FROM canon_edges e JOIN paper_state rs
        ON rs.paper_id = CASE WHEN e.citing_id = {col} THEN e.cited_id ELSE e.citing_id END
     WHERE (e.citing_id = {col} OR e.cited_id = {col})
       AND rs.status IN ('seed','relevant'))
"""


def relevant_links(conn, paper_id: str) -> int:
    sql = "SELECT " + RELEVANT_LINKS_SQL.format(col="?") + " AS n"
    return conn.execute(sql, (paper_id,) * 3).fetchone()["n"]


REVIEW_STATUSES = ("pending", "unsure")


def review_queue(conn, status: str | tuple[str, ...] = REVIEW_STATUSES, exclude: Iterable[str] = (),
                 limit: int = 1) -> list[sqlite3.Row]:
    """Papers awaiting human review (pending, plus those an LLM was unsure about),
    most-connected-to-relevant first, then most cited."""
    statuses = (status,) if isinstance(status, str) else tuple(status)
    exclude = list(exclude)
    placeholders = ",".join("?" * len(exclude))
    sql = f"""
        SELECT p.*, s.status, s.depth, s.discovered_from, s.possible_duplicate_of,
               {RELEVANT_LINKS_SQL.format(col='p.id')} AS rel_links
        FROM papers p JOIN paper_state s ON s.paper_id = p.id
        WHERE s.status IN ({','.join('?' * len(statuses))})
              {f'AND p.id NOT IN ({placeholders})' if exclude else ''}
        ORDER BY rel_links DESC, COALESCE(p.citation_count, 0) DESC, p.id
        LIMIT ?
    """
    return conn.execute(sql, (*statuses, *exclude, limit)).fetchall()


def found_via(conn, paper_id: str) -> list[tuple[str, str]]:
    """(direction, title) for each seed/relevant paper linked to this one.
    direction is 'cites' (this paper cites it) or 'cited_by'."""
    rows = conn.execute(
        """
        SELECT 'cites' AS dir, p.title FROM canon_edges e
          JOIN paper_state s ON s.paper_id = e.cited_id JOIN papers p ON p.id = e.cited_id
         WHERE e.citing_id = ? AND s.status IN ('seed','relevant')
        UNION ALL
        SELECT 'cited_by' AS dir, p.title FROM canon_edges e
          JOIN paper_state s ON s.paper_id = e.citing_id JOIN papers p ON p.id = e.citing_id
         WHERE e.cited_id = ? AND s.status IN ('seed','relevant')
        """,
        (paper_id, paper_id),
    ).fetchall()
    return [(r["dir"], r["title"] or "(untitled)") for r in rows]


# ---------------------------------------------------------------- api cache

def cache_get(conn, url: str) -> str | None:
    row = conn.execute("SELECT body FROM api_cache WHERE url = ?", (url,)).fetchone()
    return row["body"] if row else None


def cache_put(conn, url: str, body: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO api_cache (url, body, fetched_at) VALUES (?,?,?)", (url, body, now())
    )
    conn.commit()
