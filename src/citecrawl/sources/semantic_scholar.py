"""Semantic Scholar Graph API client with response caching, rate limiting and retries."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlencode

import httpx

from .. import db
from ..models import Paper

BASE = "https://api.semanticscholar.org/graph/v1"
FIELDS = "paperId,externalIds,title,abstract,year,venue,authors,url,citationCount"
PAGE = 1000
MAX_OFFSET = 10_000  # S2 refuses offset+limit beyond this on list endpoints


class S2Error(RuntimeError):
    pass


@dataclass
class RefReport:
    papers: list[Paper] = field(default_factory=list)
    listed: int = 0       # references S2 lists, matched to a paper record or not
    unresolved: int = 0   # listed but with no S2 paper record
    unresolved_titles: list[str] = field(default_factory=list)  # raw (often garbled) text
    elided: bool = False  # publisher withheld the reference list


def normalize_id(identifier: str) -> str | None:
    """Turn user input into an S2 paper id expression, or None if it looks like a title."""
    s = identifier.strip()
    low = s.lower()
    if re.fullmatch(r"[0-9a-f]{40}", low):
        return low
    for prefix in ("doi:", "arxiv:", "corpusid:", "pmid:", "acl:", "mag:", "url:"):
        if low.startswith(prefix):
            return prefix[:-1].upper().replace("CORPUSID", "CorpusId") + ":" + s[len(prefix):].strip()
    if re.match(r"^10\.\d{4,9}/\S+$", s):
        return "DOI:" + s
    if m := re.match(r"^https?://(dx\.)?doi\.org/(10\..+)$", s):
        return "DOI:" + m.group(2)
    if m := re.match(r"^https?://arxiv\.org/(abs|pdf)/([^\s/]+?)(v\d+)?(\.pdf)?$", s):
        return "ARXIV:" + m.group(2)
    if m := re.match(r"^https?://(www\.)?semanticscholar\.org/paper/(.*/)?([0-9a-f]{40})", s):
        return m.group(3)
    if s.startswith("http"):
        return "URL:" + s
    if re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", s):
        return "ARXIV:" + re.sub(r"v\d+$", "", s)
    return None


class SemanticScholar:
    def __init__(self, conn: sqlite3.Connection, api_key: str | None = None,
                 min_interval: float = 1.05, max_retries: int = 8, use_cache: bool = True,
                 on_wait: Callable[[str], None] | None = None):
        self.conn = conn
        self.api_key = api_key or os.environ.get("S2_API_KEY")
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.use_cache = use_cache
        self.on_wait = on_wait
        self._last = 0.0
        headers = {"User-Agent": "citecrawl/0.1"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        self.http = httpx.Client(headers=headers, timeout=60)
        self.requests_made = 0

    # ------------------------------------------------------------ transport

    def _request(self, path: str, params: dict[str, Any] | None = None,
                 body: dict | None = None) -> Any:
        """GET (or POST when `body` is given) returning parsed JSON, or None on 404.
        Responses are cached by URL (+ body for POSTs)."""
        url = BASE + path + ("?" + urlencode(sorted(params.items())) if params else "")
        key = url if body is None else url + " " + json.dumps(body, sort_keys=True)
        if self.use_cache and (hit := db.cache_get(self.conn, key)) is not None:
            data = json.loads(hit)
            return None if data == {"__not_found__": True} else data

        delay = 5.0
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = (self.http.get(url) if body is None else self.http.post(url, json=body))
            except httpx.TransportError as e:
                if attempt == self.max_retries:
                    raise S2Error(f"network error talking to Semantic Scholar: {e}") from e
                self._backoff(delay, f"network error ({e.__class__.__name__})")
                delay = min(delay * 2, 120)
                continue
            self.requests_made += 1
            if r.status_code == 200:
                db.cache_put(self.conn, key, r.text)
                return r.json()
            if r.status_code == 404:
                db.cache_put(self.conn, key, json.dumps({"__not_found__": True}))
                return None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                retry_after = r.headers.get("Retry-After", "")
                pause = float(retry_after) if retry_after.isdigit() else delay
                reason = "rate limited" if r.status_code == 429 else f"server error {r.status_code}"
                self._backoff(pause, reason)
                delay = min(delay * 2, 120)
                continue
            if r.status_code == 429:
                raise S2Error(
                    "Semantic Scholar is still rate-limiting after several retries. "
                    "Wait a few minutes and re-run (finished work is saved), or set S2_API_KEY "
                    "(free: https://www.semanticscholar.org/product/api#api-key-form)."
                )
            raise S2Error(f"HTTP {r.status_code} for {url}: {r.text[:300]}")
        raise S2Error(f"gave up on {url}")

    def _backoff(self, seconds: float, reason: str) -> None:
        if self.on_wait:
            self.on_wait(f"{reason}; waiting {seconds:.0f}s before retrying")
        time.sleep(seconds)

    # ------------------------------------------------------------ API

    def get_paper(self, s2_id: str) -> Paper | None:
        data = self._request(f"/paper/{quote(s2_id, safe=':/')}", {"fields": FIELDS})
        return Paper.from_s2(data) if data and data.get("paperId") else None

    def get_papers(self, s2_ids: list[str]) -> list[Paper | None]:
        """Batch lookup (one request per 500 ids); None for ids S2 doesn't know."""
        out: list[Paper | None] = []
        for i in range(0, len(s2_ids), 500):
            chunk = s2_ids[i:i + 500]
            data = self._request("/paper/batch", {"fields": FIELDS}, body={"ids": chunk}) or []
            out += [Paper.from_s2(d) if d and d.get("paperId") else None for d in data]
        return out

    def search_title(self, title: str) -> Paper | None:
        data = self._request("/paper/search/match", {"query": title, "fields": FIELDS})
        if not data or not data.get("data"):
            return None
        return Paper.from_s2(data["data"][0])

    def bulk_search(self, query: str) -> list[Paper]:
        """First page (up to 1000) of /paper/search/bulk results. Supports the bulk
        query syntax, e.g. '"title one" | "title two"'."""
        data = self._request("/paper/search/bulk", {"query": query, "fields": FIELDS})
        return [Paper.from_s2(d) for d in (data or {}).get("data") or [] if d.get("paperId")]

    def resolve(self, identifier: str) -> Paper | None:
        return self.resolve_many([identifier])[0]

    def resolve_many(self, identifiers: list[str]) -> list[Paper | None]:
        """IDs go in one batch request; titles need one search request each."""
        ids = {i: normalize_id(x) for i, x in enumerate(identifiers)}
        id_positions = [i for i, v in ids.items() if v is not None]
        results: list[Paper | None] = [None] * len(identifiers)
        if id_positions:
            found = self.get_papers([ids[i] for i in id_positions])  # type: ignore[misc]
            for i, p in zip(id_positions, found):
                results[i] = p
        for i, v in ids.items():
            if v is None:
                results[i] = self.search_title(identifiers[i])
        return results

    def _list(self, paper_id: str, kind: str, key: str) -> Iterator[Paper]:
        offset = 0
        while offset < MAX_OFFSET:
            limit = min(PAGE, MAX_OFFSET - offset - 1)
            if limit <= 0:
                return
            data = self._request(f"/paper/{paper_id}/{kind}",
                             {"fields": FIELDS, "offset": offset, "limit": limit})
            if not data:
                return
            for item in data.get("data") or []:
                p = item.get(key) or {}
                if p.get("paperId"):  # S2 includes unresolved refs with null ids
                    yield Paper.from_s2(p)
            if "next" not in data:
                return
            offset = data["next"]

    def references(self, paper_id: str) -> Iterator[Paper]:
        return iter(self.reference_report(paper_id).papers)

    def reference_report(self, paper_id: str) -> "RefReport":
        """References plus how complete S2's list is: publishers sometimes withhold
        reference lists entirely ('elided'), and some listed references don't
        match any S2 paper record ('unresolved')."""
        report = RefReport()
        offset = 0
        while offset < MAX_OFFSET:
            limit = min(PAGE, MAX_OFFSET - offset - 1)
            if limit <= 0:
                break
            data = self._request(f"/paper/{paper_id}/references",
                                 {"fields": FIELDS, "offset": offset, "limit": limit})
            if not data:
                break
            disclaimer = json.dumps(data.get("citingPaperInfo") or {})
            if data.get("data") is None and "elided by the publisher" in disclaimer:
                report.elided = True
            for item in data.get("data") or []:
                report.listed += 1
                p = item.get("citedPaper") or {}
                if p.get("paperId"):
                    report.papers.append(Paper.from_s2(p))
                else:
                    report.unresolved += 1
                    if p.get("title"):
                        report.unresolved_titles.append(p["title"])
            if "next" not in data:
                break
            offset = data["next"]
        return report

    def citations(self, paper_id: str) -> Iterator[Paper]:
        return self._list(paper_id, "citations", "citingPaper")
