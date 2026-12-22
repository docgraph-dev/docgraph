"""Parallel, incremental, cached ingestion.

Speed design:
- one global thread pool caps LLM concurrency across ALL chunks of ALL docs
- unchanged files (sha256 already stored) are skipped without any LLM call
- overlapping-chunk duplicates are deduplicated before write
- facts are inserted in a single unnest round-trip; embeddings are batched
  and cached by content hash, so re-ingestion never re-embeds identical text
- supersession is append-only: new facts link `supersedes` to the facts they
  replace; old rows are never mutated
"""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import json

from docgraph import extract, parse
from docgraph.models import ChunkExtraction, DocMeta

from . import confidence, db, resolve
from .config import Settings
from .embeddings import Embedder, embed_cached, get_embedder, text_sha

SUFFIXES = {".md", ".txt", ".pdf", ".docx", ".html", ".htm", ".eml", ".pptx", ".xlsx"}


@dataclass
class IngestReport:
    path: str
    doc_id: str | None = None
    status: str = "ingested"  # ingested | skipped | failed
    facts: int = 0
    reason: str | None = None
    seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


def collect_paths(paths: list[str], recursive: bool) -> list[Path]:
    out: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            if not recursive:
                raise SystemExit(f"{p} is a directory; pass --recursive to ingest it.")
            out.extend(sorted(q for q in p.rglob("*") if q.suffix.lower() in SUFFIXES))
        elif p.suffix.lower() in SUFFIXES:
            out.append(p)
        else:
            raise SystemExit(f"Unsupported file type: {p}")
    return out


def _retry_llm(llm, text, schema, system):
    try:
        return llm(text, schema, system)
    except Exception:
        time.sleep(0.5)
        return llm(text, schema, system)


def _extract_chunk(llm, ch: str, doc_type: str) -> ChunkExtraction:
    x = _retry_llm(
        llm,
        ch,
        ChunkExtraction,
        f"Extract entities and relations from this {doc_type} document. "
        "Every relation must carry a verbatim evidence quote from the text.",
    )
    nch = extract.norm(ch)
    x.relations = [r for r in x.relations if extract.norm(r.evidence) in nch]
    return x


def _superseded_doc_ids(conn, doc_id: str, meta: DocMeta) -> list[str]:
    ids: set[str] = set()
    for ref in meta.supersedes:
        like = f"%{ref}%"
        for (old,) in conn.execute(
            "SELECT id FROM pro_documents WHERE id != %s AND (title ILIKE %s OR meta::text ILIKE %s)",
            (doc_id, like, like),
        ).fetchall():
            ids.add(old)
    return sorted(ids)


def _link_supersedes(conn, old_doc_ids: list[str], subject: str, predicate: str) -> int | None:
    if not old_doc_ids:
        return None
    row = conn.execute(
        "SELECT id FROM pro_facts WHERE doc_id = ANY(%s) AND subject = %s "
        "AND predicate = %s AND status <> 'rejected' ORDER BY id DESC LIMIT 1",
        (old_doc_ids, subject, predicate),
    ).fetchone()
    return row[0] if row else None


def ingest_paths(
    paths: list[str],
    settings: Settings,
    *,
    force: bool = False,
    recursive: bool = False,
    embedder: Embedder | None = None,
    llm=None,
    progress=None,
) -> list[IngestReport]:
    llm = llm or extract._llm
    files = collect_paths(paths, recursive)
    reports: list[IngestReport] = []
    started: dict[str, float] = {}

    def note(stage: str, done: int, total: int) -> None:
        if progress:
            progress(stage, done, total)

    with db.connection(settings) as conn:
        pending: list[tuple[Path, str, str, str]] = []
        for i, p in enumerate(files, 1):
            note("parse", i, len(files))
            t0 = time.perf_counter()
            try:
                md, sha = parse.parse(str(p))
            except SystemExit as e:
                reports.append(IngestReport(str(p), status="failed", reason=str(e)))
                continue
            doc_id = f"doc:{sha[:12]}"
            started[doc_id] = t0
            if not force and conn.execute(
                "SELECT 1 FROM pro_documents WHERE sha256 = %s", (sha,)
            ).fetchone():
                reports.append(
                    IngestReport(str(p), doc_id, "skipped", reason="unchanged (sha256)")
                )
                continue
            pending.append((p, md, sha, doc_id))

        if not pending:
            return reports

        emb = embedder or get_embedder(settings)
        predicates = confidence.load_predicates()

        with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
            note("metadata", 0, len(pending))
            meta_futs = {
                doc_id: pool.submit(
                    _retry_llm,
                    llm,
                    md[:4000] + "\n[...]\n" + md[-2000:],
                    DocMeta,
                    "Extract document metadata. Use null when absent. Never guess dates.",
                )
                for _, md, _, doc_id in pending
            }
            metas: dict[str, DocMeta] = {}
            for i, (p, md, sha, doc_id) in enumerate(pending, 1):
                try:
                    metas[doc_id] = meta_futs[doc_id].result()
                except Exception as e:
                    reports.append(
                        IngestReport(str(p), doc_id, "failed", reason=f"metadata: {e}")
                    )
                note("metadata", i, len(pending))

            live = [(p, md, sha, d) for p, md, sha, d in pending if d in metas]
            tasks = [
                (d, ch)
                for _, md, _, d in live
                for ch in extract.chunks(md)
            ]
            note("extract", 0, len(tasks))
            chunk_futs = [
                pool.submit(_extract_chunk, llm, ch, metas[d].doc_type) for d, ch in tasks
            ]
            results: dict[str, list[ChunkExtraction]] = {d: [] for _, _, _, d in live}
            chunk_errors: dict[str, list[str]] = {}
            for i, ((d, _), fut) in enumerate(zip(tasks, chunk_futs), 1):
                try:
                    results[d].append(fut.result())
                except Exception as e:
                    chunk_errors.setdefault(d, []).append(str(e))
                note("extract", i, len(tasks))

        for p, md, sha, doc_id in live:
            t0 = started[doc_id]
            meta = metas[doc_id]
            xs = results[doc_id]
            try:
                n = _write_doc(conn, doc_id, sha, p, meta, xs, emb, settings, predicates)
                conn.commit()
                reports.append(
                    IngestReport(str(p), doc_id, "ingested", facts=n,
                                 seconds=round(time.perf_counter() - t0, 3),
                                 errors=chunk_errors.get(doc_id, []))
                )
            except Exception as e:
                conn.rollback()
                reports.append(
                    IngestReport(str(p), doc_id, "failed", reason=str(e),
                                 seconds=round(time.perf_counter() - t0, 3))
                )
        if any(r.status == "ingested" and r.facts for r in reports):
            # fresh planner stats immediately after bulk writes; without this the
            # visibility anti-join can pick a nested-loop plan sized for an empty table
            conn.execute("ANALYZE pro_facts, pro_fact_vectors")
            conn.commit()
    return reports


def _write_doc(conn, doc_id, sha, path, meta, xs, emb, settings, predicates) -> int:
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type, meta) "
        "VALUES (%s,%s,%s,%s,%s,%s::jsonb) "
        "ON CONFLICT (id) DO UPDATE SET sha256=EXCLUDED.sha256, path=EXCLUDED.path, "
        "title=EXCLUDED.title, doc_type=EXCLUDED.doc_type, meta=EXCLUDED.meta",
        (doc_id, sha, str(path), meta.title, meta.doc_type,
         json.dumps(meta.model_dump(mode="json"))),
    )
    old_ids = _superseded_doc_ids(conn, doc_id, meta)
    vf = meta.effective_from

    seen: set[tuple] = set()
    rows: list[tuple] = []
    types = {resolve.norm_name(e.name): e.type for x in xs for e in x.entities}
    for x in xs:
        for r in x.relations:
            key = (extract.norm(r.subject), extract.norm(r.predicate),
                   extract.norm(r.object), extract.norm(r.evidence))
            if key in seen:
                continue
            seen.add(key)
            subject, _, created = resolve.resolve_entity(
                conn, r.subject, types.get(resolve.norm_name(r.subject), "Concept"),
                settings.resolve_threshold,
            )
            object_ = resolve.resolve_object(conn, r.object, settings.resolve_threshold)
            sup = _link_supersedes(conn, old_ids, subject, r.predicate)
            conf = confidence.score_relation(
                subject, r.predicate, object_, r.evidence,
                known_predicates=predicates,
                subject_known=not created,
                has_valid_from=vf is not None,
            )
            rows.append((subject, r.predicate, object_, r.evidence, vf, sup, conf))

    if not rows:
        db.audit(conn, "ingest", {"doc_id": doc_id, "facts": 0})
        return 0

    ids = [r[0] for r in conn.execute(
        "INSERT INTO pro_facts "
        "(doc_id, subject, predicate, object, evidence, valid_from, status, supersedes, confidence) "
        "SELECT %s, s, p, o, e, vf, 'candidate', sup, conf "
        "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[], "
        "%s::bigint[], %s::real[]) AS t(s,p,o,e,vf,sup,conf) RETURNING id",
        (doc_id,
         [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows],
         [r[3] for r in rows], [r[4] for r in rows], [r[5] for r in rows],
         [r[6] for r in rows]),
    ).fetchall()]

    texts = [f"{r[0]} {r[1]} {r[2]}" for r in rows]
    vecs = embed_cached(conn, emb, texts, settings.embed_batch)
    conn.executemany(
        "INSERT INTO pro_fact_vectors(fact_id, vec) VALUES (%s,%s) "
        "ON CONFLICT (fact_id) DO NOTHING",
        [(fid, db.vec_literal(vecs[text_sha(t)])) for fid, t in zip(ids, texts)],
    )
    db.audit(conn, "ingest", {"doc_id": doc_id, "facts": len(rows), "supersedes_links":
                              sum(1 for r in rows if r[5] is not None)})
    return len(rows)
