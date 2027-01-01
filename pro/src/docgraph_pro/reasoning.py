# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rule-based reasoning over the visible fact graph.

- infer_relations: materialize derived edges (transitive closure, symmetry,
  inverse predicates) into pro_inferred — kept separate from extracted facts so
  append-only extraction governance is untouched. Each derived edge records the
  rule and the supporting fact ids (provenance).
- validate_triples: flag ill-typed triples against the ontology's predicate
  domains/ranges (a structural accuracy check independent of the LLM judge).
"""

import json

import networkx as nx

from . import db
from .ontology import Ontology, predicate_type


def _name_type_map(conn) -> dict[str, str]:
    from .resolve import norm_name

    m = {}
    for canonical, etype in conn.execute("SELECT canonical, type FROM pro_entities"):
        m[norm_name(canonical)] = etype
    for alias, etype in conn.execute(
        "SELECT a.alias, e.type FROM pro_aliases a JOIN pro_entities e ON e.id = a.entity_id"
    ):
        m.setdefault(norm_name(alias), etype)
    return m


RULE_WEIGHTS = {"transitive": 0.8, "symmetric": 0.9, "inverse": 0.9}


def infer_relations(conn, ontology: Ontology | None = None,
                    min_confidence: float = 0.7, rule_weights: dict | None = None) -> list[dict]:
    """Derive new edges by transitive/symmetric/inverse rules; insert into
    pro_inferred (deduped, never touching extracted facts). Returns new edges.

    Only facts at or above min_confidence support inference (so noisy low-confidence
    extractions don't propagate). A derived edge's confidence is the weakest source
    confidence scaled by the rule's reliability weight."""
    from .analytics import visible_facts
    from .resolve import norm_name

    ont = ontology or Ontology.load()
    weights = {**RULE_WEIGHTS, **(rule_weights or {})}
    facts = [h for h in visible_facts(conn) if h.confidence >= min_confidence]
    # direct edge -> supporting fact id, per predicate; keep original casing
    by_pred: dict[str, dict[tuple, int]] = {}
    extracted = set()
    orig: dict[str, str] = {}
    conf_by_id: dict[int, float] = {}
    for h in facts:
        key = (norm_name(h.subject), h.predicate, norm_name(h.object))
        extracted.add(key)
        by_pred.setdefault(h.predicate, {})[(norm_name(h.subject), norm_name(h.object))] = h.id
        orig.setdefault(norm_name(h.subject), h.subject)
        orig.setdefault(norm_name(h.object), h.object)
        conf_by_id[h.id] = h.confidence

    existing = {
        (norm_name(s), p, norm_name(o))
        for s, p, o in conn.execute("SELECT subject, predicate, object FROM pro_inferred")
    }
    new: list[dict] = []

    def emit(subj, pred, obj, rule, support):
        key = (norm_name(subj), pred, norm_name(obj))
        if key in extracted or key in existing or norm_name(subj) == norm_name(obj):
            return
        s_disp = orig.get(norm_name(subj), subj)
        o_disp = orig.get(norm_name(obj), obj)
        src = [conf_by_id[f] for f in support if f in conf_by_id]
        conf = round(min(src) * weights.get(rule, 0.8), 3) if src else 0.5
        ins = conn.execute(
            "INSERT INTO pro_inferred(subject, predicate, object, rule, support_facts, confidence) "
            "VALUES (%s,%s,%s,%s,%s::jsonb,%s) ON CONFLICT (subject, predicate, object) "
            "DO NOTHING RETURNING id",
            (s_disp, pred, o_disp, rule, json.dumps(support), conf),
        ).fetchone()
        if ins:
            existing.add(key)
            new.append({"id": ins[0], "subject": s_disp, "predicate": pred,
                        "object": o_disp, "rule": rule, "support_facts": support,
                        "confidence": conf})

    # symmetric: A p B -> B p A
    for pred in ont.symmetric:
        for (a, b), fid in by_pred.get(pred, {}).items():
            emit(b, pred, a, "symmetric", [fid])

    # inverse: A p B -> B inverse(p) A
    for pred, inv in ont.inverse.items():
        for (a, b), fid in by_pred.get(pred, {}).items():
            emit(b, inv, a, "inverse", [fid])

    # transitive closure: A p B, B p C -> A p C
    for pred in ont.transitive:
        edges = by_pred.get(pred, {})
        if not edges:
            continue
        g = nx.DiGraph()
        for (a, b) in edges:
            g.add_edge(a, b)
        closure = nx.transitive_closure(g)
        for a, c in closure.edges():
            if g.has_edge(a, c):
                continue  # already a direct (extracted) edge
            try:
                path = nx.shortest_path(g, a, c)
            except nx.NetworkXNoPath:
                continue
            support = [edges[(path[i], path[i + 1])] for i in range(len(path) - 1)
                       if (path[i], path[i + 1]) in edges]
            emit(a, pred, c, "transitive", support)

    if new:
        db.audit(conn, "infer", {"new_edges": len(new)}, "reasoning")
    conn.commit()
    return new


def inferred_list(conn, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT id, subject, predicate, object, rule, support_facts, confidence "
        "FROM pro_inferred ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [{"id": i, "subject": s, "predicate": p, "object": o, "rule": r,
             "support_facts": sf, "confidence": c}
            for i, s, p, o, r, sf, c in rows]


def validate_triples(conn, ontology: Ontology | None = None) -> list[dict]:
    """Flag visible facts whose subject/object entity types violate the predicate's
    domain/range. Only checks entities with a known, specific type (literals and
    generic 'Concept' are skipped). Returns suspects; does not mutate anything."""
    from .analytics import visible_facts
    from .resolve import norm_name

    ont = ontology or Ontology.load()
    types = _name_type_map(conn)
    suspects = []
    for h in visible_facts(conn):
        if h.predicate not in ont.predicates:
            continue
        exp_subj = predicate_type(h.predicate, "subject")
        exp_obj = predicate_type(h.predicate, "object")
        st = types.get(norm_name(h.subject))
        ot = types.get(norm_name(h.object))
        issues = []
        if st and exp_subj != "Concept" and st != exp_subj:
            issues.append(f"subject type {st} != expected {exp_subj}")
        if ot and exp_obj != "Concept" and ot != exp_obj:
            issues.append(f"object type {ot} != expected {exp_obj}")
        if issues:
            suspects.append({"fact_id": h.id, "subject": h.subject,
                             "predicate": h.predicate, "object": h.object,
                             "issues": issues})
    return suspects
