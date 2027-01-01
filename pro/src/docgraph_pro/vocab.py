# SPDX-License-Identifier: AGPL-3.0-or-later
"""Controlled vocabularies: load, version, link.

Loaders: CSV/TSV term sheets (term,aliases,type,broader,definition), SKOS/RDF
(rdflib: prefLabel/altLabel/broader/definition), XLSX (openpyxl, same columns).
A sheet with name/subject_type columns is a predicate sheet and extends the
extraction ontology (types, aliases, reasoning rules). Reloads create a new
version and supersede the previous one — append-only, time-travel intact.

Extraction binding (per source/job/document): open mode links extracted
entities to preferred terms and assigns vocabulary types; closed mode keeps
only relations whose subject is in the vocabulary (objects must match or be
literal values) and whose predicate is in the merged ontology.
"""

import csv
import io
import json
import re
from pathlib import Path

from .resolve import norm_name

_CACHE: dict[int, dict] = {}


def _split_aliases(s: str) -> list[str]:
    return [a.strip() for a in re.split(r"[;|]", s or "") if a.strip()]


def _rows_to_terms(rows: list[dict]) -> list[dict]:
    terms = []
    for r in rows:
        term = (r.get("term") or "").strip()
        if not term:
            continue
        terms.append({
            "term": term, "norm_term": norm_name(term),
            "aliases": _split_aliases(r.get("aliases")),
            "type": (r.get("type") or "Concept").strip() or "Concept",
            "broader": (r.get("broader") or "").strip() or None,
            "definition": (r.get("definition") or "").strip() or None,
            "source_uri": (r.get("source_uri") or "").strip() or None,
        })
    return terms


def _rows_to_preds(rows: list[dict]) -> list[dict]:
    preds = []
    for r in rows:
        name = re.sub(r"\s+", "_", (r.get("name") or "").strip().lower())
        if not name:
            continue
        preds.append({
            "name": name, "aliases": _split_aliases(r.get("aliases")),
            "subject_type": (r.get("subject_type") or "Concept").strip() or "Concept",
            "object_type": (r.get("object_type") or "Concept").strip() or "Concept",
            "transitive": (r.get("transitive") or "").strip().lower() in ("true", "1", "yes"),
            "symmetric": (r.get("symmetric") or "").strip().lower() in ("true", "1", "yes"),
            "inverse": (r.get("inverse") or "").strip() or None,
        })
    return preds


def _sheet_rows(header: list[str], rows) -> tuple[list[dict], bool]:
    header = [h.strip().lower() for h in header]
    dicts = [dict(zip(header, [str(c) if c is not None else "" for c in row])) for row in rows]
    is_pred = "name" in header and "subject_type" in header
    return dicts, is_pred


def parse_csv(path) -> tuple[list[dict], list[dict]]:
    text = Path(path).read_text(encoding="utf-8-sig")
    delim = "\t" if str(path).lower().endswith(".tsv") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows = list(reader)
    if not rows:
        return [], []
    dicts, is_pred = _sheet_rows(rows[0], rows[1:])
    return ([], _rows_to_preds(dicts)) if is_pred else (_rows_to_terms(dicts), [])


def parse_xlsx(path) -> tuple[list[dict], list[dict]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    header = [str(h) if h is not None else "" for h in next(it)]
    dicts, is_pred = _sheet_rows(header, it)
    wb.close()
    return ([], _rows_to_preds(dicts)) if is_pred else (_rows_to_terms(dicts), [])


def parse_skos(path) -> tuple[list[dict], list[dict]]:
    from rdflib import Graph
    from rdflib.namespace import SKOS

    g = Graph()
    g.parse(str(path))  # format guessed from extension (.ttl/.rdf/.nt)
    terms = []
    for s in set(g.subjects(SKOS.prefLabel, None)):
        pref = g.value(s, SKOS.prefLabel)
        if pref is None:
            continue
        broader = None
        b = g.value(s, SKOS.broader)
        if b is not None:
            bp = g.value(b, SKOS.prefLabel)
            broader = str(bp) if bp is not None else str(b)
        definition = g.value(s, SKOS.definition)
        terms.append({
            "term": str(pref), "norm_term": norm_name(str(pref)),
            "aliases": [str(o) for o in g.objects(s, SKOS.altLabel)],
            "type": "Concept", "broader": broader,
            "definition": str(definition) if definition is not None else None,
            "source_uri": str(s),
        })
    return terms, []


_PARSERS = {
    ".csv": parse_csv, ".tsv": parse_csv,
    ".xlsx": parse_xlsx,
    ".ttl": parse_skos, ".turtle": parse_skos, ".rdf": parse_skos,
    ".nt": parse_skos, ".n3": parse_skos,
}


def _insert_terms(conn, vocab_id: int, terms: list[dict]) -> None:
    for i in range(0, len(terms), 1000):
        chunk = terms[i : i + 1000]
        conn.execute(
            "INSERT INTO pro_vocab_terms(vocab_id, term, norm_term, aliases, type, "
            "broader, definition, source_uri) "
            "SELECT %s, t, n, string_to_array(a, '|'), ty, b, d, u "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[]) AS x(t, n, a, ty, b, d, u)",
            (vocab_id,
             [t["term"] for t in chunk], [t["norm_term"] for t in chunk],
             ["|".join(t["aliases"]) for t in chunk], [t["type"] for t in chunk],
             [t["broader"] for t in chunk], [t["definition"] for t in chunk],
             [t["source_uri"] for t in chunk]),
        )


def _insert_preds(conn, vocab_id: int, preds: list[dict]) -> None:
    for i in range(0, len(preds), 1000):
        chunk = preds[i : i + 1000]
        conn.execute(
            "INSERT INTO pro_vocab_predicates(vocab_id, name, aliases, subject_type, "
            "object_type, is_transitive, is_symmetric, inverse) "
            "SELECT %s, n, string_to_array(a, '|'), st, ot, tr::boolean, sy::boolean, inv "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[]) AS x(n, a, st, ot, tr, sy, inv)",
            (vocab_id,
             [p["name"] for p in chunk], ["|".join(p["aliases"]) for p in chunk],
             [p["subject_type"] for p in chunk], [p["object_type"] for p in chunk],
             [str(p["transitive"]).lower() for p in chunk],
             [str(p["symmetric"]).lower() for p in chunk],
             [p["inverse"] for p in chunk]),
        )


def _fetch_version_terms(conn, vid):
    return conn.execute(
        "SELECT term, norm_term, aliases, type, broader FROM pro_vocab_terms WHERE vocab_id = %s",
        (vid,),
    ).fetchall()


def _fetch_version_preds(conn, vid):
    return conn.execute(
        "SELECT name, aliases, subject_type, object_type, is_transitive, is_symmetric, inverse "
        "FROM pro_vocab_predicates WHERE vocab_id = %s", (vid,),
    ).fetchall()


def _diff_maps(old_terms, new_terms, old_preds, new_preds) -> dict:
    """Term rows: (term, norm, aliases_sorted, type, broader).
    Predicate rows: (name, aliases_sorted, subject_type, object_type, tr, sy, inv).
    Alias ADDITIONS are additive; removals and label/type/hierarchy/rule changes
    are structural."""
    ot = {r[1]: r for r in old_terms}
    nt = {r[1]: r for r in new_terms}
    op = {r[0]: r for r in old_preds}
    np = {r[0]: r for r in new_preds}
    terms_changed, aliases_added = [], []
    for k in ot.keys() & nt.keys():
        o, n = ot[k], nt[k]
        if o[0] != n[0] or o[3] != n[3] or o[4] != n[4] or set(o[2]) - set(n[2]):
            terms_changed.append(n[0])
        elif set(n[2]) - set(o[2]):
            aliases_added.append(n[0])
    preds_changed, pred_aliases_added = [], []
    for k in op.keys() & np.keys():
        o, n = op[k], np[k]
        if o[2:] != n[2:] or set(o[1]) - set(n[1]):
            preds_changed.append(n[0])
        elif set(n[1]) - set(o[1]):
            pred_aliases_added.append(n[0])
    return {
        "terms_added": [nt[k][0] for k in nt.keys() - ot.keys()],
        "terms_removed": [ot[k][0] for k in ot.keys() - nt.keys()],
        "terms_changed": terms_changed,
        "aliases_added": aliases_added,
        "preds_added": list(np.keys() - op.keys()),
        "preds_removed": list(op.keys() - np.keys()),
        "preds_changed": preds_changed,
        "pred_aliases_added": pred_aliases_added,
    }


def _diff_against_active(conn, name, terms, preds):
    active = active_by_name(conn, name)
    if not active:
        return "initial", _diff_maps([], [(t["term"], t["norm_term"], t["aliases"], t["type"],
                                           t["broader"]) for t in terms],
                                   [], [(p["name"], p["aliases"], p["subject_type"],
                                         p["object_type"], p["transitive"], p["symmetric"],
                                         p["inverse"]) for p in preds])
    new_terms = [(t["term"], t["norm_term"], sorted(t["aliases"]), t["type"], t["broader"])
                 for t in terms]
    old_terms = [(r[0], r[1], sorted(r[2] or []), r[3], r[4])
                 for r in _fetch_version_terms(conn, active["id"])]
    new_preds = [(p["name"], sorted(p["aliases"]), p["subject_type"], p["object_type"],
                  p["transitive"], p["symmetric"], p["inverse"]) for p in preds]
    old_preds = [(r[0], sorted(r[1] or []), r[2], r[3], r[4], r[5], r[6])
                 for r in _fetch_version_preds(conn, active["id"])]
    diff = _diff_maps(old_terms, new_terms, old_preds, new_preds)
    structural = (diff["terms_removed"] or diff["terms_changed"]
                  or diff["preds_removed"] or diff["preds_changed"])
    return ("structural" if structural else "additive"), diff


def validate_load(conn, name, terms, preds) -> dict:
    """Structural validation + change classification against the active version.
    Errors block activation; warnings inform; change_class drives the hybrid
    activation policy (additive auto-activates, structural needs approval)."""
    errors, warnings = [], []
    seen = {}
    for t in terms:
        if t["norm_term"] in seen:
            errors.append(f"duplicate preferred term: {t['term']}")
        seen[t["norm_term"]] = t
    alias_map = {}
    for t in terms:
        for a in t["aliases"]:
            na = norm_name(a)
            if na in seen and seen[na]["norm_term"] != t["norm_term"]:
                errors.append(f"alias '{a}' of '{t['term']}' collides with preferred "
                              f"label '{seen[na]['term']}'")
            if na in alias_map and alias_map[na] != t["norm_term"]:
                errors.append(f"ambiguous alias '{a}': '{alias_map[na]}' vs '{t['term']}'")
            alias_map[na] = t["norm_term"]
    labels = {t["term"] for t in terms}
    parent = {}
    for t in terms:
        if t["broader"]:
            if t["broader"] not in labels:
                warnings.append(f"broader '{t['broader']}' of '{t['term']}' not in this load")
            parent[t["term"]] = t["broader"]
    for start in parent:
        chain, cur = set(), start
        while cur in parent and cur not in chain:
            chain.add(cur)
            cur = parent[cur]
        if cur in chain:
            errors.append(f"hierarchy cycle at '{cur}'")
    pnames = {p["name"] for p in preds}
    palias = {}
    for p in preds:
        for a in p["aliases"]:
            na = norm_name(a)
            if na in palias and palias[na] != p["name"]:
                errors.append(f"predicate alias '{a}' ambiguous: {palias[na]} vs {p['name']}")
            palias[na] = p["name"]
        if p["inverse"] and p["inverse"] not in pnames:
            warnings.append(f"inverse '{p['inverse']}' of '{p['name']}' not in this sheet")
    change_class, diff = _diff_against_active(conn, name, terms, preds)
    return {"errors": errors, "warnings": warnings, "change_class": change_class, "diff": diff}


def load_vocabulary(conn, path, name: str | None = None, mode: str = "open",
                    predicates_path=None, activate: bool | None = None,
                    auto_additive: bool = True) -> dict:
    """Load a vocabulary file as a new version of `name` (default: file stem).

    Validation gates activation: errors -> 'rejected' (never activates);
    structural changes -> 'staged' for ontologist approval; additive changes
    auto-activate when auto_additive (hybrid policy). activate=True/False
    overrides (human approval / forced staging). Superseded versions are never
    deleted — rollback reactivates them."""
    p = Path(path)
    fmt = p.suffix.lower().lstrip(".")
    parser = _PARSERS.get(p.suffix.lower())
    if parser is None:
        raise SystemExit(f"unsupported vocabulary format: {p.suffix} "
                         "(csv/tsv/xlsx/ttl/rdf/nt)")
    terms, preds = parser(p)
    if predicates_path:
        pp = Path(predicates_path)
        pparser = _PARSERS.get(pp.suffix.lower())
        if pparser is None:
            raise SystemExit(f"unsupported predicate format: {pp.suffix}")
        _pt, ppred = pparser(pp)
        preds += ppred
    return _load_parsed(conn, name or p.stem, terms, preds, fmt, mode, activate, auto_additive)


def _load_parsed(conn, name, terms, preds, fmt, mode, activate, auto_additive) -> dict:
    from . import db

    report = validate_load(conn, name, terms, preds)
    if report["errors"]:
        status = "rejected"
    elif activate is True:
        status = "active"
    elif activate is False:
        status = "staged"
    elif report["change_class"] in ("initial", "additive") and auto_additive:
        status = "active"
    else:
        status = "staged"
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 FROM pro_vocabularies WHERE name = %s",
        (name,),
    ).fetchone()[0]
    vid = conn.execute(
        "INSERT INTO pro_vocabularies(name, version, format, mode, status, change_class, "
        "term_count, predicate_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (name, version, fmt, mode, status, report["change_class"], len(terms), len(preds)),
    ).fetchone()[0]
    _insert_terms(conn, vid, terms)
    _insert_preds(conn, vid, preds)
    conn.execute(
        "INSERT INTO pro_vocab_validations(vocab_id, passed, change_class, errors, warnings) "
        "VALUES (%s,%s,%s,%s::jsonb,%s::jsonb)",
        (vid, not report["errors"], report["change_class"],
         json.dumps(report["errors"]), json.dumps(report["warnings"])),
    )
    if status == "active":
        conn.execute(
            "UPDATE pro_vocabularies SET status = 'superseded', superseded_by = %s "
            "WHERE name = %s AND status = 'active' AND id <> %s",
            (vid, name, vid),
        )
    db.audit(conn, "vocab_load", {"name": name, "version": version, "terms": len(terms),
                                  "predicates": len(preds), "format": fmt, "status": status,
                                  "change_class": report["change_class"]}, "vocab")
    conn.commit()
    return {"name": name, "version": version, "id": vid, "format": fmt,
            "terms": len(terms), "predicates": len(preds),
            "status": status, "validation": report}


def approve_version(conn, vocab_id: int, actor: str = "ontologist") -> dict:
    from . import db

    row = conn.execute(
        "SELECT name, status FROM pro_vocabularies WHERE id = %s", (vocab_id,)
    ).fetchone()
    if not row:
        raise SystemExit(f"no vocabulary version {vocab_id}")
    if row[1] != "staged":
        raise SystemExit(f"version {vocab_id} is {row[1]}, not staged")
    conn.execute(
        "UPDATE pro_vocabularies SET status = 'superseded', superseded_by = %s "
        "WHERE name = %s AND status = 'active' AND id <> %s", (vocab_id, row[0], vocab_id))
    conn.execute("UPDATE pro_vocabularies SET status = 'active' WHERE id = %s", (vocab_id,))
    db.audit(conn, "vocab_approve", {"vocab_id": vocab_id, "name": row[0]}, actor)
    conn.commit()
    return {"vocab_id": vocab_id, "status": "active"}


def reject_version(conn, vocab_id: int, actor: str = "ontologist") -> dict:
    from . import db

    conn.execute("UPDATE pro_vocabularies SET status = 'rejected' WHERE id = %s AND status = 'staged'",
                 (vocab_id,))
    db.audit(conn, "vocab_reject", {"vocab_id": vocab_id}, actor)
    conn.commit()
    return {"vocab_id": vocab_id, "status": "rejected"}


def rollback(conn, name: str, actor: str = "ontologist") -> dict:
    """Reactivate the most recent superseded version (append-only governance:
    statuses transition, fact rows never change)."""
    from . import db

    current = conn.execute(
        "SELECT id FROM pro_vocabularies WHERE name = %s AND status = 'active'", (name,)
    ).fetchone()
    prev = conn.execute(
        "SELECT id, version FROM pro_vocabularies WHERE name = %s AND status = 'superseded' "
        "ORDER BY version DESC LIMIT 1", (name,)
    ).fetchone()
    if not prev:
        raise SystemExit(f"no superseded version to roll back to for '{name}'")
    if current:
        conn.execute(
            "UPDATE pro_vocabularies SET status = 'superseded', superseded_by = %s WHERE id = %s",
            (prev[0], current[0]))
    conn.execute("UPDATE pro_vocabularies SET status = 'active' WHERE id = %s", (prev[0],))
    db.audit(conn, "vocab_rollback", {"name": name, "reactivated": prev[0],
                                      "version": prev[1]}, actor)
    conn.commit()
    return {"name": name, "active_version": prev[1], "vocab_id": prev[0]}


def version_diff(conn, vocab_id: int) -> dict:
    """Diff this version against the current active one (for staged review)."""
    row = conn.execute("SELECT name FROM pro_vocabularies WHERE id = %s", (vocab_id,)).fetchone()
    if not row:
        raise SystemExit(f"no vocabulary version {vocab_id}")
    active = active_by_name(conn, row[0])
    old_terms = _fetch_version_terms(conn, active["id"]) if active and active["id"] != vocab_id else []
    old_preds = _fetch_version_preds(conn, active["id"]) if active and active["id"] != vocab_id else []
    new_terms = [(r[0], r[1], sorted(r[2] or []), r[3], r[4])
                 for r in _fetch_version_terms(conn, vocab_id)]
    new_preds = [(r[0], sorted(r[1] or []), r[2], r[3], r[4], r[5], r[6])
                 for r in _fetch_version_preds(conn, vocab_id)]
    old_terms = [(r[0], r[1], sorted(r[2] or []), r[3], r[4]) for r in old_terms]
    old_preds = [(r[0], sorted(r[1] or []), r[2], r[3], r[4], r[5], r[6]) for r in old_preds]
    return _diff_maps(old_terms, new_terms, old_preds, new_preds)


def list_versions(conn, name: str | None = None) -> list[dict]:
    sql = ("SELECT v.id, v.name, v.version, v.status, v.change_class, v.mode, v.term_count, "
           "v.predicate_count, v.format, v.loaded_at, val.passed, val.errors, val.warnings "
           "FROM pro_vocabularies v LEFT JOIN pro_vocab_validations val ON val.vocab_id = v.id ")
    params = ()
    if name:
        sql += "WHERE v.name = %s "
        params = (name,)
    sql += "ORDER BY v.name, v.version"
    return [{"id": i, "name": n, "version": ver, "status": st, "change_class": cc,
             "mode": m, "terms": tc, "predicates": pc, "format": f,
             "loaded_at": at.isoformat(), "passed": p, "errors": e or [], "warnings": w or []}
            for i, n, ver, st, cc, m, tc, pc, f, at, p, e, w in conn.execute(sql, params).fetchall()]


def impact_analysis(conn, vocab_id: int, sample: int = 200,
                    budget_tokens: int | None = None) -> dict:
    """What changes if this version activates: affected documents, estimated
    re-ingestion tokens (from measured cost attribution), and a dry-run relink
    on a fact sample."""
    row = conn.execute(
        "SELECT name, version, status FROM pro_vocabularies WHERE id = %s", (vocab_id,)
    ).fetchone()
    if not row:
        raise SystemExit(f"no vocabulary version {vocab_id}")
    diff = version_diff(conn, vocab_id)
    active = active_by_name(conn, row[0])
    surfaces = set(diff["terms_removed"]) | set(diff["terms_changed"])
    if active and active["id"] != vocab_id:
        for term, _n, aliases, _t, _b in _fetch_version_terms(conn, active["id"]):
            if term in surfaces:
                surfaces.add(term)
                surfaces.update(aliases or [])
    surfaces = sorted(surfaces)
    affected = 0
    sample_relinks = 0
    sample_size = 0
    if surfaces:
        affected = conn.execute(
            "SELECT count(DISTINCT doc_id) FROM pro_facts WHERE subject = ANY(%s) OR object = ANY(%s)",
            (surfaces, surfaces),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT id, subject, object FROM pro_facts WHERE subject = ANY(%s) OR object = ANY(%s) "
            "ORDER BY id DESC LIMIT %s", (surfaces, surfaces, sample),
        ).fetchall()
        new_terms = {r[1]: r for r in _fetch_version_terms(conn, vocab_id)}
        new_aliases = {}
        for r in new_terms.values():
            for a in r[2] or []:
                new_aliases.setdefault(norm_name(a), r)
        for _fid, s, o in rows:
            sample_size += 1
            for name in (s, o):
                n = norm_name(name)
                hit = new_terms.get(n) or new_aliases.get(n)
                if hit and hit[0] != name:
                    sample_relinks += 1
                    break
    avg_row = conn.execute(
        "SELECT avg(t) FROM (SELECT sum(total_tokens) AS t FROM pro_doc_usage "
        "WHERE at > now() - interval '30 days' GROUP BY doc_id) x"
    ).fetchone()[0]
    avg_tokens = int(avg_row) if avg_row else 10000
    estimated = affected * avg_tokens
    return {"vocab_id": vocab_id, "name": row[0], "version": row[1], "status": row[2],
            "diff": diff, "affected_docs": affected, "avg_tokens_per_doc": avg_tokens,
            "estimated_tokens": estimated, "budget_tokens": budget_tokens,
            "budget_ok": budget_tokens is None or estimated <= budget_tokens,
            "sample_size": sample_size, "sample_relinks": sample_relinks}


def canary_report(conn, vocab_id: int) -> dict:
    """Quality of documents ingested under a specific (canary) version vs the
    baseline, with Wilson-bounded verdicts (small samples never over-promote)."""
    from .improve import _wilson_upper

    docs = [r[0] for r in conn.execute(
        "SELECT id FROM pro_documents WHERE vocab_version = %s", (vocab_id,)
    ).fetchall()]
    if not docs:
        return {"vocab_id": vocab_id, "n_canary": 0, "verdict": "hold",
                "reason": "no canary documents yet"}

    def _stats(doc_ids):
        if not doc_ids:
            return None
        row = conn.execute(
            "SELECT count(*), avg(gate_rate), avg(verified_rate), avg(mean_conf) "
            "FROM pro_doc_metrics WHERE kind = 'ingest' AND doc_id = ANY(%s)",
            (doc_ids,),
        ).fetchone()
        n, gate, ver, conf = row
        if not n:
            return None
        verified_n = conn.execute(
            "SELECT count(*) FROM pro_doc_metrics WHERE kind = 'ingest' AND doc_id = ANY(%s) "
            "AND verified_rate IS NOT NULL", (doc_ids,),
        ).fetchone()[0]
        return {"n": n, "gate_rate": float(gate or 0), "verified_rate": float(ver or 0),
                "mean_conf": float(conf or 0), "verified_n": verified_n}

    canary = _stats(docs)
    types = [r[0] for r in conn.execute(
        "SELECT DISTINCT doc_type FROM pro_documents WHERE id = ANY(%s)", (docs,)
    ).fetchall()]
    baseline_docs = [r[0] for r in conn.execute(
        "SELECT id FROM pro_documents WHERE (vocab_version IS NULL OR vocab_version <> %s) "
        "AND doc_type = ANY(%s) ORDER BY ingested_at DESC LIMIT 500",
        (vocab_id, types),
    ).fetchall()]
    baseline = _stats(baseline_docs)
    verdict, reason = "hold", "insufficient evidence"
    if canary and baseline and canary["verified_n"] >= 5 and baseline["verified_n"] >= 5:
        cu = _wilson_upper(canary["verified_rate"] * canary["verified_n"], canary["verified_n"])
        bl = baseline["verified_rate"]
        if cu < bl - 0.05:
            verdict, reason = "rollback", "canary verified-rate confidently below baseline"
        elif canary["verified_rate"] > bl + 0.05:
            verdict, reason = "promote", "canary verified-rate above baseline"
        else:
            reason = "canary comparable to baseline"
    return {"vocab_id": vocab_id, "n_canary": len(docs), "canary": canary,
            "baseline": baseline, "verdict": verdict, "reason": reason}


# ---- self-correcting loop: signals -> proposals -> approval -> new version ----

def record_signals(conn, vocab_name: str, doc_type: str | None,
                   oov_hits: dict, fuzzy_hits: list) -> None:
    """Accumulate out-of-vocabulary surfaces and fuzzy-link evidence from one
    document. Called by the write path; upserts keep it cheap at scale."""
    if oov_hits:
        conn.executemany(
            "INSERT INTO pro_vocab_oov(vocab_name, surface, norm_surface, role, "
            "doc_type, hits, sample_evidence) VALUES (%s,%s,%s,%s,%s,1,%s) "
            "ON CONFLICT (vocab_name, norm_surface, role) DO UPDATE SET "
            "hits = pro_vocab_oov.hits + 1, last_seen = now(), "
            "doc_type = EXCLUDED.doc_type, sample_evidence = EXCLUDED.sample_evidence",
            [(vocab_name, surface, norm_name(surface), role, doc_type, ev[:500])
             for (surface, role), ev in oov_hits.items()],
        )
    for surface, target in fuzzy_hits:
        conn.execute(
            "INSERT INTO pro_vocab_proposals(vocab_name, kind, surface, target_term, "
            "reason, hits) VALUES (%s,'new_alias',%s,%s,'fuzzy link during ingestion',1) "
            "ON CONFLICT (vocab_name, kind, surface, target_term) DO UPDATE SET "
            "hits = pro_vocab_proposals.hits + 1 "
            "WHERE pro_vocab_proposals.status = 'pending'",
            (vocab_name, surface, target),
        )


def mine_proposals(conn, vocab_name: str | None = None, min_count: int = 3) -> int:
    """Turn accumulated OOV demand into reviewable proposals: surfaces similar
    to an existing term become alias proposals, novel surfaces become new-term
    proposals. Concentrated rejects on a linked term flag it for review."""
    names = [vocab_name] if vocab_name else [
        r[0] for r in conn.execute(
            "SELECT DISTINCT vocab_name FROM pro_vocab_oov").fetchall()]
    created = 0
    for name in names:
        active = active_by_name(conn, name)
        if not active:
            continue
        cache = vocab_cache(conn, active["id"])
        rows = conn.execute(
            "SELECT surface, norm_surface, hits, sample_evidence, doc_type "
            "FROM pro_vocab_oov WHERE vocab_name = %s AND hits >= %s",
            (name, min_count),
        ).fetchall()
        for surface, norm, hits, ev, dtype in rows:
            exists = conn.execute(
                "SELECT 1 FROM pro_vocab_proposals WHERE vocab_name = %s "
                "AND surface = %s AND status IN ('pending', 'approved', 'applied')",
                (name, surface),
            ).fetchone()
            if exists or norm in cache["terms"] or norm in cache["aliases"]:
                continue
            best, best_sim = None, 0.0
            for tnorm, row in cache["terms"].items():
                sim = _similarity(norm, tnorm)
                if sim > best_sim:
                    best, best_sim = row["term"], sim
            if best and best_sim >= 0.75:
                kind, target, ptype = "new_alias", best, None
                reason = f"OOV surface resembles '{best}' (similarity {best_sim:.2f})"
            else:
                kind, target, ptype = "new_term", None, "Concept"
                reason = f"novel surface seen {hits}x (doc_type {dtype or 'unknown'})"
            conn.execute(
                "INSERT INTO pro_vocab_proposals(vocab_name, kind, surface, target_term, "
                "proposed_type, reason, evidence, hits) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s) "
                "ON CONFLICT (vocab_name, kind, surface, target_term) DO NOTHING",
                (name, kind, surface, target, ptype, reason,
                 json.dumps({"sample_evidence": (ev or "")[:300], "doc_type": dtype}), hits),
            )
            created += 1
        # mislink detection: linked terms whose facts are predominantly rejected
        bad = conn.execute(
            "SELECT l.term, count(*) AS n, "
            "count(*) FILTER (WHERE r.action = 'rejected') AS rej "
            "FROM pro_vocab_links l JOIN pro_reviews r ON r.fact_id = l.fact_id "
            "WHERE l.vocab_id = %s GROUP BY l.term "
            "HAVING count(*) FILTER (WHERE r.action = 'rejected') >= 3 "
            "AND count(*) FILTER (WHERE r.action = 'rejected')::float / count(*) >= 0.5",
            (active["id"],),
        ).fetchall()
        for subject, n, rej in bad:
            conn.execute(
                "INSERT INTO pro_vocab_proposals(vocab_name, kind, surface, target_term, "
                "reason, evidence, hits) VALUES (%s,'review_term',%s,%s,"
                "'linked facts predominantly rejected — possible mislink or bad alias',%s::jsonb,%s) "
                "ON CONFLICT (vocab_name, kind, surface, target_term) DO NOTHING",
                (name, subject, subject, json.dumps({"facts": n, "rejected": rej}), rej),
            )
            created += 1
    conn.commit()
    return created


def _similarity(a: str, b: str) -> float:
    """Trigram-style overlap coefficient (no DB round-trip; cache-friendly)."""
    ta = {a[i:i + 3] for i in range(len(a) - 2)}
    tb = {b[i:i + 3] for i in range(len(b) - 2)}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def list_proposals(conn, vocab_name: str | None = None, status: str = "pending") -> list[dict]:
    sql = ("SELECT id, vocab_name, kind, surface, target_term, proposed_type, reason, "
           "evidence, hits, status, created_at FROM pro_vocab_proposals ")
    cond, params = [], []
    if vocab_name:
        cond.append("vocab_name = %s")
        params.append(vocab_name)
    if status:
        cond.append("status = %s")
        params.append(status)
    if cond:
        sql += "WHERE " + " AND ".join(cond) + " "
    sql += "ORDER BY hits DESC, id"
    return [{"id": i, "vocab_name": vn, "kind": k, "surface": s, "target_term": tt,
             "proposed_type": pt, "reason": r, "evidence": e, "hits": h, "status": st,
             "created_at": at.isoformat()}
            for i, vn, k, s, tt, pt, r, e, h, st, at in conn.execute(sql, tuple(params)).fetchall()]


def decide_proposal(conn, proposal_id: int, approve: bool, actor: str = "ontologist") -> dict:
    from . import db

    status = "approved" if approve else "rejected"
    row = conn.execute(
        "UPDATE pro_vocab_proposals SET status = %s, decided_at = now(), actor = %s "
        "WHERE id = %s AND status = 'pending' RETURNING id",
        (status, actor, proposal_id),
    ).fetchone()
    if not row:
        raise SystemExit(f"no pending proposal {proposal_id}")
    db.audit(conn, "vocab_proposal_" + status, {"proposal_id": proposal_id}, actor)
    conn.commit()
    return {"proposal_id": proposal_id, "status": status}


def apply_proposals(conn, vocab_name: str, actor: str = "ontologist",
                    auto_additive: bool = True) -> dict:
    """Build a new vocabulary version from the active one plus approved
    proposals (new terms/aliases). Additive by construction -> auto-activates
    under the hybrid policy; review_term proposals are left for humans."""
    active = active_by_name(conn, vocab_name)
    if not active:
        raise SystemExit(f"no active vocabulary '{vocab_name}'")
    approved = conn.execute(
        "SELECT id, kind, surface, target_term, proposed_type FROM pro_vocab_proposals "
        "WHERE vocab_name = %s AND status = 'approved' AND kind IN ('new_term', 'new_alias')",
        (vocab_name,),
    ).fetchall()
    if not approved:
        return {"name": vocab_name, "applied": 0, "status": "no approved proposals"}
    terms = {}
    for term, norm, aliases, ty, broader in _fetch_version_terms(conn, active["id"]):
        terms[norm] = {"term": term, "norm_term": norm, "aliases": list(aliases or []),
                       "type": ty, "broader": broader, "definition": None, "source_uri": None}
    applied_ids = []
    for pid, kind, surface, target, ptype in approved:
        if kind == "new_alias" and target:
            trow = next((t for t in terms.values() if t["term"] == target), None)
            if trow and surface not in trow["aliases"]:
                trow["aliases"].append(surface)
                applied_ids.append(pid)
        elif kind == "new_term":
            norm = norm_name(surface)
            if norm not in terms:
                terms[norm] = {"term": surface, "norm_term": norm, "aliases": [],
                               "type": ptype or "Concept", "broader": None,
                               "definition": None, "source_uri": None}
                applied_ids.append(pid)
    preds = [{"name": r[0], "aliases": list(r[1] or []), "subject_type": r[2],
              "object_type": r[3], "transitive": r[4], "symmetric": r[5], "inverse": r[6]}
             for r in _fetch_version_preds(conn, active["id"])]
    result = _load_parsed(conn, vocab_name, list(terms.values()), preds, "proposals",
                          active["mode"], None, auto_additive)
    if applied_ids:
        conn.execute(
            "UPDATE pro_vocab_proposals SET status = 'applied', decided_at = now() "
            "WHERE id = ANY(%s)", (applied_ids,))
        conn.commit()
    result["applied"] = len(applied_ids)
    return result


def relink_facts(conn, vocab_id: int, limit: int = 5000) -> int:
    """Cheap append-only correction pass: facts whose subject/object matches a
    changed surface get corrected copies (supersedes pointer, new canonical
    form, vector copied) — no LLM cost. Old rows stay for time travel."""
    from . import db

    diff = version_diff(conn, vocab_id)
    surfaces = set(diff["terms_removed"]) | set(diff["terms_changed"])
    if not surfaces:
        return 0
    new_terms = {r[1]: r for r in _fetch_version_terms(conn, vocab_id)}
    new_aliases = {}
    for r in new_terms.values():
        for a in r[2] or []:
            new_aliases.setdefault(norm_name(a), r)
    rows = conn.execute(
        "SELECT id, doc_id, subject, predicate, object, evidence, valid_from, valid_to, "
        "confidence, evidence_offset, section FROM pro_facts "
        "WHERE (subject = ANY(%s) OR object = ANY(%s)) AND status <> 'rejected' "
        "AND supersedes IS NULL ORDER BY id LIMIT %s",
        (sorted(surfaces), sorted(surfaces), limit),
    ).fetchall()
    corrected = 0
    for fid, did, s, p, o, ev, vf, vt, conf, off, sec in rows:
        ns = new_terms.get(norm_name(s)) or new_aliases.get(norm_name(s))
        no = new_terms.get(norm_name(o)) or new_aliases.get(norm_name(o))
        new_s = ns[0] if ns else s
        new_o = no[0] if no else o
        if new_s == s and new_o == o:
            continue
        new_id = conn.execute(
            "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, "
            "valid_from, valid_to, status, supersedes, confidence, evidence_offset, section) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'accepted',%s,%s,%s,%s) RETURNING id",
            (did, new_s, p, new_o, ev, vf, vt, fid, conf, off, sec),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO pro_fact_vectors(fact_id, vec) SELECT %s, vec FROM pro_fact_vectors "
            "WHERE fact_id = %s ON CONFLICT (fact_id) DO NOTHING", (new_id, fid))
        corrected += 1
    db.audit(conn, "vocab_relink", {"vocab_id": vocab_id, "corrected": corrected}, "vocab")
    conn.commit()
    return corrected


def orchestrate_reingest(conn, settings, vocab_id: int, budget_tokens: int | None = None,
                         actor: str = "ontologist", force_reextract: bool = False) -> dict:
    """Apply a vocabulary change to existing documents: pure linking changes use
    the cheap relink pass; predicate/schema changes (or force_reextract) queue a
    budgeted re-ingestion using measured tokens/doc. Over budget -> staged for
    approval, never silently spent."""
    from . import db, queue

    impact = impact_analysis(conn, vocab_id, budget_tokens=budget_tokens)
    schema_change = bool(impact["diff"]["preds_added"] or impact["diff"]["preds_removed"]
                         or impact["diff"]["preds_changed"])
    if not schema_change and not force_reextract:
        relinked = relink_facts(conn, vocab_id)
        return {**impact, "mode": "relink", "relinked": relinked, "queued": 0}
    if not impact["budget_ok"]:
        return {**impact, "mode": "staged", "relinked": 0, "queued": 0,
                "reason": "estimated tokens exceed budget — approve with a larger budget"}
    row = conn.execute("SELECT name FROM pro_vocabularies WHERE id = %s", (vocab_id,)).fetchone()
    paths = [r[0] for r in conn.execute(
        "SELECT DISTINCT q.path FROM pro_queue q JOIN pro_facts f ON f.doc_id = q.doc_id "
        "WHERE f.subject = ANY(%s) OR f.object = ANY(%s)",
        (sorted(set(impact["diff"]["terms_removed"]) | set(impact["diff"]["terms_changed"])),) * 2,
    ).fetchall()]
    queued = 0
    if paths:
        r = queue.enqueue(paths, settings, force=True, label=f"vocab-reingest:{row[0]}",
                          vocab_name=row[0], vocab_version=vocab_id)
        queued = r["enqueued"]
    db.audit(conn, "vocab_reingest", {"vocab_id": vocab_id, "queued": queued,
                                      "estimated_tokens": impact["estimated_tokens"]}, actor)
    conn.commit()
    return {**impact, "mode": "reextract", "relinked": 0, "queued": queued}


def active_vocabularies(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, version, mode, term_count, predicate_count, format, loaded_at "
        "FROM pro_vocabularies WHERE status = 'active' ORDER BY name"
    ).fetchall()
    return [{"id": i, "name": n, "version": v, "mode": m, "terms": tc,
             "predicates": pc, "format": f, "loaded_at": at.isoformat()}
            for i, n, v, m, tc, pc, f, at in rows]


def active_by_name(conn, name: str) -> dict | None:
    row = conn.execute(
        "SELECT id, mode, version FROM pro_vocabularies "
        "WHERE name = %s AND status = 'active' ORDER BY version DESC LIMIT 1",
        (name,),
    ).fetchone()
    return {"id": row[0], "mode": row[1], "version": row[2]} if row else None


def vocab_cache(conn, vocab_id: int) -> dict:
    """Per-process cache; a loaded version is immutable so this never stale."""
    cached = _CACHE.get(vocab_id)
    if cached is not None:
        return cached
    terms = {}
    aliases = {}
    for tid, term, norm, alts, ty, defn in conn.execute(
        "SELECT id, term, norm_term, aliases, type, definition "
        "FROM pro_vocab_terms WHERE vocab_id = %s",
        (vocab_id,),
    ).fetchall():
        row = {"id": tid, "term": term, "type": ty, "definition": defn}
        terms[norm] = row
        for a in alts or []:
            aliases.setdefault(norm_name(a), row)
    preds = {}
    pred_aliases = {}
    for name, alts, st, ot, tr, sy, inv in conn.execute(
        "SELECT name, aliases, subject_type, object_type, is_transitive, is_symmetric, inverse "
        "FROM pro_vocab_predicates WHERE vocab_id = %s", (vocab_id,),
    ).fetchall():
        row = {"name": name, "subject_type": st, "object_type": ot,
               "transitive": tr, "symmetric": sy, "inverse": inv}
        preds[name] = row
        for a in alts or []:
            pred_aliases.setdefault(norm_name(a), name)
            pred_aliases.setdefault(re.sub(r"\s+", "_", a.strip().lower()), name)
    cached = {"terms": terms, "aliases": aliases, "preds": preds, "pred_aliases": pred_aliases}
    _CACHE[vocab_id] = cached
    return cached


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def link_term(conn, vocab_id: int, name: str, fuzzy_threshold: float = 0.85,
              context: str | None = None, embedder=None,
              emb_high: float = 0.80, emb_low: float = 0.55):
    """(canonical, type, matched, via) — exact term/alias, unambiguous trigram,
    then embedding disambiguation with ABSTENTION: when trigram candidates are
    ambiguous, rank them by embedding similarity of the mention-in-context vs
    term label+definition. Confident top -> link ('embedding'); middling ->
    abstain (matched=False, via='abstain') so the surface goes to OOV/review
    instead of being silently mislinked. Without an embedder, trigram-only."""
    c = vocab_cache(conn, vocab_id)
    n = norm_name(name)
    if not n:
        return name, "Concept", False, "none"
    row = c["terms"].get(n) or c["aliases"].get(n)
    if row:
        return row["term"], row["type"], True, "exact"
    cands = conn.execute(
        "SELECT term, type, similarity(term, %s) AS sim FROM pro_vocab_terms "
        "WHERE vocab_id = %s AND term %% %s ORDER BY sim DESC LIMIT 5",
        (name, vocab_id, name),
    ).fetchall()
    if cands and cands[0][2] >= fuzzy_threshold and (
            len(cands) == 1 or cands[0][2] - cands[1][2] >= 0.1):
        return cands[0][0], cands[0][1], True, "fuzzy"
    if embedder is not None and cands:
        from .embeddings import embed_cached, text_sha

        mention = f"{name}. {context}" if context else name
        texts = [mention] + [
            f"{t[0]}. {(c['terms'].get(norm_name(t[0]), {}).get('definition') or '')}".strip()
            for t in cands
        ]
        vecs = embed_cached(conn, embedder, texts, 64)
        mv = vecs[text_sha(mention)]
        scores = [_cosine(mv, vecs[text_sha(t)]) for t in texts[1:]]
        best_i = max(range(len(scores)), key=lambda i: scores[i])
        if scores[best_i] >= emb_high:
            return cands[best_i][0], cands[best_i][1], True, "embedding"
        if scores[best_i] >= emb_low:
            return name, "Concept", False, "abstain"
    if cands and cands[0][2] >= fuzzy_threshold:
        return cands[0][0], cands[0][1], True, "fuzzy"
    return name, "Concept", False, "none"


def reference_context(conn, text: str, limit: int = 8) -> str | None:
    """Compact reference knowledge for the extraction prompt: canonical names,
    types and definitions of vocabulary terms mentioned in the text, plus
    bounded 1-hop reference-graph relations. None when nothing matches."""
    from . import reference

    low = text.lower()
    lines, seen = [], set()
    for v in active_vocabularies(conn):
        c = vocab_cache(conn, v["id"])
        for norm, row in c["terms"].items():
            if len(norm) >= 3 and norm in low and row["term"] not in seen:
                seen.add(row["term"])
                defn = (row.get("definition") or "")[:120]
                lines.append(f"- {row['term']} ({row['type']})" + (f": {defn}" if defn else ""))
            if len(lines) >= limit:
                break
        if len(lines) >= limit:
            break
    rels = []
    for g in reference.list_graphs(conn):
        if g["status"] != "active":
            continue
        for term in list(seen)[:limit]:
            for t in (reference.entity_neighborhood(conn, g["name"], term) or [])[:3]:
                rels.append(f"- {t['subject']} —{t['predicate']}→ {t['object']}")
                if len(rels) >= limit:
                    break
            if len(rels) >= limit:
                break
        if len(rels) >= limit:
            break
    if not lines and not rels:
        return None
    out = ("Reference knowledge (use these canonical names and types when the "
           "text refers to them):")
    if lines:
        out += "\n" + "\n".join(lines)
    if rels:
        out += "\nKnown relations:\n" + "\n".join(rels)
    return out


def merge_ontology(conn, ont):
    """Extend an Ontology with every active vocabulary's predicates/types/
    aliases/rules. Called where the pipeline loads the ontology."""
    from .ontology import Ontology

    preds = list(ont.predicates)
    types = list(ont.entity_types)
    aliases = dict(ont.aliases)
    pred_types = dict(ont.pred_types)
    transitive = set(ont.transitive)
    symmetric = set(ont.symmetric)
    inverse = dict(ont.inverse)
    for v in active_vocabularies(conn):
        c = vocab_cache(conn, v["id"])
        for name, row in c["preds"].items():
            if name not in preds:
                preds.append(name)
            pred_types[name] = (row["subject_type"], row["object_type"])
            if row["transitive"]:
                transitive.add(name)
            if row["symmetric"]:
                symmetric.add(name)
            if row["inverse"]:
                inverse[name] = row["inverse"]
            for a in c["pred_aliases"]:
                if c["pred_aliases"][a] == name:
                    aliases.setdefault(a, name)
            for t in (row["subject_type"], row["object_type"]):
                if t not in types:
                    types.append(t)
    return Ontology(
        predicates=tuple(preds), entity_types=tuple(types), aliases=aliases,
        pred_types=pred_types, transitive=frozenset(transitive),
        symmetric=frozenset(symmetric), inverse=inverse,
    )


def search_terms(conn, name: str, q: str = "", limit: int = 50, offset: int = 0):
    v = active_by_name(conn, name)
    if not v:
        return None
    if q:
        rows = conn.execute(
            "SELECT term, aliases, type, broader, definition FROM pro_vocab_terms "
            "WHERE vocab_id = %s AND (term ILIKE %s OR array_to_string(aliases, ' ') ILIKE %s) "
            "ORDER BY term LIMIT %s OFFSET %s",
            (v["id"], f"%{q}%", f"%{q}%", limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT term, aliases, type, broader, definition FROM pro_vocab_terms "
            "WHERE vocab_id = %s ORDER BY term LIMIT %s OFFSET %s",
            (v["id"], limit, offset),
        ).fetchall()
    return [{"term": t, "aliases": a or [], "type": ty, "broader": b, "definition": d}
            for t, a, ty, b, d in rows]
