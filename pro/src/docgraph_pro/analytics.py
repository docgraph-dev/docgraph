"""Graph analytics over the temporally-visible fact graph (networkx).

Objects are classified as entities or literals: a literal value (a quantity /
date / measure that is not itself a graph participant) is attached to its subject
as an attribute rather than becoming a node, so centrality and communities run
over true entities instead of being skewed by value leaves.
"""

import json
import re
from collections import OrderedDict

import networkx as nx

from . import db
from .resolve import norm_name
from .search import _rows_to_hits

_VALUE_LEAF = re.compile(r"^\s*(\d|([0-9]{4}-[0-9]{2}-[0-9]{2}))")
# bare values (no letters): numbers, percentages, dates, placeholders. These are
# never graph nodes — even when older ingestions registered them as entities or
# they appear as subjects — so centrality/community run over true entities only.
_BARE_VALUE = re.compile(r"^[\d\s.,:%+\-/()]+$")

# Version-keyed graph cache: analytics rebuild the visible graph on every call,
# which is wasteful when nothing changed. Cache keyed by a cheap data signature
# (fact/review/entity/alias counts + max ids) so repeated calls reuse the graph.
_GRAPH_CACHE: OrderedDict = OrderedDict()
_GRAPH_CACHE_MAX = 4


def clear_graph_cache() -> None:
    _GRAPH_CACHE.clear()


def _graph_signature(conn, as_of, known_at) -> tuple:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM pro_facts), (SELECT coalesce(max(id),0) FROM pro_facts),"
        " (SELECT count(*) FROM pro_reviews), (SELECT coalesce(max(id),0) FROM pro_reviews),"
        " (SELECT count(*) FROM pro_entities), (SELECT count(*) FROM pro_aliases)"
    ).fetchone()
    return (as_of, known_at, *row)


def visible_facts(conn, as_of: str | None = None, known_at: str | None = None):
    p = db.defaults(conn, as_of, known_at)
    rows = conn.execute(
        f"{db.CHAIN_CTE} SELECT {db.FACT_COLUMNS} FROM pro_facts f {db.VISIBILITY}", p
    ).fetchall()
    return _rows_to_hits(rows)


def entity_names(conn) -> set[str]:
    """Normalized names of all known entities (canonical + aliases)."""
    names = {norm_name(r[0]) for r in conn.execute("SELECT canonical FROM pro_entities")}
    names |= {norm_name(r[0]) for r in conn.execute("SELECT alias FROM pro_aliases")}
    return names


def build_graph(conn, as_of: str | None = None, known_at: str | None = None) -> nx.MultiDiGraph:
    """Visible fact graph, cached by data signature. Callers that mutate the graph
    (e.g. export_graphml) must copy it first; read-only analytics may share it."""
    sig = _graph_signature(conn, as_of, known_at)
    cached = _GRAPH_CACHE.get(sig)
    if cached is not None:
        _GRAPH_CACHE.move_to_end(sig)
        return cached
    g = _build_graph_uncached(conn, as_of, known_at)
    _GRAPH_CACHE[sig] = g
    while len(_GRAPH_CACHE) > _GRAPH_CACHE_MAX:
        _GRAPH_CACHE.popitem(last=False)
    return g


def _build_graph_uncached(conn, as_of, known_at) -> nx.MultiDiGraph:
    facts = visible_facts(conn, as_of, known_at)
    names = entity_names(conn)
    subjects = {norm_name(h.subject) for h in facts}
    g = nx.MultiDiGraph()
    for h in facts:
        subj_bare = bool(_BARE_VALUE.match(h.subject))
        obj_bare = bool(_BARE_VALUE.match(h.object))
        if subj_bare and obj_bare:
            continue  # value-to-value row: no graph participant, fact stays stored
        if subj_bare:
            # value-subject fact (e.g. "22% proportion of HIV/AIDS"): the value
            # attaches to the object entity as an attribute, not a node
            g.add_node(h.object, kind="Entity")
            g.nodes[h.object].setdefault("literals", []).append(
                {"predicate": h.predicate, "object": h.subject, "fact_id": h.id}
            )
            continue
        g.add_node(h.subject, kind="Entity")
        obj_n = norm_name(h.object)
        # an object is an entity node if it is a known entity, participates as a
        # subject elsewhere, or is not a bare value leaf; otherwise it is a literal
        is_entity = (not obj_bare) and (
            (obj_n in names) or (obj_n in subjects) or not _VALUE_LEAF.match(h.object)
        )
        if is_entity:
            g.add_node(h.object, kind="Entity")
            g.add_edge(
                h.subject, h.object, key=h.id, predicate=h.predicate,
                evidence=h.evidence, source=h.doc_id, fact_id=h.id,
                confidence=h.confidence,
                valid_from=h.valid_from, valid_to=h.valid_to,
            )
        else:
            g.nodes[h.subject].setdefault("literals", []).append(
                {"predicate": h.predicate, "object": h.object, "fact_id": h.id}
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
    g = build_graph(conn, as_of, known_at).copy()  # mutate a copy, not the cache
    # GraphML only supports scalar attribute values; serialize lists/dicts (e.g.
    # the literal attributes attached to entity nodes) to JSON strings.
    for _, d in g.nodes(data=True):
        for k, v in list(d.items()):
            if isinstance(v, (list, dict)):
                d[k] = json.dumps(v, ensure_ascii=False)
            elif v is None:
                d[k] = ""
    for _, _, d in g.edges(data=True):
        for k, v in list(d.items()):
            if v is None:
                d[k] = ""
    nx.write_graphml(g, out)
    return g.number_of_edges()


def graph_view(conn, entity: str | None = None, hops: int = 2, limit: int = 120,
               as_of=None, known_at=None) -> dict:
    """Nodes + edges for an interactive graph view. With `entity`, returns its
    ego subgraph (expanded `hops`, capped at `limit` by degree); otherwise the
    top-`limit` entities by degree. Nodes carry type + degree; edges carry the
    predicate, fact id, and confidence."""
    g = build_graph(conn, as_of, known_at)
    if g.number_of_nodes() == 0:
        return {"nodes": [], "edges": [], "center": None}
    if entity and entity in g:
        nodes = {entity}
        frontier = {entity}
        for _ in range(max(0, hops)):
            nxt = set()
            for n in frontier:
                nxt.update(g.successors(n))
                nxt.update(g.predecessors(n))
            nxt -= nodes
            nodes |= nxt
            frontier = nxt
        if len(nodes) > limit:
            keep = sorted(nodes - {entity}, key=lambda n: g.degree(n), reverse=True)[:limit - 1]
            nodes = {entity} | set(keep)
        center = entity
    else:
        nodes = set(sorted(g.nodes(), key=lambda n: g.degree(n), reverse=True)[:limit])
        center = None
    types = {norm_name(r[0]): r[1] for r in conn.execute("SELECT canonical, type FROM pro_entities")}
    nodes_out = [{"id": n, "type": types.get(norm_name(n), "Concept"), "degree": g.degree(n)}
                 for n in sorted(nodes)]
    edges_out = [
        {"source": u, "target": v, "predicate": d.get("predicate"),
         "fact_id": d.get("fact_id"), "confidence": d.get("confidence")}
        for u, v, d in g.edges(data=True) if u in nodes and v in nodes
    ]
    return {"nodes": nodes_out, "edges": edges_out, "center": center}
