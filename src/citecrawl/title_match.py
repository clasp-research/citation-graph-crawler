"""Match S2's unresolved reference strings to S2 papers by title.

S2 lists some references without a paper record; their text comes from PDF
parsing and is often mangled ("2022. Nova:Recursivezero-knowledge arguments
from folding schemes"), and many aren't papers at all (repos, news, manuals).

Strategy:
1. Skip strings that don't look like paper titles.
2. Clean the rest up (strip leading year, split run-together words) for searching.
3. Batch: OR many quoted titles into one /paper/search/bulk request, packed up to
   a query-size budget; a rejected batch is split in half and retried.
4. Leftovers: one /paper/search/match request each.
A hit is accepted only if its title matches the *original* string once spacing,
case and punctuation are ignored, so cleanup mistakes can't cause false matches.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Callable, Iterable
from urllib.parse import quote

from .models import Paper

QUERY_BUDGET = 4000   # max URL-encoded query chars per bulk request
MIN_WORDS = 4
ACCEPT_RATIO = 0.9    # similarity of alnum-only keys
NON_PAPER = re.compile(r"https?://|www\.|github|\.com\b|\.org\b|manual|blog|press release", re.I)
GLUE = {"a", "an", "and", "the", "of", "for", "with", "to", "in", "on", "via", "from", "by", "your"}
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


def _wordlist():
    import wordninja
    return wordninja.DEFAULT_LANGUAGE_MODEL._wordcost


def clean(raw: str) -> str:
    """Best-effort de-garbling for search queries."""
    import wordninja

    s = strip_prefix(raw)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)       # camelCase joins
    s = re.sub(r"([:;,])(?=\S)", r"\1 ", s)          # 'Nova:Recursive'
    words = []
    for tok in s.split():
        pieces = []
        for piece in re.split(r"(-)", tok):
            letters = re.sub(r"[^A-Za-z]", "", piece)
            if len(letters) >= 8 and letters.isalpha():  # maybe glued words
                parts = wordninja.split(piece)
                # Split only when it clearly is glue ("Proofsfor", "Creatingadataset..."),
                # not real long words ("Redacting" -> "Red acting").
                if len(parts) >= 3 or (len(parts) == 2 and (
                        GLUE & {x.lower() for x in parts}
                        or all(len(x) >= 4 and x.lower() in _wordlist() for x in parts))):
                    piece = " ".join(parts)
            pieces.append(piece)
        words.append("".join(pieces).replace(" - ", "-"))
    return " ".join(words)


def looks_like_paper(raw: str) -> bool:
    c = clean(raw)
    return len(c.split()) >= MIN_WORDS and not NON_PAPER.search(raw)


def _phrase(cleaned: str) -> str:
    return '"' + re.sub(r"\s+", " ", BULK_OPERATORS.sub(" ", cleaned)).strip() + '"'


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
                 bulk_search: Callable[[str], list[Paper]],
                 search_title: Callable[[str], Paper | None],
                 is_retryable_error: Callable[[Exception], bool] = lambda e: True,
                 eprint_lookup: Callable[[str], str | None] | None = None) -> dict[str, Paper]:
    """Map raw reference strings -> matched S2 papers (unmatched ones omitted).

    With eprint_lookup, strings matching an IACR ePrint title are searched for
    under that clean title instead of a best-effort de-garbled one."""
    todo: dict[str, str] = {}
    exact: dict[str, str] = {}  # raw -> clean ePrint title
    for raw in dict.fromkeys(raw_titles):
        title = eprint_lookup(raw) if eprint_lookup else None
        if title:
            todo[raw] = exact[raw] = title
        elif looks_like_paper(raw):
            todo[raw] = clean(raw)
    found: dict[str, Paper] = {}

    def accept(raw: str, candidate: str | None) -> bool:
        return same_title(raw, candidate) or (raw in exact and same_title(exact[raw], candidate))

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
