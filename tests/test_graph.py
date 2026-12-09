import json
import threading
import urllib.request

from citecrawl import crawler, db
from citecrawl.graph import build_graph
from citecrawl.web import server

from .conftest import FakeSource

# Two groups of relevant papers (a*, b*) that each cite their own shared references,
# plus a widely cited hub 'h' that the user marked irrelevant.
GRAPH = {
    "s": ["a1", "a2", "a3", "b1", "b2", "b3"],
    "a1": ["ra1", "ra2", "ra3", "h"], "a2": ["ra1", "ra2", "ra3", "h"], "a3": ["ra1", "ra2", "h"],
    "b1": ["rb1", "rb2", "rb3", "h"], "b2": ["rb1", "rb2", "rb3"], "b3": ["rb1", "rb2", "rb3"],
    "p": ["a1"],
}


def make_project(conn):
    src = FakeSource(GRAPH)
    crawler.add_seed(conn, src, "s")
    crawler.crawl(conn, src)
    for pid in ("a1", "a2", "a3", "b1", "b2", "b3"):
        db.judge(conn, pid, "relevant")
    crawler.crawl(conn, src)
    db.judge(conn, "h", "irrelevant")
    return src


def test_tiers_sizes_and_hubs(conn):
    make_project(conn)
    g = build_graph(conn, hub_min=3)
    nodes = {n["id"]: n for n in g["nodes"]}
    assert {p for p, n in nodes.items() if n["tier"] == "core"} == {"s", "a1", "a2", "a3", "b1", "b2", "b3"}
    assert nodes["h"]["tier"] == "hub" and nodes["h"]["cited_by_relevant"] == 4 and nodes["h"]["status"] == "irrelevant"
    assert nodes["ra1"]["tier"] == "hub"            # pending, cited by 3 relevant
    assert nodes["rb3"]["tier"] == "hub"            # cited by b1, b2, b3
    assert nodes.get("ra3", {}).get("tier") != "hub"  # cited by only a1, a2
    assert nodes["p"]["tier"] == "open"             # pending citer of a relevant paper
    assert all("x" in n and "y" in n for n in g["nodes"])
    # undirected, no duplicates
    pairs = [tuple(sorted((e["source"], e["target"]))) for e in g["edges"]]
    assert len(pairs) == len(set(pairs)) and ("a1", "s") in pairs


def test_clusters_follow_shared_references_and_are_deterministic(conn):
    make_project(conn)
    g1, g2 = build_graph(conn), build_graph(conn)
    assert [(n["id"], n["cluster"], n["x"], n["y"]) for n in g1["nodes"]] == \
           [(n["id"], n["cluster"], n["x"], n["y"]) for n in g2["nodes"]]
    c = {n["id"]: n["cluster"] for n in g1["nodes"]}
    assert c["a1"] == c["a2"] == c["a3"] and c["b1"] == c["b2"] == c["b3"] and c["a1"] != c["b1"]
    labels = {cl["id"]: cl for cl in g1["clusters"]}
    assert labels[c["a1"]]["size"] >= 3 and labels[c["a1"]]["anchor"].startswith("Paper a")


def test_empty_project(conn):
    g = build_graph(conn)
    assert g["nodes"] == [] and g["edges"] == [] and g["clusters"] == []


def test_standalone_html_embeds_data(conn):
    make_project(conn)
    html = server.standalone_graph_html(conn)
    assert server.DATA_MARKER not in html and "const EMBEDDED_DATA = {" in html
    assert '"Paper a1"' in html


def test_server_routes(tmp_path):
    path = tmp_path / "p.db"
    conn = db.connect(path)
    make_project(conn)
    conn.close()
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(path, 3))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        data = json.load(urllib.request.urlopen(base + "/api/graph"))
        assert any(n["id"] == "h" and n["tier"] == "hub" for n in data["nodes"])
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "cytoscape" in page and server.DATA_MARKER in page
        try:
            urllib.request.urlopen(base + "/nope")
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
