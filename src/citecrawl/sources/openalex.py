"""OpenAlex client, used to fill gaps in Semantic Scholar's reference lists.

OpenAlex (https://openalex.org) is free and needs no key. An optional
OPENALEX_API_KEY is sent if set. Responses go into the same api_cache table.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from urllib.parse import quote, urlencode

import httpx

from .. import db

BASE = "https://api.openalex.org"
CHUNK = 50  # OpenAlex OR-filters accept up to 50 values


class OpenAlex:
    def __init__(self, conn: sqlite3.Connection, min_interval: float = 0.15, max_retries: int = 5):
        self.conn = conn
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._last = 0.0
        self.http = httpx.Client(headers={"User-Agent": "citecrawl/0.1"}, timeout=60)
        self.api_key = os.environ.get("OPENALEX_API_KEY")
        self.requests_made = 0

    def _get(self, path: str, params: dict) -> dict | None:
        q = dict(params)
        url = BASE + path + "?" + urlencode(sorted(q.items()))
        if (hit := db.cache_get(self.conn, url)) is not None:
            data = json.loads(hit)
            return None if data == {"__not_found__": True} else data
        fetch_url = url + (f"&api_key={self.api_key}" if self.api_key else "")  # key never cached
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.http.get(fetch_url)
            except httpx.TransportError:
                if attempt == self.max_retries:
                    return None  # fallback source: degrade quietly
                time.sleep(delay)
                delay *= 2
                continue
            self.requests_made += 1
            if r.status_code == 200:
                db.cache_put(self.conn, url, r.text)
                return r.json()
            if r.status_code == 404:
                db.cache_put(self.conn, url, json.dumps({"__not_found__": True}))
                return None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            return None
        return None

    def reference_dois(self, doi: str | None = None, arxiv_id: str | None = None) -> list[str] | None:
        """DOIs of the works a paper cites, or None if OpenAlex doesn't know the paper.
        References without a DOI are skipped."""
        if doi:
            key = doi
        elif arxiv_id:
            key = f"10.48550/arXiv.{arxiv_id}"  # arXiv's DataCite DOI
        else:
            return None
        work = self._get(f"/works/doi:{quote(key, safe='/')}", {"select": "id,referenced_works"})
        if not work:
            return None
        ids = [w.rsplit("/", 1)[-1] for w in work.get("referenced_works") or []]
        dois: list[str] = []
        for i in range(0, len(ids), CHUNK):
            chunk = ids[i:i + CHUNK]
            data = self._get("/works", {"filter": "openalex_id:" + "|".join(chunk),
                                        "select": "id,doi", "per-page": str(CHUNK)})
            for w in (data or {}).get("results") or []:
                if w.get("doi"):
                    dois.append(w["doi"].removeprefix("https://doi.org/"))
        return dois
