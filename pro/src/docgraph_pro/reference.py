# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reference graphs: a SEPARATE layer for imported knowledge graphs.

Imported triples live in pro_reference_triples under a versioned graph
registry — queryable and browsable, usable for entity linking context, but
never mixed into extracted-fact search, reasoning, or corroboration. Reloads
create a new version and supersede the previous one (append-only).

Formats: CSV/TSV edge lists (subject,predicate,object + optional subject_type,
object_type,confidence,valid_from,valid_to,source_uri), RDF/Turtle (rdflib),
GraphML (networkx — round-trips our export), JSON nodes/edges (dashboard shape).
"""

import csv
import io
import json
from pathlib import Path


def _triple(s, p, o, **extra) -> dict:
    t = {"subject": str(s).strip(), "predicate": str(p).strip(), "object": str(o).strip(),
         "subject_type": None, "object_type": None, "confidence": 1.0,
         "valid_from": None, "valid_to": None, "source_uri": None}
    t.update({k: v for k, v in extra.items() if v not in (None, "")})
    return t


def parse_csv(path) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8-sig")
    delim = "\t" if str(path).lower().endswith(".tsv") else ","
    rows = csv.DictReader(io.StringIO(text), delimiter=delim)
    out = []
    for r in rows:
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        if not r.get("subject") or not r.get("predicate") or not r.get("object"):
            continue
        conf = r.get("confidence")
        out.append(_triple(
            r["subject"], r["predicate"], r["object"],
            subject_type=r.get("subject_type"), object_type=r.get("object_type"),
            confidence=float(conf) if conf else 1.0,
            valid_from=r.get("valid_from"), valid_to=r.get("valid_to"),
            source_uri=r.get("source_uri"),
        ))
    return out


def parse_rdf(path) -> list[dict]:
    from rdflib import Graph

    g = Graph()
    g.parse(str(path))
    return [_triple(s, p, o, source_uri=str(s)) for s, p, o in g]


def parse_graphml(path) -> list[dict]:
    import networkx as nx

    g = nx.read_graphml(str(path))
    out = []
    for u, v, d in g.edges(data=True):
        ud, vd = g.nodes[u], g.nodes[v]
        out.append(_triple(
            u, d.get("predicate", "related_to"), v,
            subject_type=ud.get("type"), object_type=vd.get("type"),
            confidence=float(d.get("confidence", 1.0)),
            source_uri=d.get("source"),
        ))
    return out


def parse_json(path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "edges" in data:
        types = {n["id"]: n.get("type") for n in data.get("nodes", []) if "id" in n}
        return [_triple(
            e["source"], e.get("predicate", "related_to"), e["target"],
            subject_type=types.get(e["source"]), object_type=types.get(e["target"]),
            confidence=float(e.get("confidence", 1.0)),
        ) for e in data["edges"] if e.get("source") and e.get("target")]
    if isinstance(data, list):
        return [_triple(t["subject"], t["predicate"], t["object"],
                        subject_type=t.get("subject_type"), object_type=t.get("object_type"),
                        confidence=float(t.get("confidence", 1.0)))
                for t in data if t.get("subject") and t.get("predicate") and t.get("object")]
    raise SystemExit("JSON must be {nodes, edges} or a list of triples")


_PARSERS = {
    ".csv": parse_csv, ".tsv": parse_csv,
    ".ttl": parse_rdf, ".turtle": parse_rdf, ".rdf": parse_rdf, ".nt": parse_rdf,
    ".graphml": parse_graphml, ".json": parse_json,
}


def load_reference_graph(conn, path, name: str | None = None) -> dict:
    from . import db

    p = Path(path)
    parser = _PARSERS.get(p.suffix.lower())
    if parser is None:
        raise SystemExit(f"unsupported graph format: {p.suffix} "
                         "(csv/tsv/ttl/rdf/nt/graphml/json)")
    triples = parser(p)
    name = name or p.stem
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 FROM pro_reference_graphs WHERE name = %s",
        (name,),
    ).fetchone()[0]
    gid = conn.execute(
        "INSERT INTO pro_reference_graphs(name, version, format, triple_count) "
        "VALUES (%s,%s,%s,%s) RETURNING id",
        (name, version, p.suffix.lower().lstrip("."), len(triples)),
    ).fetchone()[0]
    for i in range(0, len(triples), 1000):
        chunk = triples[i : i + 1000]
        conn.execute(
            "INSERT INTO pro_reference_triples(graph_id, subject, predicate, object, "
            "subject_type, object_type, confidence, valid_from, valid_to, source_uri) "
            "SELECT %s, s, p, o, st, ot, c::real, vf::date, vt::date, u "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[], %s::text[]) AS x(s, p, o, st, ot, c, vf, vt, u)",
            (gid,
             [t["subject"] for t in chunk], [t["predicate"] for t in chunk],
             [t["object"] for t in chunk], [t["subject_type"] for t in chunk],
             [t["object_type"] for t in chunk], [str(t["confidence"]) for t in chunk],
             [t["valid_from"] for t in chunk], [t["valid_to"] for t in chunk],
             [t["source_uri"] for t in chunk]),
        )
    conn.execute(
        "UPDATE pro_reference_graphs SET status = 'superseded', superseded_by = %s "
        "WHERE name = %s AND status = 'active' AND id <> %s",
        (gid, name, gid),
    )
    db.audit(conn, "reference_graph_load",
             {"name": name, "version": version, "triples": len(triples)}, "reference")
    conn.commit()
    return {"name": name, "version": version, "id": gid, "triples": len(triples)}


def list_graphs(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, version, format, status, triple_count, loaded_at "
        "FROM pro_reference_graphs ORDER BY name, version"
    ).fetchall()
    return [{"id": i, "name": n, "version": v, "format": f, "status": st,
             "triples": tc, "loaded_at": at.isoformat()}
            for i, n, v, f, st, tc, at in rows]


def _active_graph(conn, name: str):
    return conn.execute(
        "SELECT id FROM pro_reference_graphs WHERE name = %s AND status = 'active' "
        "ORDER BY version DESC LIMIT 1", (name,),
    ).fetchone()


def search_triples(conn, name: str, q: str = "", limit: int = 50, offset: int = 0):
    g = _active_graph(conn, name)
    if not g:
        return None
    if q:
        rows = conn.execute(
            "SELECT subject, predicate, object, subject_type, object_type, confidence "
            "FROM pro_reference_triples WHERE graph_id = %s "
            "AND (subject ILIKE %s OR object ILIKE %s) "
            "ORDER BY subject, predicate LIMIT %s OFFSET %s",
            (g[0], f"%{q}%", f"%{q}%", limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT subject, predicate, object, subject_type, object_type, confidence "
            "FROM pro_reference_triples WHERE graph_id = %s "
            "ORDER BY subject, predicate LIMIT %s OFFSET %s",
            (g[0], limit, offset),
        ).fetchall()
    return [{"subject": s, "predicate": p, "object": o, "subject_type": st,
             "object_type": ot, "confidence": c} for s, p, o, st, ot, c in rows]


def entity_neighborhood(conn, name: str, term: str) -> list[dict]:
    g = _active_graph(conn, name)
    if not g:
        return None
    rows = conn.execute(
        "SELECT subject, predicate, object, subject_type, object_type, confidence "
        "FROM pro_reference_triples WHERE graph_id = %s AND (subject = %s OR object = %s) "
        "ORDER BY predicate LIMIT 500",
        (g[0], term, term),
    ).fetchall()
    return [{"subject": s, "predicate": p, "object": o, "subject_type": st,
             "object_type": ot, "confidence": c} for s, p, o, st, ot, c in rows]
