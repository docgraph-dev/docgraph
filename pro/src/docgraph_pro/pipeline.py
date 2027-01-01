# SPDX-License-Identifier: AGPL-3.0-or-later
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

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from docgraph import extract
from docgraph.models import ChunkExtraction, DocMeta

from . import cascade, chunking, confidence, cost, db, evidence, profiles, resolve, tiered
from .config import Settings
from .embeddings import Embedder, embed_cached, get_embedder, text_sha
from .events import EventEmitter
from .ontology import Ontology, predicate_type

SUFFIXES = {".md", ".txt", ".csv", ".pdf", ".docx", ".html", ".htm", ".eml", ".pptx", ".xlsx"}


@dataclass
class IngestReport:
    path: str
    doc_id: str | None = None
    status: str = "ingested"  # ingested | skipped | failed
    facts: int = 0
    reason: str | None = None
    seconds: float = 0.0
    tokens: int = 0
    errors: list[str] = field(default_factory=list)


def collect_paths(paths: list[str], recursive: bool, settings: Settings | None = None) -> list[Path]:
    from .queue import map_path

    out: list[Path] = []
    for raw in paths:
        # scan the mapped (readable) view; callers store the original namespace
        p = Path(map_path(raw, settings)) if settings is not None else Path(raw)
        if p.is_dir():
            if not recursive:
                raise SystemExit(f"{raw} is a directory; pass --recursive to ingest it.")
            out.extend(sorted(q for q in p.rglob("*") if q.suffix.lower() in SUFFIXES))
        elif p.suffix.lower() in SUFFIXES:
            out.append(p)
        else:
            raise SystemExit(f"Unsupported file type: {raw}")
    return out


_converter = None
_converter_lock = threading.Lock()


_FLOAT_TAIL = re.compile(r"\b\d+\.\d{6,}\b")


def _round_float_tails(md: str) -> str:
    """Normalize IEEE-754 artifacts from spreadsheet exports (0.010000000000000009
    -> 0.01, 26.299999 -> 26.3) so cells become clean values; integers and short
    decimals are untouched. Applied to the parsed markdown, so evidence quotes
    stay verbatim-consistent with the chunk text."""
    return _FLOAT_TAIL.sub(lambda m: f"{float(m.group()):.6g}", md)


def _csv_to_md(text: str, max_rows: int = 1000) -> str:
    """CSV -> markdown table so the table tier and atomic-table chunking apply."""
    import csv
    import io
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect)
            if any(c.strip() for c in r)]
    if not rows:
        return text
    width = max(len(r) for r in rows[: max_rows + 1])

    def fmt(r):
        cells = [c.strip().replace("|", "\\|") for c in r] + [""] * (width - len(r))
        return "| " + " | ".join(cells) + " |"

    out = [fmt(rows[0]), "|" + "|".join([" --- "] * width) + "|"]
    out += [fmt(r) for r in rows[1: max_rows + 1]]
    if len(rows) - 1 > max_rows:
        out.append(f"\n_(truncated: {len(rows) - 1 - max_rows} further rows)_")
    return "\n".join(out)


def pro_parse(path: str) -> tuple[str, str]:
    """Like core parse, but the docling converter (and its ML models) is cached
    per process and conversions are serialized — core rebuilds the converter
    per file, which reloads layout models on every document."""
    p = Path(path)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    if p.suffix.lower() in {".md", ".txt"}:
        return p.read_text(encoding="utf-8", errors="replace"), sha
    if p.suffix.lower() == ".csv":
        return _round_float_tails(_csv_to_md(p.read_text(encoding="utf-8", errors="replace"))), sha
    global _converter
    with _converter_lock:
        if _converter is None:
            try:
                from docling.datamodel.base_models import InputFormat
                from docling.datamodel.pipeline_options import (
                    PdfPipelineOptions,
                    TableFormerMode,
                )
                from docling.document_converter import DocumentConverter, PdfFormatOption
            except ImportError as e:
                raise SystemExit(
                    "This format needs the pdf extra: uv pip install 'docgraph-pro[pdf]'"
                ) from e
            opts = PdfPipelineOptions()
            opts.do_table_structure = True
            opts.table_structure_options.mode = TableFormerMode.ACCURATE
            opts.do_ocr = True
            opts.generate_page_images = False
            _converter = DocumentConverter(
                format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
            )
        md = _converter.convert(str(p)).document.export_to_markdown()
        if p.suffix.lower() == ".pptx":
            md = re.sub(r"^<!-- image -->\s*$", "", md, flags=re.M)
        if p.suffix.lower() == ".xlsx":
            md = _round_float_tails(md)
        return md, sha


_TITLE_LINE = re.compile(r"^Title:\s*(.+)$", re.M | re.I)
_H1 = re.compile(r"^#\s+(.+)$", re.M)
_EFFECTIVE = re.compile(r"^Effective(?:\s+from|\s+date)?\s*:\s*(\d{4}-\d{2}-\d{2})\s*$", re.M | re.I)
_EFFECTIVE_TO = re.compile(r"^Effective(?:\s+to|\s+until)\s*:\s*(\d{4}-\d{2}-\d{2})\s*$", re.M | re.I)
_SUPERSEDES = re.compile(r"^Supersedes:\s*(.+)$", re.M | re.I)
_REFERENCE = re.compile(r"^Reference:\s*(.+)$", re.M | re.I)
_AUTHORS = re.compile(r"^Authors?:\s*(.+)$", re.M | re.I)
_DOI = re.compile(r"\b10\.\d{4,9}/\S+")
_PMC = re.compile(r"\bPMC\d+\b")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def regex_meta(md: str) -> DocMeta | None:
    """Deterministic metadata for explicitly structured heads: policy-style docs
    (Title + Effective-from lines) and articles (H1 + DOI/PMCID). Returns None when
    the head is ambiguous so the LLM fallback decides — never guesses dates."""
    head = md[:2000]
    t = _TITLE_LINE.search(head) or _H1.search(head)
    if not t:
        return None
    title = t.group(1).strip()
    if not title or len(title) > 300:
        return None
    eff = _EFFECTIVE.search(head)
    doi = _DOI.search(head)
    pmc = _PMC.search(head)
    if not (eff or doi or pmc):
        return None  # no explicit cue: prose stays with the LLM
    eff_date = eff_to = None
    if eff:
        try:
            eff_date = date.fromisoformat(eff.group(1))
        except ValueError:
            return None
        to = _EFFECTIVE_TO.search(head)
        if to:
            try:
                eff_to = date.fromisoformat(to.group(1))
            except ValueError:
                pass
    elif _ISO_DATE.search(head):
        return None  # dates present without an effective cue: the LLM decides
    sup = _SUPERSEDES.search(head)
    ref = _REFERENCE.search(head)
    authors = _AUTHORS.search(head)
    return DocMeta(
        title=title,
        doc_type="policy" if eff else "article",
        reference=(ref.group(1).strip() if ref else
                   doi.group(0) if doi else pmc.group(0) if pmc else None),
        effective_from=eff_date,
        effective_to=eff_to,
        supersedes=[sup.group(1).strip()] if sup else [],
        authors=[a.strip() for a in authors.group(1).split(",")] if authors else [],
    )


def _make_llm(settings: Settings, model: str | None = None, llm_config=None):
    """Pro-owned extraction client: same env config as core, but with a real
    timeout so a hung model surfaces as a failed document instead of an
    endless stage on the dashboard. llm_config=(base_url, api_key, model_id)
    from runtime_config overrides the env (admin console / per-run choice)."""
    from openai import OpenAI

    if llm_config is not None:
        base_url, api_key, cfg_model = llm_config
    else:
        base_url = os.getenv("DOCGRAPH_BASE_URL", "http://localhost:11434/v1")
        api_key = os.getenv("DOCGRAPH_API_KEY", "ollama")
        cfg_model = None
    client = OpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=settings.llm_timeout,
        max_retries=0,
    )
    model = model or cfg_model or os.getenv("DOCGRAPH_MODEL", "qwen3:14b")

    def call(text, schema, system):
        r = client.chat.completions.parse(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": text},
            ],
            response_format=schema,
            max_tokens=1536,
        )
        cost.record(model, getattr(r, "usage", None))
        return r.choices[0].message.parsed

    return call


def _retry_llm(llm, text, schema, system):
    try:
        return llm(text, schema, system)
    except Exception:
        time.sleep(0.5)
        return llm(text, schema, system)


def _extract_chunk(llm, ch: str, doc_type: str, ontology: Ontology,
                   learned: dict | None = None, examples: list | None = None,
                   negatives: list | None = None, ref_context: str | None = None):
    """Returns (extraction, proposed_count) — proposed is pre-gate, for metrics.
    ref_context injects bounded vocabulary/reference-graph knowledge so the LLM
    extracts consistent with the ontologists' canonical names and types."""
    from .learning import build_prompt

    system = build_prompt(doc_type, examples, negatives)
    if ref_context:
        system += "\n\n" + ref_context
    x = _retry_llm(llm, ch, ontology.chunk_schema(), system)
    nprop = len(x.relations)
    nch = evidence.norm(ch)
    kept = []
    for r in x.relations:
        if evidence.passes_gate(r.subject, r.object, r.evidence, nch):
            r.predicate = ontology.normalize_predicate(r.predicate, learned)
            kept.append(r)
    x.relations = kept
    return x, nprop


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
    events: EventEmitter | None = None,
    vocab_name: str | None = None,
    vocab_mode: str | None = None,
    vocab_version: int | None = None,
    model_override: str | None = None,
    areas: list[str] | None = None,
    over_budget_policy: str | None = None,
    source_id: int | None = None,
    tags: list[str] | None = None,
) -> list[IngestReport]:
    files = collect_paths(paths, recursive, settings)
    reports: list[IngestReport] = []
    started: dict[str, float] = {}
    run_t0 = time.perf_counter()

    def note(stage: str, done: int, total: int) -> None:
        if progress:
            progress(stage, done, total)

    def emit(stage: str, doc_id: str | None = None, path: str | None = None, **detail):
        if events:
            events.emit(stage, doc_id, path, **detail)

    def finish() -> list[IngestReport]:
        emit(
            "run_end",
            ingested=sum(r.status == "ingested" for r in reports),
            failed=sum(r.status == "failed" for r in reports),
            skipped=sum(r.status == "skipped" for r in reports),
            facts=sum(r.facts for r in reports),
            seconds=round(time.perf_counter() - run_t0, 3),
        )
        try:
            from . import daily

            with db.connection(settings) as c:
                daily.refresh_day(c)
        except Exception:
            pass  # rollup must never break ingestion
        return reports

    emit(
        "run_start",
        files=len(files),
        paths=[str(p) for p in files],
        extraction_model=os.getenv("DOCGRAPH_MODEL", "qwen3:14b"),
        base_url=os.getenv("DOCGRAPH_BASE_URL", "http://localhost:11434/v1"),
        embed_provider=settings.embed_provider,
        embed_model=settings.embed_model,
        local_model=settings.local_model,
        concurrency=settings.concurrency,
        force=force,
    )

    with db.connection(settings) as conn:
        from . import areas as areas_mod
        from . import sources as sources_mod

        src = sources_mod.get_source(conn, source_id=source_id) if source_id else None
        if source_id and not src:
            raise SystemExit(f"no data source {source_id}")
        if src:
            areas = areas if areas is not None else (src["business_areas"] or None)
            tags = tags if tags is not None else (src["tags"] or None)
            over_budget_policy = over_budget_policy or src["over_budget_policy"]
            vocab_name = vocab_name or src["vocab_name"]
            vocab_mode = vocab_mode or src["vocab_mode"]
            vocab_version = vocab_version if vocab_version is not None else src["vocab_version"]
            model_override = model_override or src["model_override"]
            if src["allowed_formats"]:
                fmts = set(src["allowed_formats"])
                files = [p for p in files if p.suffix.lower().lstrip(".") in fmts]
        over_budget_policy = over_budget_policy or "stop"
        area_tags = areas_mod.validate_tags(conn, areas)
        doc_tags = list(dict.fromkeys(t.strip() for t in (tags or []) if t and t.strip()))
        areas_mod.check_gate(conn, area_tags, over_budget_policy)
        sources_mod.check_gate(conn, source_id, over_budget_policy)
        pending: list[tuple[Path, str, str, str]] = []
        for i, p in enumerate(files, 1):
            note("parse", i, len(files))
            t0 = time.perf_counter()
            try:
                md, sha = pro_parse(str(p))
            except SystemExit as e:
                reports.append(IngestReport(str(p), status="failed", reason=str(e)))
                emit("failed", path=str(p), reason=str(e), stage_failed="parse")
                continue
            doc_id = f"doc:{sha[:12]}"
            started[doc_id] = t0
            db.record_stage_time(conn, doc_id, events.run_id if events else "",
                                 "parse", time.perf_counter() - t0)
            emit("parse", doc_id, str(p), sha=sha, chars=len(md))
            if not force and conn.execute(
                "SELECT 1 FROM pro_documents WHERE sha256 = %s", (sha,)
            ).fetchone():
                reports.append(
                    IngestReport(str(p), doc_id, "skipped", reason="unchanged (sha256)")
                )
                emit("skipped", doc_id, str(p), reason="unchanged (sha256)")
                continue
            pending.append((p, md, sha, doc_id))

        if not pending:
            return finish()

        from . import runtime_config

        cfg = runtime_config.get_config(conn)
        settings = runtime_config.effective_settings(settings, cfg)
        llm = llm or _make_llm(settings, llm_config=runtime_config.resolve_llm(
            conn, settings, "extraction", override=model_override))
        emb = embedder or get_embedder(settings, conn)
        predicates = confidence.load_predicates()
        from . import vocab

        ontology = vocab.merge_ontology(conn, Ontology.load())
        # stable source identity for direct ingests: the normalized file path in
        # the ORIGINAL namespace (unmapped), so editing a file and re-ingesting
        # creates a linked version regardless of which filesystem view scanned it
        from .queue import unmap_path

        source_info = {d: (unmap_path(str(p), settings).replace("\\", "/"), None,
                           vocab_name, vocab_mode, vocab_version, area_tags or None,
                           doc_tags or None, source_id)
                       for p, _, _, d in pending}
        reports.extend(
            _process_batch(conn, pending, settings, emb, llm, predicates, ontology,
                           emit, started, note, run_id=events.run_id if events else "",
                           source_info=source_info)
        )
        sources_mod.touch_run(
            conn, source_id,
            f"{sum(r.status == 'ingested' for r in reports)} ingested, "
            f"{sum(r.status == 'failed' for r in reports)} failed")
        conn.commit()
        if any(r.status == "ingested" and r.facts for r in reports):
            # fresh planner stats immediately after bulk writes; without this the
            # visibility anti-join can pick a nested-loop plan sized for an empty table
            conn.execute("ANALYZE pro_facts, pro_fact_vectors")
            conn.commit()
    return finish()


def _process_batch(conn, pending, settings, emb, llm, predicates, ontology, emit, started, note,
                   run_id="", source_info=None):
    """Shared parallel phases (metadata -> extract -> resolve/write), used by both
    direct ingest and queue workers. emit(stage, doc_id, path, **detail) routes
    events to the right run/job. source_info maps doc_id -> (source_uri,
    source_modified) for version lineage."""
    reports: list[IngestReport] = []
    path_by_doc = {d: str(p) for p, _, _, d in pending}
    from . import learning

    learned = learning.learned_alias_map(conn)
    _ex_cache: dict[str, list] = {}

    def examples_for(doc_type: str) -> list:
        if doc_type not in _ex_cache:
            _ex_cache[doc_type] = learning.few_shot_examples(conn, doc_type)
        return _ex_cache[doc_type]

    _neg_cache: dict[str, list] = {}

    def negatives_for(doc_type: str) -> list:
        if doc_type not in _neg_cache:
            _neg_cache[doc_type] = learning.negative_examples(conn, doc_type)
        return _neg_cache[doc_type]

    from . import improve
    _route_cache: dict[str, bool] = {}
    _ml_cache: dict[str, bool] = {}

    def skip_cheap(doc_type: str) -> bool:
        if doc_type not in _route_cache:
            _route_cache[doc_type] = improve.skip_cheap_tiers(conn, doc_type)
        return _route_cache[doc_type]

    def skip_ml_for(doc_type: str) -> bool:
        if doc_type not in _ml_cache:
            _ml_cache[doc_type] = improve.skip_ml(conn, doc_type)
        return _ml_cache[doc_type]

    with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
        note("metadata", 0, len(pending))
        meta_t0 = time.perf_counter()
        metas: dict[str, DocMeta] = {}
        meta_futs = {}
        for _, md, _, doc_id in pending:
            rm = regex_meta(md)
            if rm is not None:
                metas[doc_id] = rm  # structured head: no LLM round-trip needed
            else:
                meta_futs[doc_id] = pool.submit(
                    cost.bound(_retry_llm, doc_id, "metadata"),
                    llm,
                    md[:1500] + "\n[...]\n" + md[-500:],
                    DocMeta,
                    "Extract document metadata. Use null when absent. Never guess dates.",
                )
        for _, _, _, doc_id in pending:
            emit("metadata", doc_id, path_by_doc[doc_id], started=True)
        for i, (p, md, sha, doc_id) in enumerate(pending, 1):
            if doc_id in metas:
                m = metas[doc_id]
                db.record_stage_time(conn, doc_id, run_id, "metadata", 0.0)
                emit(
                    "metadata", doc_id, str(p),
                    seconds=0.0, source="regex",
                    title=m.title, doc_type=m.doc_type,
                    effective_from=m.effective_from, supersedes=m.supersedes,
                )
                note("metadata", i, len(pending))
                continue
            try:
                metas[doc_id] = meta_futs[doc_id].result()
                m = metas[doc_id]
                meta_secs = round(time.perf_counter() - meta_t0, 3)
                db.record_stage_time(conn, doc_id, run_id, "metadata", meta_secs)
                emit(
                    "metadata", doc_id, str(p),
                    seconds=meta_secs,
                    title=m.title, doc_type=m.doc_type,
                    effective_from=m.effective_from, supersedes=m.supersedes,
                )
            except Exception as e:
                reports.append(
                    IngestReport(str(p), doc_id, "failed", reason=f"metadata: {e}")
                )
                emit("failed", doc_id, str(p), reason=f"metadata: {e}",
                     stage_failed="metadata")
            note("metadata", i, len(pending))

        live = [(p, md, sha, d) for p, md, sha, d in pending if d in metas]
        results: dict[str, list[ChunkExtraction]] = {d: [] for _, _, _, d in live}
        proposed_per_doc: dict[str, int] = {d: 0 for _, _, _, d in live}
        tier_info: dict[str, dict] = {}
        llm_docs = []
        md_by_doc = {d: md for _, md, _, d in live}
        # adaptive run profiles: learned defaults per (doc_type, format) shape
        # tier policy, chunk size and model; env/global defaults when unlearned
        prof_by_doc: dict[str, dict] = {
            d: profiles.resolve(conn, metas[d].doc_type, profiles.file_format(p)) or {}
            for p, _, _, d in live
        }
        for p, md, sha, d in live:
            prof = prof_by_doc[d]
            force_llm = prof.get("tier_policy") == "llm"
            if settings.cascade and not force_llm:
                if skip_cheap(metas[d].doc_type):
                    tier_info[d] = {"extraction_tier": "llm", "tier1_score": None,
                                    "escalated": True,
                                    "reprocess_reason": "routing: cheap tiers historically insufficient"}
                    emit("escalated", d, str(p),
                         reason="routing: cheap tiers historically insufficient")
                else:
                    ml_skip = skip_ml_for(metas[d].doc_type)
                    doc_settings = (replace(settings, cascade_threshold=prof["cascade_threshold"])
                                    if prof.get("cascade_threshold") is not None else settings)
                    ct = cascade.cheap_tiers(md, metas[d].doc_type, doc_settings, ontology,
                                             skip_ml=ml_skip)
                    if ct:
                        results[d] = [ct.extraction]
                        proposed_per_doc[d] = ct.proposed
                        tier_info[d] = {"extraction_tier": ct.tier, "tier1_score": ct.score,
                                        "escalated": False, "reprocess_reason": None}
                        emit("tier", d, str(p), tier=ct.tier, score=ct.score,
                             accepted=True, relations=len(ct.extraction.relations))
                        continue
                    reason = ("regex failed; ML tier skipped (routing)" if ml_skip
                              else "cheap tiers below threshold")
                    tier_info[d] = {"extraction_tier": "llm", "tier1_score": None,
                                    "escalated": True, "reprocess_reason": reason}
                    emit("escalated", d, str(p), reason=reason)
            elif settings.tiered and not force_llm:
                t1 = tiered.extract_tier1(md, settings.tier_threshold)
                if t1.accepted:
                    results[d] = [t1.extraction]
                    proposed_per_doc[d] = t1.proposed
                    tier_info[d] = {"extraction_tier": "regex", "tier1_score": t1.score,
                                    "escalated": False, "reprocess_reason": None}
                    emit("tier", d, str(p), tier="regex", score=t1.score,
                         accepted=True, relations=len(t1.extraction.relations))
                    continue
                tier_info[d] = {"extraction_tier": "llm", "tier1_score": t1.score,
                                "escalated": True, "reprocess_reason": t1.reason}
                emit("escalated", d, str(p), tier1_score=t1.score, reason=t1.reason)
            else:
                tier_info[d] = {"extraction_tier": "llm", "tier1_score": None,
                                "escalated": False,
                                "reprocess_reason": "profile: llm policy" if force_llm else None}
            llm_docs.append((p, md, sha, d))
        tasks = [
            (d, ch)
            for _, md, _, d in llm_docs
            for ch in chunking.chunks(md, size=prof_by_doc[d].get("chunk_size") or 12000)
        ]
        # per-doc extraction model from the learned profile (registry id);
        # falls back to the run's llm so injected/test llms stay coherent
        from . import runtime_config

        default_model = runtime_config.resolve_llm(conn, settings, "extraction")[2]
        llm_by_doc: dict = {}
        model_by_doc: dict[str, str] = {}
        for _, _, _, d in llm_docs:
            pm = prof_by_doc[d].get("model")
            if pm:
                cfg = runtime_config.resolve_llm(conn, settings, "extraction", override=pm)
                llm_by_doc[d] = _make_llm(settings, llm_config=cfg)
                model_by_doc[d] = cfg[2]
            else:
                llm_by_doc[d] = llm
                model_by_doc[d] = default_model
        # bounded reference knowledge for vocabulary-bound documents
        ref_ctx: dict[str, str | None] = {}
        for _, md, _, d in llm_docs:
            si = (source_info or {}).get(d)
            if si and (si[2] or si[4]):
                from . import vocab as vocab_mod

                ref_ctx[d] = vocab_mod.reference_context(conn, md)
        chunks_per_doc: dict[str, int] = {}
        for d, _ in tasks:
            chunks_per_doc[d] = chunks_per_doc.get(d, 0) + 1
        note("extract", 0, len(tasks))
        extract_t0 = time.perf_counter()
        chunk_futs = [
            pool.submit(cost.bound(_extract_chunk, d, "extract"), llm_by_doc[d], ch,
                        metas[d].doc_type, ontology,
                        learned, examples_for(metas[d].doc_type),
                        negatives_for(metas[d].doc_type), ref_ctx.get(d)) for d, ch in tasks
        ]
        for idx, (d, _) in enumerate(tasks, 1):
            emit("extract", d, path_by_doc[d], chunk=idx,
                 chunks=chunks_per_doc[d], started=True)
        chunk_errors: dict[str, list[str]] = {}
        chunk_seen: dict[str, int] = {}
        for i, ((d, _), fut) in enumerate(zip(tasks, chunk_futs), 1):
            chunk_seen[d] = chunk_seen.get(d, 0) + 1
            try:
                x, nprop = fut.result()
                results[d].append(x)
                proposed_per_doc[d] += nprop
                emit(
                    "extract", d, path_by_doc[d],
                    chunk=chunk_seen[d], chunks=chunks_per_doc[d],
                    relations=len(x.relations), proposed=nprop,
                    seconds=round(time.perf_counter() - extract_t0, 3),
                )
            except Exception as e:
                chunk_errors.setdefault(d, []).append(str(e))
                emit("extract", d, path_by_doc[d],
                     chunk=chunk_seen[d], chunks=chunks_per_doc[d], error=str(e))
            note("extract", i, len(tasks))
        extract_secs = round(time.perf_counter() - extract_t0, 3)
        for d in {d for _, _, _, d in llm_docs}:
            db.record_stage_time(conn, d, run_id, "extract", extract_secs)

        # judge + big-LLM tiers: purpose-resolved models (admin console), with
        # the big tier running only when the judge says small-LLM accuracy is poor
        from . import runtime_config

        # reuse the run's llm for judging unless a distinct judge model is
        # configured (keeps injected/test llms and per-run overrides coherent)
        judge_cfg = runtime_config.resolve_llm(conn, settings, "judge")
        extract_cfg = runtime_config.resolve_llm(conn, settings, "extraction")
        judge_llm = llm if judge_cfg == extract_cfg else _make_llm(
            settings, llm_config=judge_cfg)
        if settings.big_model or runtime_config.get_config(conn).get("model.big"):
            big_llm = _make_llm(settings, llm_config=runtime_config.resolve_llm(
                conn, settings, "big"))
            llm_ids = {d for _, _, _, d in llm_docs}
            big_meta: dict[str, float] = {}
            for d in llm_ids:
                x = ChunkExtraction(
                    entities=[], relations=[r for xx in results[d] for r in xx.relations]
                )
                with cost.attribute(d, "judge_gate"):
                    rate, esc = cascade.judge_gate(
                        x, judge_llm, ontology, settings.judge_sample, settings.big_threshold
                    )
                tier_info[d]["verified_rate"] = rate
                if esc:
                    big_meta[d] = rate
            big_tasks = [
                (d, ch) for d in big_meta
                for ch in chunking.chunks(md_by_doc[d],
                                          size=prof_by_doc[d].get("chunk_size") or 12000)
            ]
            if big_tasks:
                note("big_extract", 0, len(big_tasks))
                big_futs = [
                    pool.submit(cost.bound(_extract_chunk, d, "big_extract"), big_llm, ch,
                                metas[d].doc_type, ontology,
                                learned, examples_for(metas[d].doc_type),
                                negatives_for(metas[d].doc_type), ref_ctx.get(d))
                    for d, ch in big_tasks
                ]
                big_results: dict[str, list] = {d: [] for d in big_meta}
                for i, ((d, _), fut) in enumerate(zip(big_tasks, big_futs), 1):
                    try:
                        bx, bn = fut.result()
                        big_results[d].append(bx)
                        proposed_per_doc[d] += bn
                    except Exception as e:
                        chunk_errors.setdefault(d, []).append(f"big: {e}")
                    note("big_extract", i, len(big_tasks))
                for d, rate in big_meta.items():
                    if big_results[d]:
                        results[d] = big_results[d]
                        tier_info[d].update(extraction_tier="big_llm", escalated_big=True)
                        emit("escalated", d, path_by_doc[d], big=True, verified_rate=rate,
                             reason=f"judge verified {rate:.2f} < {settings.big_threshold:.2f}")

    for p, md, sha, doc_id in live:
        t0 = started[doc_id]
        meta = metas[doc_id]
        xs = results[doc_id]
        emit("write", doc_id, str(p))
        try:
            # the only token-consuming call inside _write_doc is embedding
            uri, smod, vname, vmode, vver, doc_areas, doc_tags, src_id = (source_info or {}).get(
                doc_id, (None, None, None, None, None, None, None, None))
            with cost.attribute(doc_id, "embed"):
                n, ent_new, confs, anchors = _write_doc(
                    conn, doc_id, sha, p, meta, xs, emb, settings, predicates, emit, md=md,
                    source_uri=uri, source_modified=smod,
                    vocab_name=vname, vocab_mode=vmode, vocab_version=vver, ontology=ontology,
                    business_areas=doc_areas, tags=doc_tags, source_id=src_id
                )
            ti = tier_info.get(doc_id, {})
            vvid = conn.execute(
                "SELECT vocab_version FROM pro_documents WHERE id = %s", (doc_id,)
            ).fetchone()[0]
            metrics = db.record_doc_metrics(
                conn, doc_id, "ingest", proposed_per_doc.get(doc_id, 0), n,
                confs, anchors, n, [ti.get("extraction_tier", "llm")],
                verified_rate=ti.get("verified_rate"),
                extraction_tier=ti.get("extraction_tier", "llm"),
                tier1_score=ti.get("tier1_score"),
                escalated=ti.get("escalated", False),
                reprocess_reason=ti.get("reprocess_reason"),
                vocab_id=vvid,
                chunk_size=prof_by_doc.get(doc_id, {}).get("chunk_size") or 12000,
                model=model_by_doc.get(doc_id),
            )
            secs = round(time.perf_counter() - t0, 3)
            db.record_stage_time(conn, doc_id, run_id, "write", secs)
            usage = cost.flush(conn, doc_id, run_id)
            conn.commit()
            reports.append(
                IngestReport(str(p), doc_id, "ingested", facts=n,
                             seconds=secs, tokens=usage["total_tokens"],
                             errors=chunk_errors.get(doc_id, []))
            )
            emit("done", doc_id, str(p), facts=n, entities_new=ent_new,
                 seconds=secs, chunk_errors=chunk_errors.get(doc_id, []),
                 extraction_tier=ti.get("extraction_tier", "llm"),
                 escalated=ti.get("escalated", False), metrics=metrics,
                 tokens=usage["total_tokens"], token_steps=usage["steps"])
        except Exception as e:
            conn.rollback()
            secs = round(time.perf_counter() - t0, 3)
            # keep the cost of the failed attempt even though the write rolled back
            usage = cost.flush(conn, doc_id, run_id)
            conn.commit()
            reports.append(
                IngestReport(str(p), doc_id, "failed", reason=str(e), seconds=secs,
                             tokens=usage["total_tokens"])
            )
            emit("failed", doc_id, str(p), reason=str(e), stage_failed="write",
                 seconds=secs, tokens=usage["total_tokens"])

    # Phase 1 self-correction: verify facts + detect contradictions (append-only).
    # Parallel across documents — each task owns a pooled connection (pg8000
    # connections are not thread-safe); a verify failure never fails the ingest.
    if settings.verify_on_ingest:
        from . import selfcorrect

        targets = [r for r in reports if r.status == "ingested" and r.facts]

        def verify_one(r):
            vs = prof_by_doc.get(r.doc_id, {}).get("verify_sample")
            vsettings = replace(settings, verify_sample=vs) if vs else settings
            with db.connection(settings) as vc:
                with cost.attribute(r.doc_id, "verify"):
                    res = selfcorrect.verify_and_detect(
                        vc, r.doc_id, judge_llm, ontology, vsettings, run_id)
                if res["verified_rate"] is not None:
                    db.record_doc_metrics(
                        vc, r.doc_id, "verify", 0, 0, [], [], r.facts, ["judge"],
                        verified_rate=res["verified_rate"],
                    )
                vusage = cost.flush(vc, r.doc_id, run_id)
                vc.commit()
                r.tokens += vusage["total_tokens"]
                res["tokens"] = vusage["total_tokens"]
                return res

        if targets:
            with ThreadPoolExecutor(max_workers=settings.concurrency) as vpool:
                vfuts = [(r, vpool.submit(verify_one, r)) for r in targets]
                for r, fut in vfuts:
                    try:
                        res = fut.result()
                    except Exception as e:
                        emit("verify_error", r.doc_id, r.path, error=str(e))
                        continue
                    emit("verified", r.doc_id, r.path, verified_rate=res["verified_rate"],
                         contradictions=len(res["contradictions"]),
                         tokens=res.get("tokens", 0))
    return reports


def _write_doc(conn, doc_id, sha, path, meta, xs, emb, settings, predicates, emit=None, md=None,
               source_uri=None, source_modified=None,
               vocab_name=None, vocab_mode=None, vocab_version=None, ontology=None,
               business_areas=None, tags=None, source_id=None):
    # Version lineage: same source + new content -> a new version whose facts
    # supersede the prior versions' matching facts. Re-ingesting identical
    # content (same doc_id) keeps its version; re-ingesting an OLD version never
    # supersedes newer ones (prior = strictly lower versions). Fact rows are
    # never mutated — supersession is a pointer on the new fact and visibility
    # resolves current truth; as_of/known_at reconstruct every past state.
    version = 1
    prior_ids: list[str] = []
    prev_latest = None
    existing = conn.execute(
        "SELECT version FROM pro_documents WHERE id = %s", (doc_id,)
    ).fetchone()
    if existing:
        version = existing[0]
        if source_uri:
            prior_ids = [r[0] for r in conn.execute(
                "SELECT id FROM pro_documents WHERE source_uri = %s AND id <> %s "
                "AND version < %s", (source_uri, doc_id, version),
            ).fetchall()]
    elif source_uri:
        row = conn.execute(
            "SELECT id, version FROM pro_documents WHERE source_uri = %s AND id <> %s "
            "ORDER BY version DESC, ingested_at DESC LIMIT 1",
            (source_uri, doc_id),
        ).fetchone()
        if row:
            prev_latest, version = row[0], row[1] + 1
            prior_ids = [r[0] for r in conn.execute(
                "SELECT id FROM pro_documents WHERE source_uri = %s AND id <> %s "
                "AND version < %s", (source_uri, doc_id, version),
            ).fetchall()]
    # controlled-vocabulary binding: open mode links subjects/objects to
    # preferred terms and assigns vocabulary types; closed mode additionally
    # drops relations whose subject is out-of-vocabulary (objects must match
    # or be literal values) or whose predicate is outside the merged ontology
    vocab_id = None
    closed = False
    discarded = 0
    oov_hits: dict[tuple, str] = {}
    fuzzy_hits: list[tuple] = []
    vocab_label = vocab_name
    if vocab_version or vocab_name:
        from . import vocab as vocab_mod

        if vocab_version:
            # explicit version binding (canary): staged versions allowed
            vrow = conn.execute(
                "SELECT mode, name FROM pro_vocabularies WHERE id = %s", (vocab_version,)
            ).fetchone()
            if vrow:
                vocab_id = vocab_version
                closed = (vocab_mode or vrow[0]) == "closed"
                vocab_label = vocab_label or vrow[1]
        else:
            v = vocab_mod.active_by_name(conn, vocab_name)
            if v:
                vocab_id = v["id"]
                closed = (vocab_mode or v["mode"]) == "closed"

    sensitive = False
    if source_id is not None:
        srow = conn.execute(
            "SELECT sensitive FROM pro_data_sources WHERE id=%s", (source_id,)
        ).fetchone()
        sensitive = bool(srow and srow[0])
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type, meta, "
        "source_uri, version, source_modified, vocab_name, vocab_mode, vocab_version, format, "
        "business_areas, tags, source_id, sensitive) "
        "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (id) DO UPDATE SET sha256=EXCLUDED.sha256, path=EXCLUDED.path, "
        "title=EXCLUDED.title, doc_type=EXCLUDED.doc_type, meta=EXCLUDED.meta, "
        "source_uri=COALESCE(EXCLUDED.source_uri, pro_documents.source_uri), "
        "source_modified=COALESCE(EXCLUDED.source_modified, pro_documents.source_modified), "
        "vocab_name=COALESCE(EXCLUDED.vocab_name, pro_documents.vocab_name), "
        "vocab_mode=COALESCE(EXCLUDED.vocab_mode, pro_documents.vocab_mode), "
        "vocab_version=COALESCE(EXCLUDED.vocab_version, pro_documents.vocab_version), "
        "format=EXCLUDED.format, "
        "business_areas=COALESCE(EXCLUDED.business_areas, pro_documents.business_areas), "
        "tags=COALESCE(EXCLUDED.tags, pro_documents.tags), "
        "source_id=COALESCE(EXCLUDED.source_id, pro_documents.source_id), "
        "sensitive=EXCLUDED.sensitive",
        (doc_id, sha, str(path), meta.title, meta.doc_type,
         json.dumps(meta.model_dump(mode="json")), source_uri, version, source_modified,
         vocab_name, vocab_mode, vocab_id, profiles.file_format(path), business_areas,
         tags, source_id, sensitive),
    )
    if prev_latest:
        conn.execute(
            "UPDATE pro_documents SET superseded_by = %s WHERE id = %s",
            (doc_id, prev_latest),
        )
        db.audit(conn, "version", {"doc_id": doc_id, "source_uri": source_uri,
                                   "version": version, "supersedes_doc": prev_latest})
    old_ids = sorted(set(_superseded_doc_ids(conn, doc_id, meta)) | set(prior_ids))
    vf = meta.effective_from
    if vf is None and source_modified is not None and hasattr(source_modified, "date"):
        vf = source_modified.date()

    seen: set[tuple] = set()
    rows: list[tuple] = []
    link_rows: list = []
    confs: list[float] = []
    anchors: list[bool] = []
    ent_new = 0
    types = {resolve.norm_name(e.name): e.type for x in xs for e in x.entities}
    for x in xs:
        for r in x.relations:
            key = (extract.norm(r.subject), extract.norm(r.predicate),
                   extract.norm(r.object), extract.norm(r.evidence))
            if key in seen:
                continue
            seen.add(key)
            subj_raw, obj_raw = r.subject, r.object
            etype = types.get(resolve.norm_name(r.subject), "Concept")
            if etype == "Concept":
                etype = predicate_type(r.predicate, "subject", ontology)
            link_info = None
            if vocab_id:
                canonical, vtype, matched, via = vocab_mod.link_term(
                    conn, vocab_id, subj_raw, context=r.evidence, embedder=emb)
                if matched:
                    subj_raw, etype = canonical, vtype
                    link_info = (canonical, via)
                    if via == "fuzzy":
                        fuzzy_hits.append((r.subject, canonical))
                else:
                    if any(c.isalpha() for c in r.subject):
                        oov_hits[(r.subject, "subject")] = r.evidence
                    if closed:
                        discarded += 1
                        continue
                ocan, _ot, omatched, ovia = vocab_mod.link_term(
                    conn, vocab_id, obj_raw, context=r.evidence, embedder=emb)
                if omatched:
                    obj_raw = ocan
                    if ovia == "fuzzy":
                        fuzzy_hits.append((r.object, ocan))
                else:
                    if any(c.isalpha() for c in r.object):
                        oov_hits[(r.object, "object")] = r.evidence
                        if closed:
                            discarded += 1
                            continue
                if closed and ontology and r.predicate not in ontology.predicates:
                    discarded += 1
                    continue
            subject, _, created = resolve.resolve_entity(
                conn, subj_raw, etype, settings.resolve_threshold,
            )
            ent_new += int(created)
            object_ = resolve.resolve_object(conn, obj_raw, settings.resolve_threshold)
            sup = _link_supersedes(conn, old_ids, subject, r.predicate)
            conf = confidence.score_relation(
                subject, r.predicate, object_, r.evidence,
                known_predicates=predicates,
                subject_known=not created,
                has_valid_from=vf is not None,
            )
            offset, section = evidence.locate(md, r.evidence) if md else (None, None)
            rows.append((subject, r.predicate, object_, r.evidence, vf, sup, conf,
                         offset, section))
            link_rows.append(link_info)
            confs.append(conf)
            ev_tokens = evidence.tokens(evidence.norm(r.evidence))
            anchors.append(
                evidence.coverage(subject, ev_tokens) >= 1.0
                and evidence.coverage(object_, ev_tokens) >= 1.0
            )

    if vocab_id and (oov_hits or fuzzy_hits):
        vocab_mod.record_signals(conn, vocab_label, meta.doc_type, oov_hits, fuzzy_hits)

    if not rows:
        db.audit(conn, "ingest", {"doc_id": doc_id, "facts": 0,
                                  "vocab_discarded": discarded})
        return 0, ent_new, confs, anchors

    ids = [r[0] for r in conn.execute(
        "INSERT INTO pro_facts "
        "(doc_id, subject, predicate, object, evidence, valid_from, status, supersedes, "
        "confidence, evidence_offset, section) "
        "SELECT %s, s, p, o, e, vf, 'candidate', sup, conf, off, sec "
        "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[], "
        "%s::bigint[], %s::real[], %s::int[], %s::text[]) "
        "AS t(s,p,o,e,vf,sup,conf,off,sec) RETURNING id",
        (doc_id,
         [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows],
         [r[3] for r in rows], [r[4] for r in rows], [r[5] for r in rows],
         [r[6] for r in rows], [r[7] for r in rows], [r[8] for r in rows]),
    ).fetchall()]

    if vocab_id and any(link_rows):
        conn.executemany(
            "INSERT INTO pro_vocab_links(fact_id, vocab_id, term, via) VALUES (%s,%s,%s,%s)",
            [(fid, vocab_id, term, via)
             for fid, li in zip(ids, link_rows) if li for term, via in [li]],
        )

    texts = [f"{r[0]} {r[1]} {r[2]}" for r in rows]
    if emit:
        emit("embed", doc_id, str(path), started=True)
    vecs = embed_cached(conn, emb, texts, settings.embed_batch)
    conn.executemany(
        "INSERT INTO pro_fact_vectors(fact_id, vec) VALUES (%s,%s) "
        "ON CONFLICT (fact_id) DO NOTHING",
        [(fid, db.vec_literal(vecs[text_sha(t)])) for fid, t in zip(ids, texts)],
    )
    if emit:
        emit("embed", doc_id, str(path), vectors=len(ids), model=emb.model)
    db.audit(conn, "ingest", {"doc_id": doc_id, "facts": len(rows), "supersedes_links":
                              sum(1 for r in rows if r[5] is not None),
                              "vocab_discarded": discarded})
    return len(rows), ent_new, confs, anchors
