import pytest

from citecrawl import db
from citecrawl.models import Paper


class FakeSource:
    """In-memory citation graph: `cites` maps paper id -> ids it cites."""

    def __init__(self, cites: dict[str, list[str]], citation_counts: dict[str, int] | None = None):
        self.cites = cites
        self.counts = citation_counts or {}
        ids = set(cites) | {c for v in cites.values() for c in v}
        self.papers = {i: Paper(id=i, title=f"Paper {i}", citation_count=self.counts.get(i, 0)) for i in ids}
        self.calls: list[tuple[str, str]] = []

    def resolve(self, identifier):
        return self.papers.get(identifier)

    def references(self, pid):
        self.calls.append(("refs", pid))
        return iter([self.papers[c] for c in self.cites.get(pid, [])])

    def citations(self, pid):
        self.calls.append(("cites", pid))
        return iter([self.papers[k] for k, v in self.cites.items() if pid in v])

    def expanded(self):
        return {pid for kind, pid in self.calls if kind == "refs"}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()
