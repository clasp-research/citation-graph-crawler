import httpx
import pytest
from typer.testing import CliRunner

from citecrawl import db
from citecrawl.cli import app
from citecrawl.models import Paper
from citecrawl.sources import eprint
from citecrawl.title_match import match_titles

PAGE = """
<div><a href="/2021/370">2021/370</a></div>
  <div class="ms-5 mb-1"><strong>Nova: Recursive Zero-Knowledge Arguments from Folding Schemes</strong><br>
    <em>Abhiram Kothapalli, Srinath Setty, and Ioanna Tzialla</em>
  </div>
<div><a href="/2017/305">2017/305</a></div>
  <div class="ms-5 mb-1"><strong>A Zero Knowledge Sumcheck and its Applications</strong><br>
    <em>Alessandro Chiesa, Michael A. Forbes, and Nicholas Spooner</em>
  </div>
<div><a href="/2016/260">2016/260</a></div>
  <div class="ms-5 mb-1"><strong>On the Size of Pairing-based Non-interactive Arguments &amp; More</strong><br>
    <em>Jens Groth</em>
  </div>
"""


def fake_client(page, status=200):
    return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, text=page)))


@pytest.fixture
def indexed(conn, monkeypatch):
    monkeypatch.setattr(eprint, "parse_listing", lambda p, _orig=eprint.parse_listing: _orig(p) * 400)
    eprint.refresh(conn, fake_client(PAGE))
    return conn


def test_parse_listing():
    entries = eprint.parse_listing(PAGE)
    assert entries[0] == ("2021/370", "Nova: Recursive Zero-Knowledge Arguments from Folding Schemes",
                          "Abhiram Kothapalli, Srinath Setty, and Ioanna Tzialla")
    assert entries[2][1].endswith("Arguments & More")


def test_refresh_refuses_suspiciously_small_listing(conn):
    with pytest.raises(RuntimeError):
        eprint.refresh(conn, fake_client(PAGE))  # only 3 entries
    assert eprint.count(conn) == 0


def test_index_matches_mangled_strings(indexed):
    idx = eprint.EprintIndex(indexed)
    assert eprint.count(indexed) == 3 and not eprint.is_stale(indexed)
    assert idx.lookup("2022. Nova:Recursivezero-knowledge arguments from folding schemes") == \
        "Nova: Recursive Zero-Knowledge Arguments from Folding Schemes"
    assert idx.lookup("A zero knowledgesumcheckanditsapplications") == "A Zero Knowledge Sumcheck and its Applications"
    # small typo -> fuzzy match within the bucket
    assert idx.lookup("A Zero Knowledge Sumcheck and its Aplications") == "A Zero Knowledge Sumcheck and its Applications"
    assert idx.lookup("2024. nova-scotia") is None
    assert idx.lookup("Some unrelated paper about lattices") is None


def test_eprint_titles_drive_s2_search(indexed):
    idx = eprint.EprintIndex(indexed)
    s2_sumcheck = Paper(id="sum", title="A Zero Knowledge Sumcheck and its Applications")
    queries = []

    def bulk(q):
        queries.append(q)
        return [s2_sumcheck] if "Zero Knowledge Sumcheck and its Applications" in q else []

    found = match_titles(["A zero knowledgesumcheckanditsapplications"], idx.lookup, bulk, lambda t: None)
    assert found["A zero knowledgesumcheckanditsapplications"].id == "sum"
    assert queries == ['"A Zero Knowledge Sumcheck and its Applications"']  # clean ePrint title used


def test_init_include_eprint_on_existing_project(tmp_path, monkeypatch):
    path = tmp_path / "p.db"
    db.connect(path).close()
    calls = []

    def fake_refresh(conn, client=None):
        calls.append(1)
        db.set_setting(conn, "eprint_fetched_at", db.now())
        return 28932
    monkeypatch.setattr(eprint, "refresh", fake_refresh)
    r = CliRunner().invoke(app, ["init", str(path), "--include-eprint"])
    assert r.exit_code == 0 and "28,932" in r.output and calls == [1]
    conn = db.connect(path)
    assert db.get_setting(conn, "include_eprint") == "1"
    r = CliRunner().invoke(app, ["status", "--db", str(path)])
    assert "ePrint listing" in r.output


def test_stale_listing_is_refreshed_before_crawl(conn, monkeypatch):
    from citecrawl import cli
    db.set_setting(conn, "include_eprint", "1")
    db.set_setting(conn, "eprint_fetched_at", "2020-01-01T00:00:00+00:00")
    calls = []
    monkeypatch.setattr(eprint, "refresh", lambda c, client=None: calls.append(1) or 5)
    assert cli._title_matcher(conn, object(), lambda m: None) is not None and calls == [1]
    db.set_setting(conn, "include_eprint", None)
    assert cli._title_matcher(conn, object(), lambda m: None) is None


def test_parse_eprint_id():
    from citecrawl.sources.eprint import parse_eprint_id as p
    assert p("2021/370") == p("eprint:2021/370") == p("https://eprint.iacr.org/2021/370") == "2021/370"
    assert p("https://eprint.iacr.org/2021/370.pdf") == p("eprint.iacr.org/2021/370/") == "2021/370"
    assert p("2017/99") == "2017/099" and p("2026/3229") == "2026/3229"
    for not_eprint in ("10.1109/SP.2025.00097", "1706.03762", "Nova: Recursive", "arXiv:2101.00001"):
        assert p(not_eprint) is None


def test_seed_by_eprint_id(tmp_path, monkeypatch):
    from citecrawl import cli
    path = tmp_path / "p.db"
    conn = db.connect(path)
    conn.executemany("INSERT INTO eprint_titles VALUES (?,?,?,?)",
                     [("2021/370", "Nova: Recursive Zero-Knowledge Arguments from Folding Schemes", "", "x"),
                      ("2017/099", "Some ePrint paper that S2 lacks", "", "y")])
    conn.commit()
    db.set_setting(conn, "eprint_fetched_at", db.now())  # fresh: no download
    nova = Paper(id="nova", title="Nova: Recursive Zero-Knowledge Arguments from Folding Schemes", year=2021)
    queries = []

    class S2:
        def bulk_search(self, q):
            queries.append(q)
            return [nova]

        def search_title(self, t):
            queries.append(("single", t))
            return None

        def resolve_many(self, idents):
            return [None for _ in idents]

    monkeypatch.setattr(cli, "source", lambda conn, on_wait=None: S2())
    r = CliRunner().invoke(app, ["seed", "2021/370", "https://eprint.iacr.org/2017/99", "eprint:2099/1",
                                 "--db", str(path)], input="y\n")
    assert "Turn on ePrint support" in r.output and db.get_setting(conn, "include_eprint") == "1"
    assert "✓ Nova" in r.output
    flat = " ".join(r.output.split())
    assert "S2 lacks”, but Semantic Scholar has no paper with that title" in flat
    assert "no ePrint paper 2099/001 in the listing" in flat
    assert r.exit_code == 1  # some seeds failed
    assert db.get_state(conn, "nova")["status"] == "seed"
    assert len([q for q in queries if not isinstance(q, tuple)]) == 1  # one batched search for both titles


def test_eprint_seed_declined_skips_eprint_ids(tmp_path, monkeypatch):
    from citecrawl import cli
    path = tmp_path / "p.db"
    conn = db.connect(path)
    refreshed = []
    monkeypatch.setattr(eprint, "refresh", lambda c, client=None: refreshed.append(1))

    class S2:
        def resolve_many(self, idents):
            return [Paper(id="d", title="A DOI paper") for _ in idents]

    monkeypatch.setattr(cli, "source", lambda conn, on_wait=None: S2())
    r = CliRunner().invoke(app, ["seed", "2021/370", "10.1234/abcd", "--db", str(path)], input="n\n")
    flat = " ".join(r.output.split())
    assert "not found: 2021/370 (ePrint support is off)" in flat and "✓ A DOI paper" in flat
    assert refreshed == [] and eprint.count(conn) == 0 and db.get_setting(conn, "include_eprint") is None


def test_eprint_seed_no_prompt_when_on(tmp_path, monkeypatch):
    from citecrawl import cli
    path = tmp_path / "p.db"
    conn = db.connect(path)
    db.set_setting(conn, "include_eprint", "1")
    db.set_setting(conn, "eprint_fetched_at", db.now())
    conn.execute("INSERT INTO eprint_titles VALUES ('2021/370', 'Nova', '', 'nova')")
    conn.commit()

    class S2:
        bulk_search = staticmethod(lambda q: [Paper(id="nova", title="Nova")])
        search_title = staticmethod(lambda t: None)

    monkeypatch.setattr(cli, "source", lambda conn, on_wait=None: S2())
    r = CliRunner().invoke(app, ["seed", "2021/370", "--db", str(path)])
    assert r.exit_code == 0 and "Turn on" not in r.output and "✓ Nova" in r.output
