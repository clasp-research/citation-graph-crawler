from __future__ import annotations

from typing import Iterator, Protocol

from ..models import Paper


class CitationSource(Protocol):
    def resolve(self, identifier: str) -> Paper | None:
        """Look up one paper by DOI, arXiv id, URL, source id, or title."""

    def references(self, paper_id: str) -> Iterator[Paper]:
        """Papers that `paper_id` cites (backward)."""

    def citations(self, paper_id: str) -> Iterator[Paper]:
        """Papers that cite `paper_id` (forward)."""
