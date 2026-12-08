from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Paper:
    id: str
    title: str | None = None
    abstract: str | None = None
    year: int | None = None
    venue: str | None = None
    authors: list[str] = field(default_factory=list)
    url: str | None = None
    citation_count: int | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    dblp_key: str | None = None

    @classmethod
    def from_s2(cls, d: dict[str, Any]) -> "Paper":
        ext = d.get("externalIds") or {}
        return cls(
            id=d["paperId"],
            title=d.get("title"),
            abstract=d.get("abstract"),
            year=d.get("year"),
            venue=d.get("venue") or None,
            authors=[a.get("name", "") for a in (d.get("authors") or [])],
            url=d.get("url"),
            citation_count=d.get("citationCount"),
            doi=ext.get("DOI"),
            arxiv_id=ext.get("ArXiv"),
            dblp_key=ext.get("DBLP"),
        )
