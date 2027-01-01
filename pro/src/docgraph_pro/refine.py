# SPDX-License-Identifier: AGPL-3.0-or-later
"""Accuracy refinement: re-process a document with several methods and vote.

Methods (no model change):
- standard: re-extract with the production prompt and chunking
- fine:     finer chunks (3000 chars) — catches relations diluted in big chunks
- verify:   an LLM judge decides whether each proposed relation is entailed by
            its evidence, and corrects predicate confusion (e.g. issued_by ->
            approved_by) against the ontology vocabulary

A relation is kept when the judge entails it, or (without a judge verdict) when
>= min_votes extraction methods propose it. Application is append-only:
confirmed facts get an 'accepted' review, unconfirmed a 'rejected' review, and
newly discovered relations are inserted as new facts. Metrics are recorded
before/after so the dashboard can show the accuracy delta.
"""

from typing import Literal

from pydantic import Field, create_model

from . import chunking, cost, db, evidence
from .config import Settings
from .metrics import triple_key
from .ontology import Ontology
from .pipeline import _extract_chunk, _make_llm, _write_doc, pro_parse

JUDGE_PROMPT = (
    "You are a verification judge. For each numbered relation, decide whether the "
    "quoted evidence genuinely entails the claim (subject, predicate, object). "
    "Be strict: a wrong predicate or an object not stated in the evidence means "
    "not entailed. If the claim is supported but the predicate is wrong, set "
    "corrected_predicate to the correct vocabulary term; otherwise null."
)


def _judge_schema(ontology: Ontology):
    pred = Literal[ontology.predicates]  # type: ignore[valid-type]
    verdict = create_model(
        "Verdict",
        index=(int, ...),
        entailed=(bool, ...),
        corrected_predicate=(pred | None, None),
        reason=(str, ""),
    )
    return create_model("Verdicts", verdicts=(list[verdict], Field(default_factory=list)))


def _judge(llm, ontology: Ontology, items: list[dict], batch: int = 8) -> dict[int, dict]:
    """items: [{key, subject, predicate, object, evidence}]; returns key->verdict."""
    out: dict[int, dict] = {}
    schema = _judge_schema(ontology)
    # ontology-grounded verification: the judge sees the predicate vocabulary
    # with domain/range so entailment is judged against the ontology's semantics
    pred_lines = [f"- {p}: {st} → {ot}"
                  for p, (st, ot) in sorted(ontology.pred_types.items())][:60]
    system = JUDGE_PROMPT + "\nPredicate vocabulary (domain → range):\n" + "\n".join(pred_lines)
    for i in range(0, len(items), batch):
        part = items[i : i + batch]
        lines = []
        for j, it in enumerate(part):
            lines.append(
                f"{j}. {it['subject']} —{it['predicate']}→ {it['object']} "
                f"| evidence: \"{it['evidence']}\""
            )
        r = llm("\n".join(lines), schema, system)
        for v in r.verdicts:
            if 0 <= v.index < len(part):
                out[part[v.index]["idx"]] = {
                    "entailed": v.entailed,
                    "corrected_predicate": v.corrected_predicate,
                    "reason": v.reason,
                }
    return out


def refine_document(
    conn,
    settings: Settings,
    doc_id: str,
    *,
    methods: tuple[str, ...] = ("standard", "fine", "verify"),
    llm=None,
    emb=None,
    ontology: Ontology | None = None,
    min_votes: int = 2,
    emit=None,
) -> dict:
    from .embeddings import get_embedder
    from . import confidence, queue

    from . import vocab

    from . import runtime_config

    ont = ontology or vocab.merge_ontology(conn, Ontology.load())
    injected = llm is not None
    llm = llm or _make_llm(settings, llm_config=runtime_config.resolve_llm(
        conn, settings, "extraction"))
    judge_llm = llm if injected else _make_llm(
        settings, llm_config=runtime_config.resolve_llm(conn, settings, "judge"))
    emb = emb or get_embedder(settings, conn)
    predicates = confidence.load_predicates()

    doc = conn.execute(
        "SELECT path, title, doc_type, meta, vocab_name, vocab_mode, vocab_version "
        "FROM pro_documents WHERE id = %s", (doc_id,)
    ).fetchone()
    if not doc:
        raise SystemExit(f"No document {doc_id}")
    path, title, doc_type, meta_json, vname, vmode, vver = doc
    from pathlib import Path

    from docgraph.models import DocMeta

    meta = DocMeta.model_validate(meta_json or {})
    if not Path(path).exists():
        # stored path may be a container-mapped one; fall back to the original
        # enqueue path recorded in the queue, then map for this environment
        row = conn.execute(
            "SELECT path FROM pro_queue WHERE doc_id = %s ORDER BY id LIMIT 1", (doc_id,)
        ).fetchone()
        if row:
            path = row[0]
    md, sha = pro_parse(queue.map_path(path, settings))

    existing = conn.execute(
        "SELECT id, subject, predicate, object, evidence, confidence "
        "FROM pro_facts WHERE doc_id = %s AND status <> 'rejected'",
        (doc_id,),
    ).fetchall()
    existing_keys = {
        triple_key(s, p, o, ont): (fid, conf)
        for fid, s, p, o, ev, conf in existing
    }

    if emit:
        emit("refine_start", doc_id, path, methods=list(methods), existing=len(existing))

    # 1) multi-method extraction
    ref_ctx = None
    if vname or vver:
        from . import vocab as vocab_mod

        ref_ctx = vocab_mod.reference_context(conn, md)
    union: dict[tuple, dict] = {}
    proposed_total = 0
    extraction_methods = [m for m in methods if m in ("standard", "fine")]
    for method in extraction_methods:
        size = 6000 if method == "standard" else 3000
        with cost.attribute(doc_id, "refine_extract"):
            for ch in chunking.chunks(md, size=size):
                x, nprop = _extract_chunk(llm, ch, doc_type or "document", ont,
                                          ref_context=ref_ctx)
                proposed_total += nprop
                for r in x.relations:
                    key = triple_key(r.subject, r.predicate, r.object, ont)
                    entry = union.setdefault(key, {
                        "subject": r.subject, "predicate": r.predicate,
                        "object": r.object, "evidence": r.evidence,
                        "votes": 0, "methods": [], "entailed": None,
                        "corrected_predicate": None,
                    })
                    entry["votes"] += 1
                    entry["methods"].append(method)
                    if len(r.evidence) > len(entry["evidence"]):
                        entry["evidence"] = r.evidence
        if emit:
            emit("refine_method", doc_id, path, method=method, union=len(union))

    # 2) verification judge
    judged = 0
    entailed_count = 0
    if "verify" in methods and union:
        items = [
            {"idx": i, "subject": e["subject"], "predicate": e["predicate"],
             "object": e["object"], "evidence": e["evidence"]}
            for i, e in enumerate(union.values())
        ]
        with cost.attribute(doc_id, "refine_verify"):
            verdicts = _judge(judge_llm, ont, items)
        for i, e in enumerate(union.values()):
            v = verdicts.get(i)
            if v:
                judged += 1
                e["entailed"] = v["entailed"]
                if v["entailed"]:
                    entailed_count += 1
                if v["corrected_predicate"]:
                    cp = ont.normalize_predicate(v["corrected_predicate"])
                    if cp != e["predicate"]:
                        e["corrected_predicate"] = cp
                db.record_feedback(
                    conn, doc_id, None, "judge", e["subject"], e["predicate"],
                    e["object"], e["evidence"],
                    "accepted" if v["entailed"] else "rejected",
                    corrected_predicate=e.get("corrected_predicate"),
                    reason=v.get("reason", ""),
                )
        if emit:
            emit("refine_method", doc_id, path, method="verify",
                 judged=judged, entailed=entailed_count)

    # 3) decide final set
    final: dict[tuple, dict] = {}
    for key, e in union.items():
        if e["entailed"] is False:
            continue
        if e["entailed"] is True or e["votes"] >= min_votes:
            if e["corrected_predicate"]:
                e["predicate"] = e["corrected_predicate"]
                key = triple_key(e["subject"], e["predicate"], e["object"], ont)
            final[key] = e

    # 4) append-only application
    confirmed = rejected = 0
    for fid, s, p, o, ev, conf in existing:
        key = triple_key(s, p, o, ont)
        if key in final:
            conn.execute(
                "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
                "VALUES (%s,'accepted','refine: confirmed','refine')",
                (fid,),
            )
            confirmed += 1
        else:
            conn.execute(
                "INSERT INTO pro_reviews(fact_id, action, reason, reviewer) "
                "VALUES (%s,'rejected','refine: not confirmed','refine')",
                (fid,),
            )
            rejected += 1

    new_rels = [e for key, e in final.items() if key not in existing_keys]
    added = 0
    new_confs: list[float] = []
    new_anchors: list[bool] = []
    if new_rels:
        from docgraph.models import ChunkExtraction, Relation

        xs = [ChunkExtraction(entities=[], relations=[
            Relation(subject=e["subject"], predicate=e["predicate"],
                     object=e["object"], evidence=e["evidence"])
            for e in new_rels
        ])]
        with cost.attribute(doc_id, "embed"):
            added, _, new_confs, new_anchors = _write_doc(
                conn, doc_id, sha, path, meta, xs, emb, settings, predicates, emit, md=md,
                vocab_name=vname, vocab_mode=vmode, vocab_version=vver, ontology=ont
            )

    # 5) metrics
    final_confs = [conf for key, (fid, conf) in existing_keys.items() if key in final]
    final_confs += new_confs
    final_anchors = [
        evidence.coverage(e["subject"], evidence.tokens(evidence.norm(e["evidence"]))) >= 1.0
        and evidence.coverage(e["object"], evidence.tokens(evidence.norm(e["evidence"]))) >= 1.0
        for e in final.values()
    ]
    verified_rate = entailed_count / judged if judged else None
    metrics = db.record_doc_metrics(
        conn, doc_id, "refine", proposed_total, len(final),
        final_confs, final_anchors, confirmed + added, list(methods), verified_rate,
    )
    db.audit(conn, "refine", {
        "doc_id": doc_id, "methods": list(methods), "confirmed": confirmed,
        "rejected": rejected, "added": added, "final": len(final),
    }, "refine")
    usage = cost.flush(conn, doc_id)
    conn.commit()
    report = {
        "doc_id": doc_id, "methods": list(methods),
        "existing": len(existing), "confirmed": confirmed,
        "rejected": rejected, "added": added, "facts_final": confirmed + added,
        "proposed": proposed_total, "union": len(union),
        "judged": judged, "entailed": entailed_count,
        "metrics": metrics, "usage": usage,
    }
    if emit:
        emit("refine_done", doc_id, path,
             **{k: v for k, v in report.items() if k not in ("metrics", "doc_id")},
             metrics=metrics)
    return report