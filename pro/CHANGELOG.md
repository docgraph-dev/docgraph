# Changelog — DocGraph Pro

## 0.1.0

- Plugin package: mounts as `docgraph pro` via the core `docgraph.plugins` entry point;
  standalone `docgraph-pro` script; core untouched.
- Postgres + pgvector store on pg8000 (pure Python — no native libpq; runs under
  strict Application Control policies). Thread-safe connection pool.
- Append-only bitemporal governance: corrections and supersession insert new fact
  rows (`supersedes` chains, transitive closure); reviews are append-only;
  reject revives the predecessor, accept re-hides it; full audit trail.
- Hybrid retrieval: tsvector GIN (BM25-style) + pgvector HNSW ANN, RRF fusion;
  temporal filters on both legs; modes hybrid/text/vector.
- Entity resolution: canonical names, alias table, pg_trgm fuzzy auto-merge,
  manual `merge` command.
- Confidence scoring: transparent heuristics (evidence coverage, ontology, dates).
- Speed: global LLM thread pool across all chunks/docs, sha256 incremental skip,
  content-hash embedding cache, batched unnest inserts, lazy CLI imports,
  auto-ANALYZE after bulk writes (hybrid search p50 ~10 ms at 5k facts).
- Embeddings: OpenAI-compatible endpoint first, local fastembed (ONNX) fallback;
  `reindex` for model/dimension switches; migrate guards real table dimension.
- Graph analytics: PageRank, Louvain communities, shortest paths, neighborhoods;
  JSON + GraphML export of the temporally-visible graph.
- Interfaces: REST API (FastAPI), extended MCP server (12 tools), rich CLI.
- Live team dashboard (`/dashboard`): SSE stream over the append-only `pro_events`
  log — models in use, per-document stage + elapsed time + stage timeline,
  success/failure/skip with reasons, run history, and per-document entity /
  relationship drill-down with verbatim evidence. Works across processes:
  CLI ingestions appear live in every connected browser.
- `bench`: synthetic write-throughput + hybrid-search latency benchmark.
- Scale architecture: durable Postgres work queue (`pro enqueue`) + horizontally
  scalable workers (`pro worker`, SKIP LOCKED claims, exponential-backoff retries,
  dead-letter, sha256 idempotency, complexity hints, cross-filesystem path mapping);
  one job = one dashboard run across the whole worker fleet; queue depth / docs-min /
  worker panels on the dashboard; `pro queue` CLI.
- Containers: `pro/Dockerfile` + full compose stack (pgvector, GPU vLLM with
  Qwen2.5-3B-Instruct, team dashboard on 0.0.0.0:8000, replicated workers);
  vLLM for production inference, Ollama stays the dev default; LLM call timeout
  (`DOCGRAPH_PRO_LLM_TIMEOUT`) surfaces hung generations as failed documents.
- `pro corpus`: reproducible benchmark corpus of real open-access medical research
  papers (Europe PMC + NCBI efetch fallback, JATS → markdown).
- Multi-format ingestion: PDF / DOCX / PPTX / XLSX / HTML / email via docling
  (`[pdf]` extra, layout-aware + OCR); container images ship CPU torch + docling;
  per-format end-to-end tests with generated office fixtures.
- Worker embedder-dimension guard (fail fast on store/provider mismatch) and
  in-batch heartbeats so long batches stay visible on the fleet panel.
- Extraction accuracy: ontology-constrained predicate vocabulary in the JSON
  schema + predicate normalization (supersession links survive phrasing drift);
  metadata-noise instructions + few-shot in the extraction prompt; structure-aware
  chunking (atomic tables, section headings, sentence-boundary splits, snapped
  overlap); hardened evidence gate (dehyphenation-tolerant verbatim match, clause
  minimums, subject/object coverage, numeric-token anchoring); version-digit
  merge blocking + borderline-alias review queue (`pro aliases / alias-approve /
  alias-reject`); docling ACCURATE table mode + OCR pinned.
- Gold-standard accuracy harness: per-format fixtures with gold + noise relations
  assert the gate keeps exactly the gold set (precision/recall 1.0 on fixtures).
- Accuracy metrics: `pro evaluate` reports precision/recall/F1 per format and
  overall against an annotated gold corpus, in two tiers — strict (normalized-
  triple multiset match) and relaxed (predicate + token-containment, tolerates
  wording elaboration); `--live` measures end-to-end extraction with the
  configured model; JSON reports via `--json/--out`; `metrics.py` +
  `goldcorpus.py` modules.
- Per-document accuracy metrics (gate pass rate, mean confidence, anchor
  strength, judge-verified rate) stored in `pro_doc_metrics`, shown in the
  dashboard drawer with history; `pro metrics` CLI + `GET /documents/{id}/metrics`.
- Accuracy refinement (`pro refine`, `POST /documents/{id}/refine`, dashboard
  button): multi-method re-processing (standard + fine chunking + LLM entailment
  judge with predicate correction), vote/judge consensus, append-only application
  (accepted/rejected reviews + new facts), before/after metrics, live SSE progress.
- Tiered extraction: deterministic regex tier first (policy/medical relation
  patterns, verbatim sentence evidence); transparent quality score decides
  embed-directly vs escalate-to-LLM; escalations recorded with reason + tier-1
  score; `--llm-only` / `DOCGRAPH_PRO_TIERED` / `DOCGRAPH_PRO_TIER_THRESHOLD`.
- Cascading extraction (`cascade.py`): deterministic regex → GLiNER zero-shot NER
  (`[ml]` extra) → small LLM → big LLM. Cheap tiers handle most documents; a
  unified quality score (yield + gate rate + diversity + confidence) gates each
  tier. The small→big LLM step is judge-gated: the bigger model runs only when a
  sampled entailment verified-rate is below `DOCGRAPH_PRO_BIG_THRESHOLD`. Winning
  tier + verified-rate recorded per document. Big tier disabled by default
  (`DOCGRAPH_PRO_BIG_MODEL` empty); enable on production compute. Global chunk
  parallelism preserved.
- Throughput tuning: extraction `max_tokens=1536` cap eliminates runaway
  generations (also fixes context-overflow chunk failures); measured +43%
  document throughput on the reference laptop. Speed sweep (`pro/perf_probe.py`):
  on a firmware-capped GPU moderate parallelism wins (parallel 8 > 4 > 16); q8 KV
  and larger models reduced throughput. 3B Q4 + parallel 8 + bf16 KV + cap is the
  optimal local config (~0.20 chunks/s, 83 tok/s); 7B Q4 was ~7x slower and scored
  lower on the gold benchmark — bigger is not better under this cap.
- Dashboard: explicit before → after refinement comparison in the document
  drawer; "Re-processed for accuracy" panel (escalations + refinements with
  before/after gate/confidence/verified/facts); ↻ re-processed row badge;
  `pro reprocessed` CLI + `GET /reprocessed`.
- Dashboard ops console: inline actions (accept/reject facts, approve/reject
  aliases, retry dead-letter, refine); document filter/sort/pagination;
  dead-letter panel with retry; alias review queue panel; throughput sparkline
  (docs/min) and per-stage p50/p95 latency from `pro_stage_times`. New endpoints:
  `/queue/dead`, `/queue/{id}/retry`, `/aliases` (+approve/reject),
  `/metrics/throughput`, `/metrics/stages`.
- Self-correction (Phase 1): standard verification stage on ingest
  (`DOCGRAPH_PRO_VERIFY`, sampled entailment judge) quarantines unentailed facts
  with append-only reviews; contradiction detection (`pro_contradictions`,
  same subject+predicate with conflicting objects); correction feedback store
  (`pro_feedback`) capturing every human + judge verdict as labeled learning data.
  `pro contradictions` / `pro feedback` CLI; `/contradictions` / `/feedback` API.
- Self-learning (Phase 2): `pro learn` mines the feedback store into learned
  predicate aliases (`pro_learned_aliases`, applied during normalization so the
  ontology learns phrasing drift) and a dynamic few-shot bank (`pro_examples`,
  high-confidence verified facts injected into the extraction prompt by document
  type). `pro export-training` emits verified pairs as instruction-tuning JSONL
  for LoRA fine-tuning. Learning is explicit and auditable.
- Self-improvement (Phase 3): every `pro evaluate` run is recorded to
  `pro_evaluations` (strict/relaxed P/R/F1, latency, config) so accuracy/cost
  trends are queryable. Champion/challenger promotion (`pro promote`, `pro
  champion`) installs a new best config only if it beats the champion on relaxed
  F1 AND stays within a latency budget — no silent regression; promotion is
  audited and reversible (`--force` overrides). Cost-aware routing (`pro routing
  --learn`) learns, per document type, which cascade tier gives the best
  accuracy-per-cost from recorded metrics; the cascade skips cheap tiers that
  history shows will only escalate (and only when those tiers were actually
  measured). Drift monitoring (`pro drift`) compares recent verified-rate /
  confidence against the historical baseline and raises an audited alert on
  degradation. Active learning (`pro review-queue`) surfaces the lowest-confidence
  visible facts most worth human review. New API: `/evaluations`, `/champion`,
  `/promote`, `/routing` (+`/routing/learn`), `/drift`, `/review-queue`.
- Self-improvement dashboard panels: champion card, drift-monitor card (stable /
  DEGRADED with recent-vs-baseline verified-rate and sample sizes), an evaluation
  history F1 trend chart (relaxed vs strict, champion marked) with inline promote,
  a cost-aware routing table with a Learn-routing action, and an active-learning
  review queue with accept/reject. `/drift` gains an `audit` flag so dashboard
  polling is read-only and does not spam the audit log (the CLI still alerts).
- Smart ML-tier routing: the cascade learns, per document type, whether the
  GLiNER ML tier is worth running (`pro_ml_routing`). From recorded ingest
  metrics it computes the ML win-rate (gliner wins / (wins + escalations)); when
  the ML tier rarely wins it is bypassed — regex still runs (cheap), then
  straight to the LLM. Targets the medical-corpus bottleneck where ~49 s/doc of
  CPU GLiNER ran serially before escalating anyway (measured win-rate ~0.2 for
  Article/Journal Article, 0 for most types).
- Robust ML-routing learning: the win-rate is shrunk toward the global prior
  (`prior_strength` pseudo-observations) so small-sample types borrow fleet
  experience, and the skip decision uses a Wilson score upper bound (at
  `confidence`, default 0.80) — skip only when even the optimistic estimate is
  below `win_threshold` (default 0.5, cost-aware: GLiNER only pays off above ~0.8
  win-rate, so confidently-below-0.5 is sound). Deliberately conservative:
  borderline types keep running the ML tier until the evidence is convincing. Tunable via
  `learn_ml_routing(prior_strength, win_threshold, confidence)`. Stores
  `win_rate_adj` + `upper_bound` for transparency (shown in CLI/API/dashboard).
  `pro routing --learn` / `POST /routing/learn` learn it; `pro routing` /
  `GET /routing` expose `ml_routing` + `skip_ml`.
- Speed + accuracy pass: expanded the deterministic regex tier from 11 to 18
  ontology predicates (`requires`, `applies_to`, `part_of`, `located_in`,
  `increases_to`, `decreases_to`, `reports`) — more relations extracted cheaply
  and verbatim-evidenced, fewer LLM escalations. Few-shot selection now prefers
  predicate diversity (best example per relation type before repeating any).
  Confidence calibration (`pro_conf_calibration`, `pro learn`) maps the heuristic
  score to empirical acceptance rates from review outcomes. The active-learning
  review queue gains an opt-in `--impact` mode (`/review-queue?impact=true`) that
  prioritizes low-confidence facts about central entities (calibrated confidence
  × PageRank), so corrections that propagate furthest surface first; default
  polling stays a fast confidence ordering. New `GET /calibration`.
- Robust self-correction (judge keystone): a single judge reject no longer
  quarantines a fact. A grounding guard keeps facts whose subject+object are
  strongly anchored in the evidence (`DOCGRAPH_PRO_VERIFY_GUARD`, coverage ≥ 0.8)
  — fixing the measured judge false-negatives (0% acceptance on well-grounded
  high-confidence facts). Genuinely suspect (weakly-grounded) rejects are
  re-judged once and quarantined only on consensus (`DOCGRAPH_PRO_VERIFY_CONSENSUS`).
  Verification now targets the least-confident facts first. Contradictions are
  conservatively auto-resolved (keep newer valid_from / clearly higher confidence,
  reject the other append-only; ambiguous pairs stay open for humans).
- Knowledge-graph quality & trust: cross-document **corroboration** — agreeing
  triples (same normalized subject/predicate/object) from different documents are
  linked (`pro_corroboration`, detected on ingest like contradictions); the earliest
  fact is canonical and supporting sources boost its *effective* confidence
  (`corroborated_confidence`, conservative √n boost) without mutating fact rows
  (append-only). `pro corroboration [--learn]` · `GET /corroboration`; the document
  graph and impact review queue expose the support count. **Literal/entity
  separation** — value leaves (quantities/dates that are not graph participants)
  attach to their subject as attributes instead of becoming nodes, so PageRank /
  communities run over true entities. **Consistent entity typing** — predicate
  context (`ontology.PREDICATE_TYPES`) infers subject/object types (e.g. `treats` →
  Treatment/Disease) in the regex tier and write path instead of blanket `Concept`.
- Knowledge-graph reasoning & retrieval: rule-based **link prediction**
  (`reasoning.infer_relations`) materializes transitive (`part_of`), symmetric
  (`associated_with`), and inverse (`part_of`→`has_part`) edges into `pro_inferred`
  — separate from extracted facts, each with its rule + supporting fact ids.
  **Domain/range validation** (`reasoning.validate_triples`) flags ill-typed triples
  against `PREDICATE_TYPES`. **Graph cache** — `analytics.build_graph` is cached by a
  cheap data signature (fact/review/entity/alias counts + max ids) so analytics and
  the impact queue stop rebuilding it per call; cleared on truncate; export copies
  before mutating. **Graph-aware retrieval** — `search.search_graph` returns hybrid
  seeds plus the surrounding subgraph (hops); faceted filters (predicate / doc_id /
  min_confidence) on search. **Semantic entity resolution** (`resolve.semantic_aliases`)
  proposes review aliases for embedding-similar entities trigram misses (same type,
  version-digit safe, never auto-merge). **Evidence provenance** — `evidence_offset`
  + `section` stored per fact (located in the source markdown at write time).
  New CLI: `infer`, `inferred`, `validate`, `resolve-semantic`; new API: `/inferred`,
  `/infer`, `/validate`, `/search/graph`, `/resolve/semantic`, search facets.
- Interactive knowledge-graph viewer in the dashboard: a self-contained
  force-directed graph (no external libraries) with entity-type colors, degree-sized
  nodes, predicate-labeled directed edges, drag/zoom/pan, hover tooltips, and
  click-to-expand a node's neighborhood. Search any entity or load the top entities;
  hop selector (1–3). New `analytics.graph_view` + `GET /graph/view` (ego subgraph or
  top-N by degree). The document drawer gains an "Explore in graph" button that
  centers the viewer on the document's entities.
- Smarter, autonomous learning: **learn from negatives** — rejected extractions
  (with reasons, hard/low-confidence first) are mined into `pro_negative_examples`
  and injected into the extraction prompt as contrastive "do NOT extract" examples.
  **Feature-based confidence calibration** — a logistic-regression model
  (`pro_calibration_model`) trained on feedback verdicts over evidence coverage,
  predicate-known, confidence, and corroboration features; applied at read time
  (fact rows stay immutable). **Active-learning sampling** — `review_queue` gains
  `uncertainty` (nearest the decision boundary) and `committee` (verdicts disagree)
  strategies alongside confidence/impact. **Autonomous improvement loop** —
  `improve_cycle` re-mines feedback + re-learns routing + checks drift (drift-triggered
  re-learning); `pro improve-cycle` / `pro auto-improve --interval` and
  `POST /improve/cycle`; `pro evaluate --auto-promote` promotes a beating challenger
  automatically. **Reliable reasoning** — `infer_relations` filters source facts by
  `min_confidence` (default 0.7) and weights derived confidence by the weakest source
  × a per-rule reliability weight, so noisy extractions no longer propagate.
  New `GET /calibration/model`.
- Professional dashboard redesign: a fixed left **sidebar** with themed pages —
  **Overview** (pipelines, documents, throughput, fleet), **Knowledge Graph** (the
  interactive viewer), **Accuracy & Learning** (champion/drift, evaluation history,
  routing, re-processing), **Review & Governance** (active-learning queue with a
  strategy selector, alias review, dead-letter), and **Upload Documents**. Refined
  app shell (sticky top bar, page headers, card shadows, responsive collapse).
- Folder upload from the dashboard: **browser folder picker** (drag-and-drop or
  choose a folder) uploads files via `POST /upload` (multipart, preserves relative
  paths, path-traversal guarded) into a shared `uploads` volume, then enqueues them;
  and a **server/shared folder path** input enqueues recursively via `/enqueue`.
  New `uploads_dir` setting (`DOCGRAPH_PRO_UPLOAD_DIR`); compose mounts a shared
  `uploads` volume in the dashboard and workers so uploaded files are processable.
- SharePoint ingestion (`[sharepoint]` extra, httpx): sync **SharePoint Online**
  (Microsoft Graph) and **On-Premises** (REST) document libraries into the queue.
  Azure AD app-only auth via direct OAuth POST (no msal); credentials from
  `DOCGRAPH_SP_TENANT_ID / CLIENT_ID / CLIENT_SECRET` (or a supplied
  `DOCGRAPH_SP_TOKEN`). New `pro_sharepoint_sources` registry (site/drive/library/
  folder, enabled flag, delta token, last sync). Online syncs are incremental via
  the Graph delta query with folder scoping and preserved relative paths; expired
  tokens (410) fall back to a full enumeration; unchanged files (size + mtime) skip
  re-download; 401s refresh the token once. CLI `sharepoint-add / -sources / -sync
  / -watch`, REST `GET/POST /sharepoint/sources` + `POST /sharepoint/sync`, and an
  Upload-page panel (add source, per-source Sync/Full, Sync all). Downloads land in
  `<uploads_dir>/sharepoint/<name>/` and enqueue with sha256 dedupe; remote deletes
  are audit-logged only (append-only store). Compose passes `DOCGRAPH_SP_*` to the
  dashboard and ships an optional `sharepoint-watch` service; the image installs
  the extra.
- Fixed a connection-pool lock leak that hung pro-ci at the 6-hour timeout on
  every run since the cascade pass: `Pool.connection()` rolled back only on
  `Exception`, so a `SystemExit` (the domain-error idiom) inside a checkout
  returned the connection to the pool with its transaction still open. The
  fire-and-forget `POST /documents/{id}/refine` hit this when its background
  thread ran after the store was truncated (`refine_document` raises
  `SystemExit` for a missing document): the orphan held ACCESS SHARE locks and
  every later `TRUNCATE`/migrate blocked forever (no deadlock detection — the
  holder is idle). The pool now rolls back on `BaseException`; the refine
  worker catches `SystemExit` and emits `refine_failed`; the refine API test
  patches `refine._make_llm` (module-level import, unreachable by the pipeline
  patch) and waits for the background work. Regression test:
  `test_pool_rolls_back_on_system_exit`.
- Ingestion speed pass (parse/metadata/extraction pipeline): **regex-first
  metadata** — structured heads (policy `Title:` + `Effective from:` lines,
  article H1 + DOI/PMCID) are parsed deterministically and skip the metadata
  LLM entirely (`regex_meta`, `source: "regex"` metadata events); ambiguous
  heads still go to the LLM with a smaller prompt (head 1500 + tail 500 chars,
  was 4000 + 2000). **Parallel ingest verification** — the judge/contradiction/
  corroboration phase runs across documents on the thread pool with per-doc
  pooled connections instead of sequentially; a verify failure emits
  `verify_error` and never fails the ingestion. **Complexity-aware claiming** —
  `claim_batch` orders simple < standard < dense so cheap regex-tier documents
  batch together instead of waiting behind multi-chunk LLM documents (the old
  batch barrier made 0.1 s documents wait ~400 s for their batch's slowest).
- Format-aware extraction + throughput: **CSV parses to markdown tables**;
  a deterministic **table tier** (row label × column header → cell value,
  verbatim row evidence, 2000-relation cap) merges into the regex tier, and the
  evidence gate accepts short markdown rows as complete structured claims
  (coverage + numeric anchoring unchanged). PPTX image placeholders stripped;
  extraction prompt gains slide/bullet verbatim-evidence guidance. Extraction
  chunks 6000 → 12000 chars (overlap 400 → 200) halve LLM call count; workers
  run concurrency 6 / batch 12 against a tuned llama-server (12 slots, 64K ctx,
  `--cache-reuse 256`). Measured on the same 32 medical docs: **741 s → 290 s
  (2.6×)**; mixed-format fleet trial: CSV 0/5 → 2000/2000 + 900/900 kept,
  XLSX/PDF/HTML/DOCX now win on the cheap tier (e.g. arXiv PDF 1450 facts).
- Per-document token cost attribution: every LLM call records the provider-reported
  `usage` against the document + pipeline step (`cost.py`; contextvar binding carried
  into pool threads explicitly). Append-only `pro_doc_usage` — one row per step +
  model — flushed when the write/verify/refine phase commits; failed writes keep
  their cost too. Steps: metadata, extract, big_extract, judge_gate, verify,
  refine_extract, refine_verify, embed (endpoint embeddings only; the local CPU
  embedder reports no tokens). Surfaces: `pro usage [doc_id]` (per-step breakdown,
  or top-cost ranking without an id), REST `GET /documents/{id}/usage` + `GET /usage`,
  a "Token cost" panel in the dashboard document drawer, and `tokens` in
  done/verified events + ingest reports. Documents ingested before this pass have
  no usage rows; cost accrues from new ingestions and refinements.
- Queue-level force re-ingestion: `force` now propagates end-to-end — `pro_queue.force`
  column, `enqueue --force` revives a done/dead row (status/attempts reset, moved to
  the new job; actively claimed rows are left alone), `claim_batch` returns it, and
  the worker's sha256 skip check honors it. Previously force existed only at enqueue
  scan time, so requeued known documents were silently `skipped` by workers and never
  re-processed (found during the cost-attribution corpus re-ingest: 228/290 docs
  marked done with zero work). Regression test: `test_force_enqueue_reprocesses_known_doc`.
- Numeric quality pass — bare values are data, not entities. Live audit found 25
  of the top-120 graph-view nodes purely numeric ('0' degree 180, '-' degree 61,
  IEEE-754 tails like 0.010000000000000009, citation numbers, inverted percentages).
  Fixes: table tier skips placeholder cells (-/NA/null/(4)) and bare-number row
  labels (label-less numeric tables like weather logs have no graph participant);
  evidence gate requires a letter in the subject (kills citation markers,
  percentage subjects, float labels at the source); spreadsheet float artifacts
  rounded to 6 significant digits at parse time (.xlsx/.csv) so evidence stays
  verbatim-consistent; graph builder never makes bare values nodes — value-subject
  facts attach as attributes to the object entity, value-to-value rows stay stored
  but out of the graph. Dataset cell values remain facts (that is the table tier's
  job); they render as literals, not nodes.
- Fragment-subject guard: live audit found 199 pronoun/stopword-only subjects
  ('which' ×65, 'This', 'and neither') and 311 dangling-end truncations
  ('For interpretation of the' ×36, 'Diabetes is one of the') among top-degree
  graph nodes. `evidence.is_fragment` rejects function-word-only phrases and
  clauses ending in a dangling article/preposition/conjunction, for subjects AND
  objects, at the gate (all tiers); uppercase acronyms are exempt so WHO, HER,
  NO and 'supravalvular AS' survive. Extraction prompt gains a complete-noun-phrase
  rule (resolve pronouns or skip). Legacy noise quarantined via append-only
  reviews + force re-ingest, same pass as the numeric cleanup.
- Production reports & metrics suite: **Reports page** (sidebar) with daily
  run-summary charts — documents/day by outcome, facts/day, tokens/day by
  pipeline step, extraction tier mix (100% stacked), quality trends (gate /
  judge-verified / confidence), stage p95 latency/day — plus the full daily
  table, top-cost documents (click-through to the drawer) and a learning/graph
  coverage card (feedback, corroboration, inferred edges, calibration, PageRank).
  7/30/90-day selector, **CSV/JSON export**. Overview gains a last-7-days strip
  (docs/day, tokens/day, success rate, avg gate rate). Backed by `pro_daily_metrics`
  rollup table (`daily.py`): one row per day recomputed from events/metrics/usage/
  stage times, refreshed after each worker batch and ingest run, lazily finalized
  for past days; timestamp indexes on the source tables. New endpoints
  `GET /metrics/daily`, `/metrics/daily/export`, `/metrics/coverage`.
  **Dashboard login**: `DOCGRAPH_PRO_DASHBOARD_PASSWORD` (compose passthrough,
  set in gitignored `pro/.env`) enables a password gate — pure-ASGI middleware
  (SSE-safe), signed HttpOnly session cookie (7 days), branded login page,
  `/login` `/logout` `/session`; empty password keeps dev/test setups open.
- 18M-document scale pass (see PRODUCTION.md for topology, fleet sizing, the
  fact-store decision gate, and provisioning/backfill runbooks):
  **scoped detection** — contradiction/corroboration checks scan only the
  document's own (subject, predicate) keys via indexed joins (5 000-candidate
  cap) instead of the whole visible graph per doc (was O(corpus) per ingest);
  **bounded analytics** — whole-graph PageRank/communities/paths run on a
  bounded recent sample (200 K facts), ego drill-down (`graph_view`, neighbors)
  is exact via indexed SQL expansion (+1 hop classification context), exports
  capped at 500 K facts; the full entity-name scan is gone from interactive
  paths. **Paginated** `/documents` + `/entities` (limit/offset, max 1 000;
  entities page first, aliases fetched per page). **Bulk enqueue** — chunked
  unnest inserts (500/round-trip) with batched dedupe checks. **Claim index** —
  partial expression index matching claim_batch's ORDER BY exactly (index walk,
  not a sort over millions of queued rows). **Rollup throttle + increments** —
  worker batches add volume/cost deltas to today's row; full recompute at most
  once per 60 s. **Lifecycle** — `lifecycle.py` + `pro/scripts/partition_large_tables.py`
  convert events/usage/stage-times/audit to monthly partitions (sequence
  ownership preserved); `pro prune` drops expired partitions (90/30/365/730 d),
  archives done queue rows > 180 d, creates partitions ahead. **CAS uploads** —
  `DOCGRAPH_PRO_STORAGE=cas` shards by sha prefix for millions of files.
  **Production compose** (`docker-compose.prod.yml`, `.env.example`): managed
  DSN, vLLM 7B-AWQ GPU service, N workers, password gate; CPU GLiNER disabled
  (blocks batches on prose — re-enable only with GPU NER). Supersession lookups
  stay index-assisted via trigram GIN on documents(title/meta); facts(object)
  indexed for ego expansion.
- Version lineage + near-real-time SharePoint (user: versions/temporal are
  absolutely critical): **stable source identity** — every ingestion gets a
  `source_uri` (SharePoint `sp:<source>:<relpath>`; normalized file path for
  folder/CLI ingests) carried through queue → worker → `pro_documents`
  (`version`, `superseded_by`, `source_modified` columns). A content change at
  the same source ingests as a linked **new version whose facts auto-supersede**
  the prior versions' matching (subject, predicate) facts — append-only, current
  queries see the latest version, `as_of`/`known_at` reconstruct every past
  state; re-ingesting identical content never bumps the version, re-ingesting an
  old version never supersedes newer ones. `valid_from` defaults to the remote
  modification date when the document has no explicit effective date. Surfaces:
  `GET /documents/{id}/versions`, `pro versions`, drawer **Version history**
  panel (click-through between versions). **Near-real-time sync**: Graph change
  notifications — `GraphClient.subscribe/renew_subscription`,
  `POST /sharepoint/notifications` receiver (validationToken handshake,
  per-source `clientState` secret, password-gate exempt, fire-and-forget delta
  sync with BaseException guard), `pro sharepoint-subscribe`, watch loop
  auto-subscribes/renews (<24 h left) via `DOCGRAPH_SP_WEBHOOK_URL` and
  delta-polls every **60 s** (was 3600) as the safety net; On-Prem polls only.
  `sharepoint-watch` service enabled in both compose files.
- Controlled vocabularies & reference graphs (user mechanism request):
  **vocabularies** — `vocab.py` loads CSV/TSV term sheets (term,aliases,type,
  broader,definition), XLSX (openpyxl), and SKOS/RDF Turtle (rdflib, new `[vocab]`
  extra) into versioned registries (`pro_vocabularies`/`pro_vocab_terms`);
  reloads supersede the previous active version, never delete (append-only,
  old versions queryable). Predicate sheets (name,aliases,subject_type,
  object_type,transitive,symmetric,inverse) merge into the extraction ontology
  (`Ontology` gains aliases/pred_types/rules fields; guided-decoding schema,
  normalization, and reasoning rules all honor them). **Extraction binding**
  per SharePoint source / enqueue / ingest (`--vocab`, `--vocab-mode`): open
  mode links subjects/objects to preferred terms (exact → alias → trigram)
  and assigns vocabulary types; closed mode drops out-of-vocabulary subjects
  and predicates (literal values still allowed as objects). **Reference
  graphs** — `reference.py` imports CSV/TSV edge lists, RDF/Turtle, GraphML
  (networkx, round-trips our export), JSON nodes/edges into a SEPARATE
  versioned layer (`pro_reference_graphs`/`pro_reference_triples`) — browsable
  and searchable, never mixed into extracted-fact search/reasoning. Surfaces:
  CLI vocab-load/-list/-terms + graph-load/-list/-triples, REST /vocabularies
  (+terms) and /reference/graphs (+triples, +entity neighborhood), dashboard
  **Vocabularies & Graphs** page (upload cards, registries, term/triple
  browsers). Examples in examples/vocabularies + examples/reference.
- Advanced ontology-driven production program (three stages, user-approved):
  **A — governance**: load-time validation (duplicate terms, alias collisions,
  hierarchy cycles, predicate conflicts) gates activation; hybrid lifecycle
  staged/active/superseded/rejected — additive changes auto-activate, structural
  changes need ontologist approval, errors reject; approve/reject/rollback
  (append-only); change-classified diffs (alias additions are additive); impact
  analysis (affected docs, measured token estimate from cost attribution,
  dry-run relink, budget gate); canary version binding end-to-end + Wilson-bounded
  canary report. **B — self-correcting loop**: OOV + fuzzy-link signals
  accumulated per document (`pro_vocab_oov`/`pro_vocab_proposals`); proposal
  mining (novel surfaces → new terms, similar surfaces → aliases, concentrated
  rejects on linked terms → mislink flags via `pro_vocab_links` audit);
  ontologist approve/reject → apply builds a new version (additive auto-activates);
  append-only relink pass (corrected copies + supersedes + vector copy, zero LLM
  cost); orchestrated re-ingest (relink for linking-only changes, budgeted
  re-extract for schema changes, over-budget staged for approval); per-document
  metrics carry `vocab_id`; improve-cycle mines proposals and auto-rolls-back
  degraded versions (Wilson-gated, n≥20). **C — advanced linking**: embedding
  disambiguation with ABSTENTION (ambiguous trigram candidates ranked by
  mention-in-context vs term label+definition embeddings; confident → link,
  middling → abstain to OOV/review instead of silent mislink); bounded
  reference-knowledge injection into extraction prompts (canonical names, types,
  definitions + 1-hop reference-graph relations for mentioned terms);
  ontology-grounded verification judge (predicate domain→range vocabulary in the
  judge system prompt). CLI: vocab-approve/reject/rollback/diff/impact/proposals/
  proposal-approve/proposal-reject/apply/relink/reingest; REST governance +
  proposals + reingest endpoints; dashboard status badges, approve/reject, and
  proposals panel.
- Role-based access control (4 roles): **admin** (everything incl. user
  management), **ontologist** (knowledge decisions: fact reviews/corrections,
  aliases, vocabulary governance + proposals, reference graphs, relink/re-ingest
  orchestration, inference), **data_engineer** (pipeline runs: ingest/enqueue/
  upload, queue retries, SharePoint sources/sync, refine, routing-learn),
  **management** (read-only + reports). DB users (`pro_users`, PBKDF2-HMAC-SHA256
  hashes) + server-side revocable sessions (`pro_sessions`, HttpOnly cookie, 7d);
  the env `DOCGRAPH_PRO_DASHBOARD_PASSWORD` bootstraps the first admin on start,
  migrating single-password setups seamlessly. Centralized write-permission rules
  in the pure-ASGI middleware (SSE-safe); all roles read, writes gated; role
  changes/disable/password resets revoke sessions immediately. Admin page (user
  create/role/disable/reset), CLI user-add/-list/-role/-disable/-password,
  dashboard role chip + sign-out + per-role control hiding + 403 notices.
  **Weekly reports** for management: ISO-week aggregation of the daily rollups
  (volume, cost by step, quality, top-cost docs) — Reports page daily/weekly
  toggle, `GET /reports/weekly` + CSV/JSON export. Open dev mode (no users, no
  env password) unchanged.
- **License change: Pro is now dual-licensed AGPL-3.0-or-later OR commercial.**
  Community use under the Affero GPL (network clause included); proprietary
  embedding / managed-service use without AGPL obligations requires a commercial
  license (COMMERCIAL.md draft framework, pending legal review). Core
  (`docgraph-kg`) remains Apache-2.0. Canonical AGPL-3.0 text in pro/LICENSE,
  SPDX headers on all Pro sources, pyproject license metadata, README license
  sections. Applies to releases from this commit forward; earlier Apache-2.0
  releases remain Apache-2.0.
- Commercial license terms finalized (COMMERCIAL.md v1.0): complete agreement
  replacing the draft framework — commercial grant (proprietary embedding +
  managed service, no AGPL obligations), restrictions (no standalone competing
  redistribution), dual-licensing boundary, document-volume tiers with suggested
  GBP list prices (Team £4,900 / Business £14,900 / Enterprise from £39,900),
  true-up, support SLAs (P1 4h/1h), annual auto-renew term, 30-day cure,
  perpetual fallback for versions released during the paid term, compliance
  records via built-in usage data, confidentiality, 90-day warranty, IP
  indemnity, 12-months-fees liability cap, England & Wales law, Order Form
  template. Counsel review recommended before first customer execution.
- Model selection & admin configuration console: **model registry** (`pro_models`)
  with manual registration + **discovery** from any OpenAI-compatible `/v1/models`
  endpoint; API keys write-only/masked. **Per-purpose dropdowns** (extraction,
  judge, big tier, embeddings) + **per-run model override** (dashboard upload/
  enqueue dropdowns, `--model` CLI, REST `model` field → `pro_queue.model_override`).
  **Full configuration console** (admin-only, audited): concurrency, batch,
  cascade/big thresholds, verification enabled/sample/guard/consensus, cascade/ML
  flags — stored in `pro_settings`, resolved per batch through a 30 s cache so
  changes apply **live without restart** (env remains the fallback). Judge reuses
  the run's model unless a distinct judge model is configured; embedder resolved
  per batch/request with a process cache. CLI models/models-discover/config/
  config-set; REST /models + /admin/models* + /admin/config.
- **Adaptive run profiles — self-learning defaults per type of run.** Profiles keyed
  by `doc_type × format` (fallbacks `(type,'*') → ('*','*')`) bundle the run levers:
  tier policy (force-LLM vs cascade), extraction model, chunk size, verify sample,
  cascade threshold. Learned from measured outcomes on every ingest (verified/gate
  rate, tokens/doc, seconds/doc — now recorded per doc with the levers used, plus
  `pro_documents.format`), ranked by Wilson lower bound with a minimum-sample gate
  (default 8). Applied autonomously only on a confident accuracy gain or a ≥15% cost
  cut with no accuracy regression; degraded profiles auto-roll-back to the superseded
  one (Wilson upper bound vs recorded baseline, n≥10); admins can pin a profile to
  freeze it. Budget-capped exploration trials re-extract samples with a mutated
  challenger (dry run — no facts written), promote only confident wins, and track
  daily token spend in `pro_profile_trials` (default cap 200k/day). Wired into the
  pipeline per document and into `improve-cycle`/`auto-improve`; live admin controls
  (`profiles.auto_apply`, `profiles.min_sample`, `profiles.explore_enabled`,
  `profiles.explore_budget`). CLI profiles/profiles-learn/profiles-explore/profile-pin/
  profile-trials; REST /profiles, /profiles/trials, /admin/profiles/{learn,explore,
  {id}/pin} (reads all roles, writes admin); dashboard Accuracy & Learning panel with
  pin/unpin, Learn profiles, Run trials and the trial-verdict history. Every change
  audited; fact rows never mutated.
- **Business areas: per-source cost attribution + token budgets.** Area registry
  (`pro_business_areas`) with per-area token budget on a configurable calendar period
  (monthly/weekly/daily, default monthly) and warn threshold (default 80%). Every data
  source — SharePoint sources, enqueue batches, uploads, direct ingests — is tagged with
  one or more areas (required once any area exists; legacy untagged cost reports as
  'unattributed'); tags flow queue → worker → documents. Token cost splits **evenly**
  across tags into an incremental per-period ledger (`pro_area_spend`) updated at
  cost-flush time, so budget checks are O(areas) at 18M-document scale. Audited
  once-per-period warning/exceeded alerts (`pro_area_alerts`). **Enforcement is
  per-source configurable**: 'stop' (default) holds the source's queued documents at
  claim time while a tagged area is over budget (in-flight docs finish; auto-resume on
  period roll or budget raise; untagged rows never held), 'warn' keeps ingesting; direct
  ingests refused with 409. CLI area-add/-list/-usage + --area/--over-budget on
  ingest/enqueue/sharepoint-add; REST /areas, /areas/usage (CSV export), /admin/areas;
  dashboard Reports spend-vs-budget meters + history, Admin area management, area
  multi-selects + policy on all upload/enqueue/SharePoint forms, held-count in queue panel.
- **Data Engineering section — consolidated data-source registry.** The dashboard's
  Upload Documents page becomes **Data Engineering**: one registry (`pro_data_sources`)
  for SharePoint libraries, server/shared folders and upload batches, each with
  free-form **tags**, **business-area** tags, an optional **token budget** (monthly/
  weekly/daily) and a per-source stop/warn policy; persistent and editable (edit /
  sync-or-re-enqueue / delete, spend-vs-budget + last-run per source). Source spend
  accumulates in full in an incremental `pro_source_spend` ledger at cost-flush time
  alongside the area split; a 'stop' source is held at claim time when EITHER its own
  cap or a tagged area's budget is exceeded (NULL source_id/areas never held — guarded).
  SharePoint connections auto-register (re-registration preserves registry tags/budget);
  uploads register under their source name; `--source` on enqueue/ingest inherits source
  defaults (tags, areas, policy, vocab, model). Tags + source_id flow queue → worker →
  documents. CLI source-add/-list/-sync/-usage/-rm; REST /sources, /sources/usage,
  /sources/{id}/sync, DELETE /sources/{id} (pipeline role), reads all roles.
  Path-mapped scanning: enqueue/ingest scan the DOCGRAPH_PRO_PATH_MAP view (so a
  source registered with host paths syncs from inside containers) while storing paths
  and source_uri in the original namespace — stable identity across filesystem views.
- **Source intake parameters that drive processing.** Each registered data source
  now carries: **mode** (realtime = high-priority queue lane + every-cycle/webhook
  sync; batch = on schedule), **sensitive** (content restricted to admin/ontologist
  via a SQL-level visibility filter across search/documents/entities/graph/history/
  review-queue/cost leaderboards; denials audited; flag propagates to documents),
  **schedule** (manual / every N minutes / hourly / daily HH:MM / weekly weekday+time;
  the watch loop runs due sources and advances next_run), **retention_days** (audited
  prune of the source's documents + fact children past the window), **owner**, and
  **allowed_formats** (enforced at enqueue/ingest). CLI source-add gains
  --mode/--sensitive/--freq/--minutes/--at/--weekday/--retention/--owner/--format;
  REST /sources accepts the same; Data Engineering form + registry table show/edit
  all parameters (mode/sensitive badges, schedule + next run, owner, retention).
- **HA-safe scheduler + continuous self-improvement service.** `sources.run_due`
  now CLAIMS due sources with `FOR UPDATE SKIP LOCKED` and a lease on `next_run`
  (realtime +60s, batch +10min) before running — concurrent scheduler replicas
  never double-trigger; a crashed run's lease expires and the source becomes due
  again (at-least-once). Realtime SharePoint sources are excluded from the claim
  (the watch loop already syncs them every cycle). New `auto-improve` compose
  service runs `improve-cycle` hourly (feedback mining, routing, drift, adaptive
  profiles + budget-capped exploration trials) with the workers' inference
  endpoint and corpus view; `sharepoint-watch` gains the corpus path map so
  scheduled folder sources scan correctly from inside the container.
- Tests: 9 pure unit + Postgres integration (auto-skip without a reachable store);
  CI workflow with pgvector service container.
