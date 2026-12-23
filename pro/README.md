# DocGraph Pro

The governed, fast edition of [DocGraph](../README.md). Same promise — any document in,
evidence-backed bitemporal knowledge graph out — on **Postgres + pgvector**, with hybrid
retrieval, entity resolution, append-only governance, graph analytics, a REST API and
extended MCP tools.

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

1. **Deterministic regex** — pattern library (entitlements, approvals, carry-over,
   supersession, issuance, references, treats/causes/associations, measurements,
   dates) with verbatim sentence evidence. No model cost.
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
| Interfaces | CLI + MCP (3 tools) | CLI + REST API + MCP (12 tools) |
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

## Live team dashboard

    docgraph pro serve-api --host 0.0.0.0 --port 8000
    # the team opens http://<host>:8000/dashboard

Every ingestion — CLI, API, or scheduled job — writes stage events to the
`pro_events` log; the dashboard tails them over Server-Sent Events, so everyone
watches the same live view:

- **Models in use**: extraction LLM + endpoint, embedding model + provider.
- **Per document, live**: current stage (parse → metadata → extract → resolve/write
  → embed), chunk progress, elapsed time ticking, stage-timeline bar showing each
  phase's share of wall time.
- **Outcomes**: succeeded / failed / skipped badges with reasons and chunk errors.
- **Drill-down**: click any document to see the entities and relationships it
  created — verbatim evidence, confidence, validity intervals, supersession links.
- Run-history selector, replay for late joiners, auto-reconnect, follow-latest mode.

## REST API

`GET /health` · `GET /search?q=&as_of=&known_at=&limit=&mode=` · `GET /history?term=` ·
`GET /facts/{id}/history` · `GET /documents` · `GET /documents/{id}/graph` ·
`GET /entities` · `GET /analytics/{pagerank,communities,paths,neighbors}` ·
`POST /facts/{id}/correct` · `POST /facts/{id}/review` · `POST /ingest` ·
`GET /audit` · `GET /dashboard` · `GET /events` (SSE) · `GET /runs` ·
`GET /runs/{id}/events`

## Development

    docker compose -f pro/docker-compose.yml up -d
    uv pip install -e ./pro httpx
    uv run pytest pro/tests -q          # integration tests skip without Postgres
    uv run ruff check pro

Apache-2.0 · https://docgraph.co.uk
