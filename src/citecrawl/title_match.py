"""Match S2's unresolved reference strings to S2 papers via IACR ePrint titles.

S2 lists some references without a paper record; their text comes from PDF
parsing and is often mangled ("2022. Nova:Recursivezero-knowledge arguments
from folding schemes"), and many aren't papers at all (repos, news, manuals).

Only strings that match an ePrint title (looked up locally, ignoring spacing,
case and punctuation) are pursued; everything else is dropped. For those:
1. Batch: OR the clean ePrint titles into /paper/search/bulk requests, packed up
   to a query-size budget; a rejected batch is split in half and retried.
2. Leftovers: one /paper/search/match request each.
A hit is accepted only if its title matches the ePrint title (or the original
string) once spacing, case and punctuation are ignored.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Callable, Iterable
from urllib.parse import quote

from .models import Paper

QUERY_BUDGET = 4000   # max URL-encoded query chars per bulk request
ACCEPT_RATIO = 0.9    # similarity of alnum-only keys
BULK_OPERATORS = re.compile(r'["|+\-*()~\\]')


def strip_prefix(s: str) -> str:
    """Drop a leading year/punctuation that PDF parsers glue on ('2024. Title')."""
    return re.sub(r"^[\s.\d]*?(?:(?:19|20)\d{2}[a-z]?)?[\s.,:]*", "", s.strip()) if s else ""


def key(s: str) -> str:
    """Space-, case- and punctuation-insensitive comparison key."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def same_title(raw: str, candidate: str | None) -> bool:
    a, b = key(strip_prefix(raw)), key(candidate or "")
    if not a or not b:
        return False
    return a == b or SequenceMatcher(None, a, b).ratio() >= ACCEPT_RATIO


def _phrase(title: str) -> str:
    return '"' + re.sub(r"\s+", " ", BULK_OPERATORS.sub(" ", title)).strip() + '"'


def pack(phrases: list[str], budget: int = QUERY_BUDGET) -> list[list[str]]:
    batches: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for ph in phrases:
        n = len(quote(ph)) + len(quote(" | "))
        if cur and size + n > budget:
            batches.append(cur)
            cur, size = [], 0
        cur.append(ph)
        size += n
    if cur:
        batches.append(cur)
    return batches


def match_titles(raw_titles: Iterable[str],
                 eprint_lookup: Callable[[str], str | None],
                 bulk_search: Callable[[str], list[Paper]],
                 search_title: Callable[[str], Paper | None],
                 is_retryable_error: Callable[[Exception], bool] = lambda e: True) -> dict[str, Paper]:
    """Map raw reference strings -> matched S2 papers. Strings that don't match
    an ePrint title are dropped without any requests."""
    todo: dict[str, str] = {}  # raw -> clean ePrint title
    for raw in dict.fromkeys(raw_titles):
        if title := eprint_lookup(raw):
            todo[raw] = title
    found: dict[str, Paper] = {}

    def accept(raw: str, candidate: str | None) -> bool:
        return same_title(todo[raw], candidate) or same_title(raw, candidate)

    def run_batch(raws: list[str]) -> None:
        query = " | ".join(_phrase(todo[r]) for r in raws)
        try:
            hits = bulk_search(query)
        except Exception as e:
            if len(raws) > 1 and is_retryable_error(e):
                mid = len(raws) // 2
                run_batch(raws[:mid])
                run_batch(raws[mid:])
            return
        for raw in raws:
            if raw not in found:
                for h in hits:
                    if accept(raw, h.title):
                        found[raw] = h
                        break

    raws = list(todo)
    by_phrase = {_phrase(todo[r]): r for r in raws}
    for batch in pack(list(by_phrase)):
        run_batch([by_phrase[ph] for ph in batch])

    for raw in raws:
        if raw in found:
            continue
        try:
            hit = search_title(todo[raw])
        except Exception:
            continue
        if hit is not None and accept(raw, hit.title):
            found[raw] = hit
    return found
