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


def load_vocabulary(conn, path, name: str | None = None, mode: str = "open",
                    predicates_path=None) -> dict:
    """Load a vocabulary file as a new version of `name` (default: file stem).
    The previous active version is superseded, never deleted."""
    from . import db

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
    name = name or p.stem
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 FROM pro_vocabularies WHERE name = %s",
        (name,),
    ).fetchone()[0]
    vid = conn.execute(
        "INSERT INTO pro_vocabularies(name, version, format, mode, term_count, predicate_count) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
        (name, version, fmt, mode, len(terms), len(preds)),
    ).fetchone()[0]
    _insert_terms(conn, vid, terms)
    _insert_preds(conn, vid, preds)
    conn.execute(
        "UPDATE pro_vocabularies SET status = 'superseded', superseded_by = %s "
        "WHERE name = %s AND status = 'active' AND id <> %s",
        (vid, name, vid),
    )
    db.audit(conn, "vocab_load", {"name": name, "version": version, "terms": len(terms),
                                  "predicates": len(preds), "format": fmt}, "vocab")
    conn.commit()
    return {"name": name, "version": version, "id": vid, "format": fmt,
            "terms": len(terms), "predicates": len(preds)}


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
    for tid, term, norm, alts, ty in conn.execute(
        "SELECT id, term, norm_term, aliases, type FROM pro_vocab_terms WHERE vocab_id = %s",
        (vocab_id,),
    ).fetchall():
        row = {"id": tid, "term": term, "type": ty}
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


def link_term(conn, vocab_id: int, name: str, fuzzy_threshold: float = 0.85):
    """(canonical, type, matched, via) — exact term, alias, then trigram fuzzy."""
    c = vocab_cache(conn, vocab_id)
    n = norm_name(name)
    if not n:
        return name, "Concept", False, "none"
    row = c["terms"].get(n) or c["aliases"].get(n)
    if row:
        return row["term"], row["type"], True, "exact"
    r = conn.execute(
        "SELECT term, type, similarity(term, %s) AS sim FROM pro_vocab_terms "
        "WHERE vocab_id = %s AND term %% %s ORDER BY sim DESC LIMIT 1",
        (name, vocab_id, name),
    ).fetchone()
    if r and r[2] >= fuzzy_threshold:
        return r[0], r[1], True, "fuzzy"
    return name, "Concept", False, "none"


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
