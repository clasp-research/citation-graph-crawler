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

    found = match_titles(["A zero knowledgesumcheckanditsapplications"], bulk, lambda t: None,
                         eprint_lookup=idx.lookup)
    assert found["A zero knowledgesumcheckanditsapplications"].id == "sum"
    assert queries == ['"A Zero Knowledge Sumcheck and its Applications"']  # clean ePrint title used


def test_init_match_titles_on_existing_project(tmp_path, monkeypatch):
    path = tmp_path / "p.db"
    db.connect(path).close()
    calls = []

    def fake_refresh(conn, client=None):
        calls.append(1)
        db.set_setting(conn, "eprint_fetched_at", db.now())
        return 28932
    monkeypatch.setattr(eprint, "refresh", fake_refresh)
    r = CliRunner().invoke(app, ["init", str(path), "--match-titles"])
    assert r.exit_code == 0 and "28,932" in r.output and calls == [1]
    conn = db.connect(path)
    assert db.get_setting(conn, "match_titles") == "1"
    r = CliRunner().invoke(app, ["status", "--db", str(path)])
    assert "ePrint listing" in r.output


def test_stale_listing_is_refreshed_before_crawl(conn, monkeypatch):
    from citecrawl import cli
    db.set_setting(conn, "match_titles", "1")
    db.set_setting(conn, "eprint_fetched_at", "2020-01-01T00:00:00+00:00")
    calls = []
    monkeypatch.setattr(eprint, "refresh", lambda c, client=None: calls.append(1) or 5)
    assert cli._title_matcher(conn, object(), lambda m: None) is not None and calls == [1]
    db.set_setting(conn, "match_titles", None)
    assert cli._title_matcher(conn, object(), lambda m: None) is None
