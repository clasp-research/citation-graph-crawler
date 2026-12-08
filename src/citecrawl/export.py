"""Export papers as CSV."""
from __future__ import annotations

import csv
import io
import sqlite3

CSV_COLUMNS = ["id", "title", "authors", "year", "venue", "citation_count", "status", "depth",
               "doi", "arxiv_id", "url", "abstract"]


def fetch(conn: sqlite3.Connection, statuses: tuple[str, ...]) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM v_papers WHERE status IN ({','.join('?' * len(statuses))}) "
        "ORDER BY year, title",
        statuses,
    ).fetchall()


def to_csv(rows) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow([r[c] for c in CSV_COLUMNS])
    return buf.getvalue()
