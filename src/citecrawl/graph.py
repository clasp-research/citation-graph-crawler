"""Build the data behind the graph explorer.

Nodes:
- core: seed and relevant papers
- hub:  papers not marked relevant that at least `hub_min` relevant papers cite
        ("important papers you may have missed")
- open: pending / unsure papers linked to a relevant paper (hidden by default)
Edges: citation links among the included papers, undirected.

Node size is `cited_by_relevant`: how many seed/relevant papers cite it.

Clusters (core papers only) come from Louvain community detection on a weighted
similarity graph: bibliographic coupling (cosine similarity of the papers'
reference sets, i.e. how much they cite the same works) plus a smaller weight for
direct citations. Non-core papers join the cluster most of their core neighbours
belong to.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict

CORE = ("seed", "relevant")
OPEN = ("pending", "unsure")
DIRECT_WEIGHT = 0.3       # weight of a direct citation relative to full coupling
MIN_COUPLING = 0.05       # ignore weaker coupling links
STOPWORDS = set("""a an and are as at based be by for from in into is it its of on or the to towards
using via with without we our new efficient approach study analysis paper toward over under
""".split())


def build_graph(conn: sqlite3.Connection, hub_min: int = 3) -> dict:
    status = {r["paper_id"]: r["status"] for r in conn.execute("SELECT paper_id, status FROM paper_state")}
    core = {pid for pid, s in status.items() if s in CORE}

    # neighbours and reference sets from the citation edges
    refs: dict[str, set[str]] = defaultdict(set)
    neighbours: dict[str, set[str]] = defaultdict(set)
    cited_by_core: Counter[str] = Counter()
    for citing, cited in conn.execute("SELECT citing_id, cited_id FROM edges"):
        refs[citing].add(cited)
        neighbours[citing].add(cited)
        neighbours[cited].add(citing)
        if citing in core:
            cited_by_core[cited] += 1

    hubs = {pid for pid, n in cited_by_core.items()
            if n >= hub_min and pid not in core and status.get(pid) not in ("duplicate", None)}
    open_ = {pid for pid, s in status.items()
             if s in OPEN and pid not in hubs and neighbours[pid] & core}
    tier = {**{p: "open" for p in sorted(open_)}, **{p: "hub" for p in sorted(hubs)},
            **{p: "core" for p in sorted(core)}}

    clusters, similarity = _clusters(core, refs, neighbours)
    for pid in tier:
        if pid not in clusters:
            votes = Counter(clusters[n] for n in neighbours[pid] if n in clusters)
            clusters[pid] = votes.most_common(1)[0][0] if votes else -1

    rows = {}
    ids = list(tier)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in conn.execute(
                f"SELECT * FROM v_papers WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            rows[r["id"]] = r

    nodes = []
    for pid in ids:
        r = rows.get(pid)
        if r is None:
            continue
        nodes.append({
            "id": pid,
            "title": r["title"] or "(untitled)",
            "authors": json.loads(_authors_json(conn, pid)),
            "year": r["year"],
            "venue": r["venue"],
            "abstract": r["abstract"],
            "status": r["status"],
            "tier": tier[pid],
            "citation_count": r["citation_count"],
            "cited_by_relevant": cited_by_core.get(pid, 0),
            "cluster": clusters.get(pid, -1),
            "url": _link(r),
        })

    shown = {n["id"] for n in nodes}
    seen = set()
    edges = []
    for citing, cited in conn.execute("SELECT citing_id, cited_id FROM edges"):
        if citing in shown and cited in shown and citing != cited:
            key = tuple(sorted((citing, cited)))
            if key not in seen:
                seen.add(key)
                edges.append({"source": key[0], "target": key[1]})
    edges.sort(key=lambda e: (e["source"], e["target"]))

    main = [n["id"] for n in nodes if n["tier"] != "open"]
    positions = _layout(main, edges, similarity, clusters)
    _place_satellites([n["id"] for n in nodes if n["tier"] == "open"], neighbours, positions)
    for n in nodes:
        n["x"], n["y"] = positions[n["id"]]

    return {
        "nodes": nodes,
        "edges": edges,
        "clusters": _cluster_labels(nodes),
        "hub_min": hub_min,
    }


def _authors_json(conn, pid) -> str:
    row = conn.execute("SELECT authors_json FROM papers WHERE id = ?", (pid,)).fetchone()
    return (row and row[0]) or "[]"


def _link(r) -> str:
    if r["url"]:
        return r["url"]
    if r["doi"]:
        return f"https://doi.org/{r['doi']}"
    return f"https://www.semanticscholar.org/paper/{r['id']}"


def _clusters(core: set[str], refs: dict[str, set[str]], neighbours: dict[str, set[str]]):
    """Louvain communities over coupling + direct-citation similarity among core papers."""
    import networkx as nx

    g = nx.Graph()
    g.add_nodes_from(sorted(core))  # fixed order -> same clusters every run
    # bibliographic coupling via an inverted index: reference -> core papers citing it
    citers: dict[str, list[str]] = defaultdict(list)
    for p in sorted(core):
        for ref in sorted(refs.get(p, ())):
            citers[ref].append(p)
    shared: Counter[tuple[str, str]] = Counter()
    for ps in citers.values():
        if len(ps) > 200:  # extremely common references carry little signal and cost O(n^2)
            continue
        ps = sorted(ps)
        for i in range(len(ps)):
            for j in range(i + 1, len(ps)):
                shared[(ps[i], ps[j])] += 1
    for (a, b), n in sorted(shared.items()):
        w = n / math.sqrt(len(refs[a]) * len(refs[b]))
        if w >= MIN_COUPLING:
            g.add_edge(a, b, weight=w)
    for p in sorted(core):
        for q in sorted(neighbours.get(p, ())):
            if q in core and q != p:
                prev = g.get_edge_data(p, q, {"weight": 0})["weight"]
                g.add_edge(p, q, weight=prev + DIRECT_WEIGHT)

    if g.number_of_edges() == 0:
        return {p: -1 for p in core}, g
    communities = nx.community.louvain_communities(g, weight="weight", seed=0)
    communities = sorted(communities, key=lambda c: (-len(c), min(c)))
    out: dict[str, int] = {}
    for i, comm in enumerate(communities):
        for p in comm:
            out[p] = i if len(comm) > 1 else -1  # singletons are "unclustered"
    return out, g


def _layout(ids: list[str], edges: list[dict], similarity, clusters: dict[str, int]) -> dict[str, tuple[float, float]]:
    """Deterministic force-directed positions. Similarity (shared references) pulls
    hardest; same-cluster citations pull more than cross-cluster ones, so clusters
    form visible groups. Scaled to roughly a 1000x1000 box."""
    import networkx as nx

    g = nx.Graph()
    g.add_nodes_from(ids)
    for e in edges:
        same = clusters.get(e["source"], -1) == clusters.get(e["target"], -2)
        g.add_edge(e["source"], e["target"], weight=0.6 if same else 0.05)
    for a, b, d in similarity.edges(data=True):
        if a in g and b in g:
            w = d.get("weight", 0) * 3
            g.add_edge(a, b, weight=g.get_edge_data(a, b, {"weight": 0})["weight"] + w)
    if len(ids) == 0:
        return {}
    k = 2.2 / math.sqrt(max(len(ids), 1))
    pos = nx.spring_layout(g, weight="weight", k=k, iterations=300, seed=7)
    pos = {pid: (float(x), float(y)) for pid, (x, y) in pos.items()}
    xs = [p[0] for p in pos.values()] or [0]
    ys = [p[1] for p in pos.values()] or [0]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 1e-9)
    return {pid: (round((x - min(xs)) / span * 1000, 1), round((y - min(ys)) / span * 1000, 1))
            for pid, (x, y) in pos.items()}


def _place_satellites(ids: list[str], neighbours: dict[str, set[str]],
                      positions: dict[str, tuple[float, float]]) -> None:
    """Put pending/unsure papers just outside the papers they're linked to (a full
    force layout for them would need scipy once the graph passes 500 nodes)."""
    import random
    rng = random.Random(11)
    cx = sum(x for x, _ in positions.values()) / max(len(positions), 1)
    cy = sum(y for _, y in positions.values()) / max(len(positions), 1)
    for pid in sorted(ids):
        anchors = [positions[n] for n in neighbours.get(pid, ()) if n in positions]
        if anchors:
            ax = sum(x for x, _ in anchors) / len(anchors)
            ay = sum(y for _, y in anchors) / len(anchors)
        else:
            ax, ay = cx, cy
        # push outward from the centre, plus jitter so they don't stack
        dx, dy = ax - cx, ay - cy
        norm = math.hypot(dx, dy) or 1.0
        r = 60 + rng.random() * 60
        angle = rng.random() * 2 * math.pi
        positions[pid] = (round(ax + dx / norm * r + math.cos(angle) * 25, 1),
                          round(ay + dy / norm * r + math.sin(angle) * 25, 1))


def _cluster_labels(nodes: list[dict]) -> list[dict]:
    """Per cluster: size, its most-cited-by-relevant core paper, and distinctive title words."""
    by_cluster: dict[int, list[dict]] = defaultdict(list)
    for n in nodes:
        if n["tier"] == "core" and n["cluster"] >= 0:
            by_cluster[n["cluster"]].append(n)

    def words(title: str) -> set[str]:
        return {w for w in re.findall(r"[a-z][a-z0-9\-]{2,}", title.lower()) if w not in STOPWORDS}

    overall: Counter[str] = Counter()
    for n in nodes:
        if n["tier"] == "core":
            overall.update(words(n["title"]))
    total = max(1, sum(1 for n in nodes if n["tier"] == "core"))

    labels = []
    for cid, members in sorted(by_cluster.items()):
        counts: Counter[str] = Counter()
        for m in members:
            counts.update(words(m["title"]))
        # distinctive: frequent here, relatively rarer overall
        scored = sorted(
            (w for w, c in counts.items() if c >= 2 or len(members) <= 3),
            key=lambda w: (counts[w] / len(members)) / ((overall[w] + 1) / (total + 1)) * math.log1p(counts[w]),
            reverse=True,
        )
        anchor = max(members, key=lambda m: (m["cited_by_relevant"], m["citation_count"] or 0))
        labels.append({"id": cid, "size": len(members), "anchor": anchor["title"], "words": scored[:3]})
    return labels
