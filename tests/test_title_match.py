from citecrawl import crawler, db
from citecrawl.models import Paper
from citecrawl.title_match import match_titles, pack, same_title, strip_prefix

from .test_crawler import GappySource

NOVA = Paper(id="nova", title="Nova: Recursive Zero-Knowledge Arguments from Folding Schemes")
ZKIMG = Paper(id="zkimg", title="ZK-IMG: Attested Images via Zero-Knowledge Proofs to Fight Disinformation")
SUMCHECK = Paper(id="sum", title="A Zero Knowledge Sumcheck and its Applications")

EPRINT = {  # raw (mangled) reference string -> clean ePrint title
    "2022. Nova:Recursivezero-knowledge arguments from folding schemes": NOVA.title,
    "2022.ZK-IMG:Attested ImagesviaZero-KnowledgeProofstoFightDisinformation": ZKIMG.title,
    "A zero knowledgesumcheckanditsapplications": SUMCHECK.title,
}


def test_strip_prefix_and_same_title():
    assert strip_prefix("2022. Nova:Recursive") == "Nova:Recursive"
    assert strip_prefix(". Using ZK Proofs") == "Using ZK Proofs"
    assert same_title("2022. Nova:Recursivezero-knowledge arguments from folding schemes", NOVA.title)
    assert not same_title("Nova: Recursive arguments", "Nova Scotia tourism guide")


def test_pack_respects_budget():
    phrases = [f'"{"x" * 50} {i}"' for i in range(100)]
    batches = pack(phrases, budget=1000)
    assert sum(len(b) for b in batches) == 100 and len(batches) > 1
    assert all(len(b) < 20 for b in batches)


def test_only_eprint_matches_are_looked_up():
    raws = list(EPRINT) + ["2023. Midjourney", "Some real paper that is not on ePrint at all"]
    bulk_queries, singles = [], []

    def bulk(q):
        bulk_queries.append(q)
        return [NOVA, ZKIMG, Paper(id="decoy", title="Something about images")]

    def single(t):
        singles.append(t)
        return SUMCHECK if "Sumcheck" in t else None

    found = match_titles(raws, EPRINT.get, bulk, single)
    assert {k: v.id for k, v in found.items()} == {
        raws[0]: "nova", raws[1]: "zkimg", raws[2]: "sum"}
    # one batch with the three clean ePrint titles; non-ePrint strings cost nothing
    assert len(bulk_queries) == 1 and bulk_queries[0].count(" | ") == 2
    assert "Nova: Recursive Zero Knowledge Arguments from Folding Schemes" in bulk_queries[0]
    assert singles == [SUMCHECK.title]


def test_no_eprint_matches_means_no_requests():
    calls = []
    found = match_titles(["2023. Midjourney", "Some paper"], lambda r: None,
                         lambda q: calls.append(q) or [], lambda t: calls.append(t))
    assert found == {} and calls == []


def test_rejected_batch_is_split():
    eprint = {f"raw {w}": f"A long paper title about topic number {w}" for w in ("one", "two", "three", "four")}

    def bulk(q):
        if " | " in q:
            raise RuntimeError("400 bad query")
        return [Paper(id=q, title=q.strip('"'))]

    assert len(match_titles(list(eprint), eprint.get, bulk, lambda t: None)) == 4


def test_single_lookup_rejects_wrong_paper():
    found = match_titles(["raw"], lambda r: "A Zero Knowledge Sumcheck and its Applications",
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
