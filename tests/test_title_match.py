import pytest

from citecrawl import crawler, db
from citecrawl.models import Paper
from citecrawl.title_match import clean, looks_like_paper, match_titles, pack, same_title, strip_prefix

from .test_crawler import GappySource

NOVA = Paper(id="nova", title="Nova: Recursive Zero-Knowledge Arguments from Folding Schemes")
ZKIMG = Paper(id="zkimg", title="ZK-IMG: Attested Images via Zero-Knowledge Proofs to Fight Disinformation")
SUMCHECK = Paper(id="sum", title="Modular Sumcheck Proofs with Applications to Machine Learning and Image Processing")


def test_strip_prefix_and_same_title():
    assert strip_prefix("2022. Nova:Recursive") == "Nova:Recursive"
    assert strip_prefix(". Using ZK Proofs") == "Using ZK Proofs"
    assert same_title("2022. Nova:Recursivezero-knowledge arguments from folding schemes", NOVA.title)
    assert same_title("2022.ZK-IMG:Attested ImagesviaZero-KnowledgeProofstoFightDisinformation", ZKIMG.title)
    assert not same_title("Nova: Recursive arguments", "Nova Scotia tourism guide")


def test_clean_and_filter():
    assert clean("2022. Nova:Recursivezero-knowledge arguments") == "Nova: Recursive zero-knowledge arguments"
    assert "Proofs for" in clean("TrustNobody:Privacy-PreservingProofsforEditedPhotos")
    assert not looks_like_paper("2024. nova-scotia")
    assert not looks_like_paper("2023. Midjourney")
    assert not looks_like_paper("https://github.com/foo/bar is a great repo")
    assert looks_like_paper("A zero knowledgesumcheckanditsapplications")


def test_pack_respects_budget():
    phrases = [f'"{"x" * 50} {i}"' for i in range(100)]
    batches = pack(phrases, budget=1000)
    assert sum(len(b) for b in batches) == 100 and len(batches) > 1
    assert all(len(b) < 20 for b in batches)


def test_match_titles_batches_then_falls_back():
    raws = ["2022. Nova:Recursivezero-knowledge arguments from folding schemes",
            "2022.ZK-IMG:Attested ImagesviaZero-KnowledgeProofstoFightDisinformation",
            "2023. Modular Sumcheck Proofs with Applications to Machine LearningandImageProcessing",
            "2023. Midjourney"]
    bulk_queries, singles = [], []

    def bulk(q):
        bulk_queries.append(q)
        return [NOVA, ZKIMG, Paper(id="decoy", title="Something about images")]

    def single(t):
        singles.append(t)
        return SUMCHECK if "Sumcheck" in t else None

    found = match_titles(raws, bulk, single)
    assert {k: v.id for k, v in found.items()} == {raws[0]: "nova", raws[1]: "zkimg", raws[2]: "sum"}
    assert len(bulk_queries) == 1 and bulk_queries[0].count(" | ") == 2  # Midjourney skipped
    assert all(ch not in bulk_queries[0].replace('" | "', "") for ch in "-|+*")
    assert len(singles) == 1


def test_rejected_batch_is_split():
    raws = [f"A long paper title about topic number {w}" for w in ("one", "two", "three", "four")]

    def bulk(q):
        if " | " in q:
            raise RuntimeError("400 bad query")
        return [Paper(id=q, title=q.strip('"'))]

    found = match_titles(raws, bulk, lambda t: None)
    assert len(found) == 4


def test_single_lookup_rejects_wrong_paper():
    found = match_titles(["Some reasonably long reference title here"],
                         lambda q: [], lambda t: Paper(id="x", title="Completely unrelated work"))
    assert found == {}


def test_crawl_uses_title_matcher(conn):
    class Src(GappySource):
        def reference_report(self, pid):
            r = super().reference_report(pid)
            r.unresolved_titles = ["2022. Nova:Recursivezero-knowledge arguments from folding schemes",
                                   "Paper a"]  # 'Paper a' already resolved via fallback
            r.unresolved = 2
            return r

    src = Src({"s": []})
    calls = []

    def matcher(titles):
        calls.append(titles)
        return {titles[0]: NOVA}

    crawler.add_seed(conn, src, "s")
    res = crawler.expand(conn, src, "s", ref_fallback=lambda row: [Paper(id="a", title="Paper a")],
                         title_matcher=matcher)
    assert calls == [["2022. Nova:Recursivezero-knowledge arguments from folding schemes"]]
    assert res.refs_title_matched == 1 and res.refs_recovered == 1
    assert db.get_state(conn, "nova")["status"] == "pending"
