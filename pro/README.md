# DocGraph Pro

The governed, fast edition of [DocGraph](../README.md). Same promise — any document in,
evidence-backed bitemporal knowledge graph out — on **Postgres + pgvector**. Pro adds hybrid
retrieval, entity resolution, append-only governance, graph analytics, multi-format ingestion
(PDF / Word / PowerPoint / Excel / scans), a cascading **regex → ML → LLM** extractor,
per-document accuracy metrics and refinement, a live team dashboard with an ops console, a
REST API, extended MCP tools, and a closed **self-correct → self-learn → self-improve** loop.

Pro is a **plugin package**: it mounts itself onto the core CLI as `docgraph pro` through
the `docgraph.plugins` entry point. Core is never modified and never hard-imports Pro.

## Install

    # 1. Start Postgres + pgvector (any instance works; this is the quick way)
    docker compose -f pro/docker-compose.yml up -d db

    # 2. Install Pro (from this repo)
    uv pip install -e ./pro
    # or, once published:
    uv tool install "docgraph-pro[pdf]"

    # 3. Create the schema (probes your embedder for the vector dimension)
    docgraph pro migrate

## Scale: queue + workers (millions of documents/day)

Direct `pro ingest` is the dev/small-batch path. For production volume, decouple
scanning from extraction with the durable Postgres queue:

    docgraph pro enqueue <files-or-dirs> -r --label "nightly batch"   # fast scan, no LLM
    docgraph pro worker --concurrency 32 --batch 16                   # run many of these
    docgraph pro queue                                                # depth, throughput, workers

- **Horizontal scale**: any number of worker processes/containers claim batches with
  `SELECT … FOR UPDATE SKIP LOCKED` — no coordination, no double processing.
- **Idempotent**: queue keyed by sha256; already-ingested documents are skipped.
- **Resilient**: retries with exponential backoff; dead-letter after `max_attempts`
  with the error preserved; every state change is auditable.
- **Complexity-aware**: items carry a simple/standard/dense hint and a priority.
- **One job = one dashboard run**: all workers emit events under the job id, so the
  team watches the whole fleet live (queue depth, docs/min, per-worker counters).
- **Path mapping**: `DOCGRAPH_PRO_PATH_MAP=host/prefix=container/prefix` lets workers
  in containers resolve paths enqueued from another filesystem view.

Throughput math: ingestion is LLM-bound. Point workers at a **vLLM** cluster
(`DOCGRAPH_BASE_URL`), scale workers and inference replicas together, and keep
Postgres pooled. The queue makes every stage observable and every failure recoverable.

## Inference: vLLM for production, Ollama for dev

The full compose stack includes a GPU vLLM server (OpenAI-compatible):

    docker compose -f pro/docker-compose.yml up -d --build
    # team dashboard: http://<host>:8000/dashboard   (containerized, 0.0.0.0)
    # vLLM API:       http://<host>:8001/v1          (Qwen2.5-3B-Instruct)
    # scale workers:  docker compose -f pro/docker-compose.yml up -d --scale worker=4

Workers use local ONNX embeddings (fastembed, CPU — no GPU contention). Ollama
remains the default dev endpoint; any OpenAI-compatible server works.
`DOCGRAPH_PRO_LLM_TIMEOUT` (default 240s) bounds hung generations so they surface
as failed documents, not silent stalls. Workers also self-heal: claims orphaned
by a dead worker are reclaimed after 15 minutes.

**Windows laptop note (Dell Pro Precision / WSL2):** some driver/firmware combos
cap GPU clocks for WSL/GPU-PV (container) compute — vLLM in Docker ran at ~42 tok/s
aggregate while native CUDA boosted fully. The local benchmark therefore uses a
**native llama-server** (llama.cpp, CUDA, OpenAI-compatible, JSON-schema grammars):

    uv run python pro/scripts/fetch_engine.py     # llama-server + Qwen2.5-3B GGUF -> .docgraph/engine
    .docgraph\engine\llama-server.exe --model .docgraph\engine\qwen2.5-3b-instruct-q4_k_m.gguf ^
        --alias qwen2.5-3b --port 8002 --n-gpu-layers 99 --ctx-size 32768 --parallel 8 --jinja

Workers point at `http://host.docker.internal:8002/v1` (see compose). Measured on
this machine: ~22× the WSL vLLM throughput. On Linux servers use the vLLM service
as configured — the cap does not exist there.

## Benchmark corpus

    docgraph pro corpus --count 300 --out benchmarks/corpus/medical

Fetches real open-access medical research papers (Europe PMC search, NCBI efetch
fallback; JATS XML → markdown) across oncogenomics, cardiology, neurology,
immunology and pharmacology — a reproducible, high-complexity ingestion benchmark.

## Quickstart

    docgraph pro ingest examples/policies/annual-leave-2025.md examples/policies/annual-leave-2026.md
    docgraph pro search "annual leave" --as-of 2026-03-03   # 25 days, evidenced
    docgraph pro search "annual leave" --as-of 2026-06-01   # 27 days, evidenced
    docgraph pro history "annual leave"                     # every version, incl. superseded
    docgraph pro analytics pagerank --as-of 2026-06-01
    docgraph pro serve-api --port 8000                      # REST
    docgraph pro serve-mcp                                  # MCP (stdio)

Standalone entry point: `docgraph-pro <command>` is identical to `docgraph pro <command>`.

## Document formats

Markdown and text are native. **PDF, Word (DOCX), PowerPoint (PPTX), Excel (XLSX)**,
HTML and email parse through [docling](https://github.com/docling-project/docling)
(the `[pdf]` extra) — layout-aware, with tables and OCR for scans:

    uv pip install -e "./pro[pdf]"          # host
    # container images include it by default (CPU torch, no CUDA bloat)

Every format flows through the same pipeline: parse → metadata → evidenced
extraction → resolution → append-only facts. Queue workers accept mixed-format
batches; Excel sheets become markdown tables, slides become per-slide text.
Legacy binary formats (`.doc`, `.ppt`, `.xls`) are not supported — save as OOXML.

## SharePoint ingestion

Sync document libraries from **SharePoint Online** (Microsoft Graph) or
**SharePoint On-Premises** (REST) straight into the ingestion queue — the
`[sharepoint]` extra (httpx):

    uv pip install -e "./pro[sharepoint]"     # container images include it

Auth is Azure AD **app-only** (client credentials): register an app with Graph
`Sites.Read.All` (Online) or an ACS low-trust app principal at the site collection
(On-Prem), then export the credentials — they never touch the database:

    export DOCGRAPH_SP_TENANT_ID=... DOCGRAPH_SP_CLIENT_ID=... DOCGRAPH_SP_CLIENT_SECRET=...

Register sources and sync (CLI, REST API, or the dashboard's Upload page):

    docgraph-pro sharepoint-add --name policies --site-url https://contoso.sharepoint.com/sites/policy --folder Policies/2026
    docgraph-pro sharepoint-add --name archive --backend onprem --site-url https://sp.corp/sites/hr --library "Shared Documents"
    docgraph-pro sharepoint-sync --name policies        # incremental
    docgraph-pro sharepoint-sync --all --full           # full re-list + re-enqueue
    docgraph-pro sharepoint-watch --interval 3600       # scheduled incremental sync

Online syncs are **incremental** via the Graph delta query (the delta token is
stored per source; an expired token falls back to a full enumeration). Files keep
their library folder structure under `<uploads_dir>/sharepoint/<name>/`, unchanged
files (size + mtime) are not re-downloaded, and sha256 dedupe skips known documents
at enqueue. Remote deletions are recorded in the audit log only — the fact store is
append-only. REST endpoints: `GET/POST /sharepoint/sources`, `POST /sharepoint/sync`
(`{"name": ...}` or `{"all": true}`, optional `"full": true`). In compose, the
`DOCGRAPH_SP_*` vars pass through to the dashboard; an optional `sharepoint-watch`
service is included (commented) for scheduled syncs.

## Extraction accuracy

- **Ontology-constrained**: the predicate vocabulary (from `.docgraph/ontology.yaml`,
  with a rich default) is an enum in the extraction JSON schema — guided decoding
  enforces it. Predicates are normalized (`entitled to` → `entitled_to`) so
  supersession links survive phrasing drift across document versions.
- **Metadata noise filtered**: the prompt forbids bibliographic entities/relations
  (DOIs, article IDs, journals, authors) and shows a few-shot example.
- **Structure-aware chunking**: tables stay atomic, sections start at headings,
  over-long paragraphs split at sentence boundaries, overlap is sentence-snapped —
  evidence is never cut in half.
- **Hardened evidence gate**: verbatim match tolerates PDF dehyphenation; evidence
  must be a clause (≥20 chars, ≥5 words) mentioning both subject and object, and
  every numeric token (IDs, doses, years) must be anchored in the quote.
- **Safe entity resolution**: names with different version/year digits never
  auto-merge; borderline trigram matches (0.70–0.85) become review aliases —
  `pro aliases`, `pro alias-approve`, `pro alias-reject`.
- **Measurable**: `pro evaluate` reports **precision / recall / F1** against an
  annotated gold corpus rendered into every format (md/docx/pptx/xlsx/pdf):

      docgraph pro evaluate                 # deterministic gate evaluation (no LLM)
      docgraph pro evaluate --live          # end-to-end with the configured model
      docgraph pro evaluate --live --json --out report.json

  Two tiers: **strict** (normalized-triple exact match, multiset semantics) and
  **relaxed** (same predicate + token-containment ≥ 0.6 on subject and object —
  tolerates wording elaboration like "25 days annual leave" vs "25 days of annual
  leave per leave year"). Reports give per-format and micro-averaged scores for
  both tiers plus the exact missed/false-positive triples. The test suite asserts
  P=R=F1=1.0 for the gate on the gold corpus (`tests/test_office_formats.py`).

## Cascading extraction: regex → ML → LLM, accuracy-gated

Extraction is a **cascade** — cheap tiers handle most documents, expensive ones
run only when accuracy justifies:

1. **Deterministic regex** — pattern library covering 18 ontology predicates
   (entitlements, approvals, carry-over, supersession, issuance, references,
   treats/causes/associations, measurements, dates, requires, applies-to, part-of,
   located-in, increases/decreases-to, reports) with verbatim sentence evidence.
   No model cost.
2. **ML: GLiNER zero-shot NER** (`[ml]` extra) — flexible entity types (strong on
   medical terms) + cue-based relations. CPU, no GPU contention.
3. **Small LLM** — the structured extractor (e.g. Qwen2.5-3B).
4. **Big LLM** — used **only when the judge gate fails**: a sample of the small
   model's facts is checked for entailment, and the bigger model runs only if the
   verified-rate is below `DOCGRAPH_PRO_BIG_THRESHOLD`.

Each tier is scored (yield + evidence-gate rate + predicate diversity +
confidence); the first tier clearing `DOCGRAPH_PRO_CASCADE_THRESHOLD` (0.7) wins
and is embedded directly. The winning tier and verified-rate are recorded per
document; escalations show in the **Re-processed for accuracy** panel (before →
after) with a ↻ row badge. Global chunk parallelism is preserved.

Controls: `DOCGRAPH_PRO_CASCADE=0` falls back to the simple regex tier
(`DOCGRAPH_PRO_TIERED`); `--llm-only` forces the LLM; `DOCGRAPH_PRO_CASCADE_ML=0`
skips GLiNER; `DOCGRAPH_PRO_BIG_MODEL` enables the big tier (empty = disabled,
the default on constrained hardware — enable on production compute).

## Per-document accuracy metrics & refinement

Every ingested document records accuracy proxies (no gold needed): **gate pass
rate** (kept/proposed relations), **mean confidence**, **anchor strength**
(fraction of facts whose evidence fully mentions subject and object), and after
refinement, **judge-verified rate**. They appear in the dashboard's document
drawer (with history) and via `pro metrics <doc-id>` / `GET /documents/{id}/metrics`.

**Refinement** re-processes a document with several methods to raise accuracy —
no model change:

    docgraph pro refine doc:abc123                 # standard + fine + verify
    docgraph pro refine doc:abc123 --methods standard,fine --min-votes 2

- **standard**: re-extract with the production prompt/chunking
- **fine**: finer chunks (3000 chars) — catches relations diluted in big chunks
- **verify**: an LLM judge decides entailment per relation and corrects predicate
  confusion against the ontology (e.g. `issued_by` → `approved_by`)

A relation is kept when the judge entails it, or ≥ `min_votes` extraction methods
propose it. Application is **append-only**: confirmed facts get an `accepted`
review, unconfirmed a `rejected` review, new discoveries are inserted as new
facts; the fact rows themselves are never mutated. The dashboard drawer has a
**Refine accuracy** button (also `POST /documents/{id}/refine`) with live progress
over SSE and a before/after metrics history.

## Self-correcting, self-learning, self-improving

The whole pipeline closes the loop: it checks its own output, learns from every
correction, and measures/promotes better configurations — all append-only and auditable.

### Phase 1 — self-correction

- **Verification on ingest** (`DOCGRAPH_PRO_VERIFY=1`, default on): a sampled entailment
  judge (`DOCGRAPH_PRO_VERIFY_SAMPLE=8`) checks the **least-confident** facts first. A single
  reject does not quarantine: a **grounding guard** keeps facts whose subject+object are
  strongly anchored in the evidence (`DOCGRAPH_PRO_VERIFY_GUARD`, coverage ≥ 0.8 — catches
  judge false-negatives), and weakly-grounded rejects are re-judged and quarantined only on
  **consensus** (`DOCGRAPH_PRO_VERIFY_CONSENSUS`). Quarantine is an append-only `rejected`
  review (`auto-verify`), never a delete.
- **Contradiction detection + auto-resolution**: same subject + predicate with conflicting
  objects is flagged in `pro_contradictions`; conservative auto-resolution keeps the newer
  (`valid_from`) or clearly higher-confidence fact and rejects the other (append-only),
  leaving ambiguous pairs open for humans. `pro contradictions [--all]` · `GET /contradictions`.
- **Feedback store**: every human and judge verdict is logged to `pro_feedback` as labeled
  learning data — the fuel for Phase 2. `pro feedback` · `GET /feedback`.

### Phase 2 — self-learning

    docgraph pro learn                       # mine feedback -> aliases + few-shot bank
    docgraph pro learn --min-count 3 --min-conf 0.8
    docgraph pro export-training out.jsonl   # verified pairs -> LoRA instruction-tuning JSONL

- **Learned predicate aliases**: corrections repeated ≥ `--min-count` times become
  `pro_learned_aliases`, consulted **first** during predicate normalization — the ontology
  learns phrasing drift (`requires approval` → `approved_by`).
- **Dynamic few-shot bank**: high-confidence accepted facts (≥ `--min-conf`) become
  `pro_examples`, injected into the extraction prompt **by document type**, preferring
  predicate diversity (a spread of relation types, not repeats of the most common one).
- **Learn from negatives**: rejected extractions (with reasons, hard/low-confidence first)
  become `pro_negative_examples`, injected as contrastive "do NOT extract" examples —
  the model learns its failure modes, not just its successes.
- **Fine-tuning export**: `export-training` emits verified (evidence → relation) pairs as
  messages-format JSONL for LoRA fine-tuning. Learning is explicit and auditable (`pro audit`).

### Phase 3 — self-improvement

    docgraph pro evaluate --live             # recorded to pro_evaluations (metrics + latency)
    docgraph pro evaluations                 # accuracy/cost history over time
    docgraph pro promote <eval-id>           # champion/challenger gate (--force to override)
    docgraph pro champion                    # the active best configuration
    docgraph pro routing --learn             # learn cost-aware tier routing per doc type
    docgraph pro routing --doc-type policy   # recommended tier
    docgraph pro drift                       # recent verified-rate vs historical baseline
    docgraph pro review-queue                # lowest-confidence facts worth human review

- **Evaluation history**: every `pro evaluate` run records strict/relaxed P/R/F1, latency and
  config to `pro_evaluations`, so accuracy/cost trends are queryable. `GET /evaluations`.
- **Champion/challenger promotion**: `pro promote` installs a challenger as champion **only
  if** it beats the champion on relaxed F1 **and** stays within `--latency-budget`× (default
  1.2) the champion's latency — no silent regression. Audited and reversible.
  `GET /champion` · `POST /promote`.
- **Cost-aware routing**: `pro routing --learn` learns, per document type, which cascade tier
  gives the best accuracy-per-cost from recorded metrics; the cascade then skips cheap tiers
  that history shows will only escalate (and only when those tiers were actually measured).
  It also learns whether the **GLiNER ML tier** is worth running: when its win-rate (wins vs
  escalations) is low for a document type, the cascade bypasses it — regex still runs, then
  straight to the LLM — avoiding costly ML overhead that rarely helps (e.g. medical prose).
  The decision is robust to small samples: the win-rate is shrunk toward the global prior,
  and a Wilson upper bound must be confidently below the threshold before skipping (so a
  borderline type keeps running until the evidence is convincing).
  `GET /routing` · `POST /routing/learn`.
- **Drift monitoring**: `pro drift` compares recent verified-rate / confidence against the
  historical baseline and raises an audited alert on degradation. `GET /drift`.
- **Active learning**: `pro review-queue` samples facts worth human review by strategy —
  `confidence` (lowest), `uncertainty` (nearest the decision boundary), `committee`
  (verdicts disagree), or `--impact` (low-confidence × central entities, calibrated
  confidence × PageRank). `GET /review-queue?strategy=…`.
- **Feature-based calibration**: `pro learn` trains a logistic-regression model
  (`pro_calibration_model`) on feedback verdicts over evidence-coverage / predicate /
  confidence / corroboration features, applied at read time (fact rows stay immutable).
  `GET /calibration` (binned) · `GET /calibration/model`.
- **Autonomous improvement loop**: `pro improve-cycle` re-mines feedback (aliases, ±examples,
  calibration), re-learns routing, and checks drift (degradation triggers re-learning);
  `pro auto-improve --interval N` runs it on a schedule. `pro evaluate --auto-promote`
  promotes a challenger that beats the champion automatically. `POST /improve/cycle`.
- **Reliable reasoning**: link prediction only uses facts above `min_confidence` (default
  0.7) and weights derived confidence by the weakest source × a per-rule reliability weight,
  so noisy extractions don't propagate into nonsense derived edges.

> **Honest caveat:** correction quality is bounded by judge quality — a small (3B) judge can
> false-negative a valid fact. The recovery loop is built in: the verdict is logged as
> feedback, and a human can re-accept the fact (append-only), which Phase 2 then learns from.

## Knowledge-graph quality

- **Cross-document corroboration** — agreeing triples from different documents are linked
  (`pro_corroboration`, detected on ingest). The earliest fact is canonical; supporting
  sources boost its *effective* confidence (conservative √n) without mutating fact rows.
  `pro corroboration [--learn]` · `GET /corroboration`; support counts show in the document
  graph and the impact review queue.
- **Literals vs entities** — value leaves (quantities/dates that aren't graph participants)
  attach to their subject as attributes rather than becoming nodes, so PageRank and
  communities run over true entities instead of being skewed by values.
- **Consistent entity typing** — predicate context infers types (`treats` → Treatment/Disease,
  `located_in` → …/Location) in the regex tier and write path, not blanket `Concept`.
- **Reasoning** — rule-based link prediction (transitive `part_of`, symmetric
  `associated_with`, inverse `has_part`) materializes *derived* edges in `pro_inferred`
  with their rule + supporting facts, separate from extracted facts. Domain/range
  validation flags ill-typed triples. `pro infer` / `pro inferred` / `pro validate`.
- **Graph-aware retrieval** — `GET /search/graph` returns hybrid seeds plus the surrounding
  subgraph (multi-hop); search supports faceted filters (predicate / doc / min-confidence).
- **Semantic entity resolution** — `pro resolve-semantic` proposes review aliases for
  embedding-similar entities that trigram misses (e.g. "heart attack" ↔ "myocardial
  infarction"); same-type, version-digit safe, never an auto-merge.
- **Evidence provenance** — each fact records its source char offset + section heading.
- **Fast analytics** — the visible graph is cached by data signature, so PageRank /
  communities / paths / impact-review reuse it instead of rebuilding per call.

## What Pro adds over core

| Area | Core (v0.x) | Pro |
|---|---|---|
| Retrieval | `LIKE %term%` substring | Hybrid BM25 (`tsvector` GIN) + pgvector ANN (HNSW), RRF fusion |
| Supersession | heuristic, **mutates** `valid_to` | append-only fact chains; transitive, review-aware visibility |
| Corrections | — | `pro correct` inserts a new version; history is immutable |
| Review | status column | append-only reviews; reject revives the predecessor, accept re-hides it |
| Entities | raw strings | canonical names + alias table + trigram fuzzy resolution + manual merge |
| Confidence | — | transparent heuristic score per fact (evidence coverage, ontology, dates) |
| Analytics | GraphML export | PageRank, Louvain communities, shortest paths, neighborhoods, JSON/GraphML |
| Interfaces | CLI + MCP (3 tools) | CLI + REST API + MCP (12 tools) + live dashboard |
| Formats | Markdown / text | PDF / DOCX / PPTX / XLSX / HTML / email / scans (docling) |
| Extraction | single LLM pass | cascading regex → GLiNER → small LLM → judge-gated big LLM; accuracy metrics + refinement |
| Self-improvement | — | verification + feedback, learned aliases / few-shot, champion promotion + routing + drift + review queue |
| Speed | sequential LLM calls, no cache | global thread pool, sha256 incremental skip, batched writes, embedding cache |

## Bitemporal model (append-only)

`pro_facts` rows are **never updated or deleted**. A correction or a superseding document
inserts a new row linked by `supersedes`. Reviews are append-only rows too. One predicate
answers every temporal query:

> visible(at `as_of`, known at `known_at`) = not rejected · valid interval covers `as_of` ·
> recorded by `known_at` · no non-rejected **descendant** recorded by `known_at` has taken
> effect by `as_of`.

Consequences you can rely on:

- Rejecting a successor **revives** its predecessor (the bad claim never took effect).
- Correcting a rejected fact hides the revived predecessor again (transitive chains).
- `--known-at` reconstructs exactly what the system knew at any past instant.

## Speed design

- **One global thread pool** (`--concurrency`, default 8) caps LLM calls across all chunks
  of all documents; metadata and chunk extraction run in parallel.
- **Incremental ingest**: files whose sha256 is already stored are skipped with zero LLM calls.
- **Embedding cache** keyed by `sha256(text) + model`: identical claims are embedded once ever.
- **Batched writes**: facts insert in a single `unnest` round-trip; embeddings in batches;
  pooled connections, GIN/HNSW/trgm indexes; auto-`ANALYZE` after bulk writes so query
  plans are right immediately (measured: 5000 facts at ~1000 facts/s, hybrid search
  p50 ~10 ms / p95 ~13 ms on a laptop Docker pgvector via `pro bench`).
- **Pure-Python driver** (`pg8000`): no native libpq to load, so Pro runs under strict
  endpoint Application Control policies and on any platform Postgres reaches.
- **Lazy imports**: `docgraph --help` stays instant even with Pro installed.

Measure it on your store (synthetic, no LLM):

    docgraph pro bench --facts 5000 --queries 100

## Embeddings

`DOCGRAPH_PRO_EMBED_PROVIDER=auto` (default) uses the OpenAI-compatible endpoint already
configured for core (`DOCGRAPH_BASE_URL` / `DOCGRAPH_API_KEY`, model
`DOCGRAPH_PRO_EMBED_MODEL`, default `nomic-embed-text`) and **falls back to local ONNX**
(`fastembed`, `BAAI/bge-small-en-v1.5`) when the endpoint is unreachable. Force either with
`endpoint` or `local`. Switching to a model with a different dimension: `docgraph pro reindex`.

## Configuration

| Env | Default | Meaning |
|---|---|---|
| `DOCGRAPH_PRO_DSN` | `postgresql://docgraph:docgraph@localhost:55432/docgraph` | Postgres DSN |
| `DOCGRAPH_PRO_EMBED_PROVIDER` | `auto` | `auto` / `endpoint` / `local` |
| `DOCGRAPH_PRO_EMBED_MODEL` | `nomic-embed-text` | endpoint embedding model |
| `DOCGRAPH_PRO_LOCAL_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed model |
| `DOCGRAPH_PRO_CONCURRENCY` | `8` | global LLM thread cap |
| `DOCGRAPH_PRO_EMBED_BATCH` | `64` | embedding batch size |
| `DOCGRAPH_PRO_RESOLVE_THRESHOLD` | `0.85` | trigram auto-merge threshold |
| `DOCGRAPH_PRO_POOL_MAX` | `16` | connection pool ceiling |
| `DOCGRAPH_PRO_LLM_TIMEOUT` | `240` | per-call LLM timeout (s); hung generations fail the doc |
| `DOCGRAPH_PRO_PATH_MAP` | _(empty)_ | `host/prefix=container/prefix;…` cross-filesystem path mapping |
| `DOCGRAPH_PRO_TIERED` | `1` | simple regex-first tier (used when cascade is off) |
| `DOCGRAPH_PRO_TIER_THRESHOLD` | `0.7` | regex-tier quality score to accept vs escalate |
| `DOCGRAPH_PRO_CASCADE` | `1` | full regex → ML → LLM cascade |
| `DOCGRAPH_PRO_CASCADE_ML` | `1` | include the GLiNER ML tier |
| `DOCGRAPH_PRO_CASCADE_THRESHOLD` | `0.7` | quality score a cheap tier must clear to win |
| `DOCGRAPH_PRO_GLINER_MODEL` | `gliner-community/gliner_small-v2.5` | GLiNER zero-shot NER model |
| `DOCGRAPH_PRO_BIG_MODEL` | _(empty)_ | big-LLM tier model; empty = disabled (enable on prod compute) |
| `DOCGRAPH_PRO_BIG_THRESHOLD` | `0.7` | judge verified-rate below which the big tier runs |
| `DOCGRAPH_PRO_JUDGE_SAMPLE` | `6` | facts sampled for the small→big judge gate |
| `DOCGRAPH_PRO_VERIFY` | `1` | verification stage on ingest (self-correction) |
| `DOCGRAPH_PRO_VERIFY_SAMPLE` | `8` | facts sampled for ingest verification |
| `DOCGRAPH_SP_TENANT_ID` | _(empty)_ | Azure AD tenant for SharePoint app-only auth |
| `DOCGRAPH_SP_CLIENT_ID` | _(empty)_ | app registration client id |
| `DOCGRAPH_SP_CLIENT_SECRET` | _(empty)_ | app registration client secret |
| `DOCGRAPH_SP_TOKEN` | _(empty)_ | supplied bearer token (skips token acquisition) |

Workers also read the core endpoint vars: `DOCGRAPH_BASE_URL`, `DOCGRAPH_MODEL`,
`DOCGRAPH_API_KEY` (any OpenAI-compatible server — vLLM, llama-server, Ollama, Azure).

## Live team dashboard

    docgraph pro serve-api --host 0.0.0.0 --port 8000
    # the team opens http://<host>:8000/dashboard

Every ingestion — CLI, API, or scheduled job — writes stage events to the
`pro_events` log; the dashboard tails them over Server-Sent Events, so everyone
watches the same live view.

The dashboard is a **professional multi-page app** with a left sidebar organizing themed
pages: **Overview** (live monitoring), **Knowledge Graph** (interactive viewer),
**Accuracy & Learning** (champion / drift / evaluations / routing / re-processing),
**Review & Governance** (active-learning queue, aliases, dead-letter), and **Upload
Documents**.

**Folder upload** — point to documents to ingest, two ways:
- **Browser upload**: choose or drag-and-drop a folder of documents; files upload via
  `POST /upload` to a shared `uploads` volume and join the queue.
- **Server / shared folder**: type a folder path already on the server; it is enqueued
  recursively via `/enqueue`. Both show queued / duplicate / already-ingested counts.

- **Models in use**: extraction LLM + endpoint, embedding model + provider.
- **Per document, live**: current stage (parse → metadata → extract → resolve/write
  → embed), chunk progress, elapsed time ticking, stage-timeline bar showing each
  phase's share of wall time.
- **Outcomes**: succeeded / failed / skipped badges with reasons and chunk errors.
- **Drill-down**: click any document to see the entities and relationships it
  created — verbatim evidence, confidence, validity intervals, supersession links.
- Run-history selector, replay for late joiners, auto-reconnect, follow-latest mode.

Everything is **grouped and summarised with drill-down**: active pipelines collapse into
per-run groups with stage chips you can expand; re-processed documents group likewise with
a before → after detail view.

**Ops console** — act without leaving the dashboard:

- **Inline actions**: accept / reject any fact, approve / reject borderline aliases, retry a
  dead-letter item, refine a document's accuracy — all append-only.
- **Documents table**: filter, sort and paginate across the whole store.
- **Dead-letter panel**: failed documents with the preserved error and one-click re-queue.
- **Alias review queue**: borderline entity matches awaiting a decision.
- **Performance**: a throughput sparkline (docs/min, last 60 min) and per-stage p50 / p95
  latency from `pro_stage_times`.
- **Document drawer**: accuracy metrics with history, an explicit before → after refinement
  comparison, and a **Refine accuracy** button with live SSE progress.
- **Self-improvement panels**: champion card, drift monitor (stable / DEGRADED), an
  evaluation-history F1 trend chart with inline **promote**, a cost-aware routing table with
  **Learn routing**, and an active-learning review queue with accept / reject.
- **Interactive knowledge-graph viewer**: a self-contained force-directed graph (no external
  libraries) — entity-type colors, degree-sized nodes, predicate-labeled edges, drag / zoom /
  pan, hover tooltips, and click-to-expand a node's neighborhood. Search an entity or load the
  top entities; the document drawer's **Explore in graph** button centers it on that document.

## REST API

FastAPI (`docgraph pro serve-api`), the same surface the dashboard uses.

**Search & history** — `GET /health` · `GET /search?q=&as_of=&known_at=&limit=&mode=` ·
`GET /history?term=` · `GET /facts/{id}/history`

**Documents & entities** — `GET /documents` · `GET /documents/{id}/graph` ·
`GET /documents/{id}/metrics` · `GET /entities` · `GET /reprocessed`

**Governance (append-only)** — `POST /facts/{id}/correct` · `POST /facts/{id}/review` ·
`GET /aliases` · `POST /aliases/{alias}/approve` · `POST /aliases/{alias}/reject` ·
`GET /contradictions` · `GET /feedback` · `GET /audit`

**Ingest, queue & fleet** — `POST /ingest` · `POST /enqueue` · `GET /queue/stats` ·
`GET /queue/dead` · `POST /queue/{id}/retry` · `GET /workers` · `GET /runs` ·
`GET /runs/{id}/events`

**Analytics** — `GET /analytics/{pagerank,communities,paths,neighbors}`

**Accuracy & self-improvement** — `POST /documents/{id}/refine` ·
`GET /metrics/throughput` · `GET /metrics/stages` · `GET /evaluations` · `GET /champion` ·
`POST /promote` · `GET /routing` · `POST /routing/learn` · `GET /drift` · `GET /review-queue`

**Dashboard & live stream** — `GET /dashboard` · `GET /events` (SSE, `Last-Event-ID` replay)

## CLI at a glance

`docgraph pro <command>` (or `docgraph-pro <command>`):

| Group | Commands |
|---|---|
| Store | `migrate` · `reindex` · `bench` · `audit` |
| Ingest & scale | `ingest` · `enqueue` · `worker` · `queue` · `corpus` |
| Query | `search` · `history` · `entities` · `analytics` · `export` |
| Governance | `correct` · `review` · `merge` · `aliases` · `alias-approve` · `alias-reject` |
| Accuracy | `evaluate` · `metrics` · `reprocessed` · `refine` |
| Self-correction | `contradictions` · `feedback` |
| Self-learning | `learn` · `export-training` |
| Self-improvement | `evaluations` · `promote` · `champion` · `routing` · `drift` · `review-queue` |
| Serve | `serve-api` · `serve-mcp` |

## Development

    docker compose -f pro/docker-compose.yml up -d
    uv pip install -e ./pro httpx
    uv run pytest pro/tests -q          # integration tests skip without Postgres
    uv run ruff check pro

Apache-2.0 · https://docgraph.co.uk
