"""Graph analytics over the temporally-visible fact graph (networkx)."""

import json

import networkx as nx

from . import db
from .search import _rows_to_hits


def visible_facts(conn, as_of: str | None = None, known_at: str | None = None):
    p = db.defaults(conn, as_of, known_at)
    rows = conn.execute(
        f"{db.CHAIN_CTE} SELECT {db.FACT_COLUMNS} FROM pro_facts f {db.VISIBILITY}", p
    ).fetchall()
    return _rows_to_hits(rows)


def build_graph(conn, as_of: str | None = None, known_at: str | None = None) -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()
    for h in visible_facts(conn, as_of, known_at):
        g.add_node(h.subject, kind="Entity")
        g.add_node(h.object, kind="EntityOrLiteral")
        g.add_edge(
            h.subject, h.object, key=h.id, predicate=h.predicate,
            evidence=h.evidence, source=h.doc_id, fact_id=h.id,
            confidence=h.confidence,
            valid_from=h.valid_from, valid_to=h.valid_to,
        )
    return g


def pagerank(conn, as_of=None, known_at=None, top: int = 20) -> list[dict]:
    g = build_graph(conn, as_of, known_at)
    if g.number_of_nodes() == 0:
        return []
    simple = nx.DiGraph()
    for u, v in g.edges():
        if u != v:
            simple.add_edge(u, v)
    scores = nx.pagerank(simple, weight=None) if simple.number_of_edges() else {
        n: 1.0 / g.number_of_nodes() for n in g.nodes()
    }
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top]
    return [{"entity": n, "pagerank": round(s, 6), "degree": g.degree(n)} for n, s in ranked]


def communities(conn, as_of=None, known_at=None) -> list[dict]:
    g = build_graph(conn, as_of, known_at)
    if g.number_of_nodes() == 0:
        return []
    undirected = nx.Graph()
    undirected.add_nodes_from(g.nodes())
    undirected.add_edges_from((u, v) for u, v in g.edges() if u != v)
    groups = nx.community.louvain_communities(undirected, seed=42)
    out = []
    for i, members in enumerate(sorted(groups, key=len, reverse=True)):
        out.append({"community": i, "size": len(members), "members": sorted(members)})
    return out


def paths(conn, source: str, target: str, as_of=None, known_at=None) -> dict:
    g = build_graph(conn, as_of, known_at)
    undirected = nx.Graph()
    undirected.add_nodes_from(g.nodes())
    undirected.add_edges_from((u, v) for u, v in g.edges() if u != v)
    if source not in undirected or target not in undirected:
        return {"source": source, "target": target, "path": None,
                "reason": "entity not in visible graph"}
    try:
        path = nx.shortest_path(undirected, source, target)
    except nx.NetworkXNoPath:
        return {"source": source, "target": target, "path": None, "reason": "no path"}
    edges = []
    for u, v in zip(path, path[1:]):
        data = g.get_edge_data(u, v) or g.get_edge_data(v, u) or {}
        first = next(iter(data.values()), {})
        edges.append({"from": u, "to": v, "predicate": first.get("predicate"),
                      "fact_id": first.get("fact_id")})
    return {"source": source, "target": target, "path": path, "hops": len(path) - 1,
            "edges": edges}


def neighbors(conn, entity: str, depth: int = 1, as_of=None, known_at=None) -> dict:
    g = build_graph(conn, as_of, known_at)
    if entity not in g:
        return {"entity": entity, "found": False, "facts": []}
    nodes = {entity}
    frontier = {entity}
    for _ in range(max(depth, 1)):
        nxt = set()
        for n in frontier:
            nxt.update(g.successors(n))
            nxt.update(g.predecessors(n))
        nxt -= nodes
        nodes |= nxt
        frontier = nxt
    facts = [
        h.as_dict() for h in visible_facts(conn, as_of, known_at)
        if h.subject in nodes and h.object in nodes
    ]
    return {"entity": entity, "found": True, "depth": depth,
            "nodes": sorted(nodes), "facts": facts}


def export_json(conn, out: str, as_of=None, known_at=None) -> int:
    g = build_graph(conn, as_of, known_at)
    payload = {
        "as_of": as_of, "known_at": known_at,
        "nodes": [{"id": n, **g.nodes[n]} for n in g.nodes()],
        "edges": [
            {"source": u, "target": v, **d} for u, v, d in g.edges(data=True)
        ],
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return g.number_of_edges()


def export_graphml(conn, out: str, as_of=None, known_at=None) -> int:
    g = build_graph(conn, as_of, known_at)
    for _, _, d in g.edges(data=True):
        for k, v in list(d.items()):
            if v is None:
                d[k] = ""
    nx.write_graphml(g, out)
    return g.number_of_edges()
