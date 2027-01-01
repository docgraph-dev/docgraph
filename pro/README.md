# DocGraph Pro

The governed, fast edition of [DocGraph](../README.md). Same promise — any document in,
evidence-backed bitemporal knowledge graph out — on **Postgres + pgvector**. Pro adds hybrid
retrieval, entity resolution, append-only governance, graph analytics, multi-format ingestion
(PDF / Word / PowerPoint / Excel / scans), a cascading **regex → ML → LLM** extractor,
per-document accuracy metrics and refinement, **per-document token cost attribution**,
**version lineage with automatic temporal supersession**, **controlled vocabularies and
reference-graph integration**, **near-real-time SharePoint sync**, daily **Reports** with
CSV/JSON export, a password-gated live team dashboard with an ops console, a REST API,
extended MCP tools, and a closed **self-correct → self-learn → self-improve** loop.

Production sizing for corpus-scale deployments (18M+ documents): see
**[PRODUCTION.md](PRODUCTION.md)** — topology, GPU fleet sizing, the fact-store decision
gate, and provisioning/backfill runbooks.

Pro is a **plugin package**: it mounts itself onto the core CLI as `docgraph pro` through
the `docgraph.plugins` entry point. Core is never modified and never hard-imports Pro.

## Install

    # 1. Start Postgres + pgvector (any instance works; this is the quick way)
    docker compose -f pro/docker-compose.yml up -d db

    # 2. Install Pro (from this repo)
    uv pip install -e ./pro
    # extras: [pdf] docling formats · [ml] GLiNER · [sharepoint] httpx · [vocab] rdflib+openpyxl
    uv pip install -e "./pro[pdf,ml,sharepoint,vocab]"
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
  `SELECT … FOR UPDATE SKIP LOCKED` — no coordination, no double processing. The claim
  path is covered by a partial expression index (an index walk, not a sort over millions
  of queued rows); enqueue inserts in bulk chunks (500 files/round-trip).
- **Idempotent**: queue keyed by sha256; already-ingested documents are skipped.
  `enqueue --force` revives done/dead rows for re-processing (actively claimed rows are
  left alone) — the worker honors force end-to-end.
- **Resilient**: retries with exponential backoff; dead-letter after `max_attempts`
  with the error preserved; every state change is auditable.
- **Complexity-aware**: items carry a simple/standard/dense hint and a priority.
- **One job = one dashboard run**: all workers emit events under the job id, so the
  team watches the whole fleet live (queue depth, docs/min, per-worker counters).
- **Path mapping**: `DOCGRAPH_PRO_PATH_MAP=host/prefix=container/prefix` lets workers
  in containers resolve paths enqueued from another filesystem view.
- **Lifecycle at scale**: `pro/scripts/partition_large_tables.py` converts the append-only
  operational tables (events, token usage, stage times, audit) to monthly partitions at
  provisioning; `pro prune` drops expired partitions (90/30/365/730-day retention),
  archives finished queue rows, and creates partitions ahead. `DOCGRAPH_PRO_STORAGE=cas`
  shards uploads by sha prefix so directories stay small at millions of files.
- **Scale-safe query paths**: contradiction/corroboration detection is doc-scoped with
  indexed joins (never a full-corpus scan per ingest); whole-graph analytics run on a
  bounded recent sample while ego drill-down is exact and indexed; `/documents` and
  `/entities` are paginated.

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

Register sources and sync (CLI, REST API, or the dashboard's Data Engineering page):

    docgraph-pro sharepoint-add --name policies --site-url https://contoso.sharepoint.com/sites/policy --folder Policies/2026 --vocab hr-vocabulary
    docgraph-pro sharepoint-add --name archive --backend onprem --site-url https://sp.corp/sites/hr --library "Shared Documents"
    docgraph-pro sharepoint-sync --name policies        # incremental
    docgraph-pro sharepoint-sync --all --full           # full re-list + re-enqueue
    docgraph-pro sharepoint-watch --interval 60         # near-real-time polling safety net

Online syncs are **incremental** via the Graph delta query (the delta token is
stored per source; an expired token falls back to a full enumeration). Files keep
their library folder structure under `<uploads_dir>/sharepoint/<name>/`, unchanged
files (size + mtime) are not re-downloaded, and sha256 dedupe skips known documents
at enqueue. Remote deletions are recorded in the audit log only — the fact store is
append-only. REST endpoints: `GET/POST /sharepoint/sources`, `POST /sharepoint/sync`
(`{"name": ...}` or `{"all": true}`, optional `"full": true`). The `sharepoint-watch`
service is **enabled** in both compose files (no sources configured = harmless no-op).

**Near-real-time updates (Online)** — Graph change notifications push changes in
seconds; 60 s delta polling covers dropped notifications and On-Prem (no webhooks):

    docgraph-pro sharepoint-subscribe --name policies --url https://<public-host>/sharepoint/notifications
    # or set DOCGRAPH_SP_WEBHOOK_URL — the watch loop subscribes and renews automatically

The receiver (`POST /sharepoint/notifications`) performs Graph's validation handshake
and is gated by a per-source `clientState` secret (exempt from the dashboard password —
Graph cannot log in). Subscriptions expire (~3 days); the watch loop renews when <24 h
remain. Latency budget: change → webhook → delta sync → enqueue → worker claim (≤1 s)
→ extraction (seconds for cheap-tier docs, tens of seconds for LLM prose).

**Version lineage** — every synced file has a stable source identity
(`sp:<source>:<relpath>`). An updated file ingests as a **new version whose facts
auto-supersede** the prior version's matching facts (append-only; `as_of`/`known_at`
reconstruct every past state). `valid_from` defaults to the remote modification date.
Sources can bind a controlled vocabulary (`--vocab`, `--vocab-mode open|closed`).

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
  must be a clause (≥20 chars, ≥5 words; short markdown table rows ≥3 words/12 chars)
  mentioning both subject and object, and every numeric token (IDs, doses, years) must
  be anchored in the quote. **Bare values are not entities**: subjects need a letter
  (no citation markers/percentages/float cells) and must not be pronoun-only phrases or
  truncated clauses ending in a dangling function word (`For interpretation of the`);
  uppercase acronyms (WHO, HER, AS) are exempt. The table tier skips placeholder cells
  (`-`, `NA`, `(4)`) and numeric row labels; spreadsheet float artifacts
  (`0.010000000000000009`) are rounded at parse time.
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

## Token cost attribution & daily reports

Every LLM call records its provider-reported usage against the **document and pipeline
step** (`metadata`, `extract`, `big_extract`, `judge_gate`, `verify`, `refine_extract`,
`refine_verify`, `embed` for endpoint embeddings). Usage accumulates per document and
flushes to the append-only `pro_doc_usage` table when the write/verify/refine phase
commits — failed writes keep their cost too.

    docgraph pro usage doc:abc123        # whole-pipeline total + per-step breakdown
    docgraph pro usage                   # top-cost documents ranking
    docgraph pro usage doc:abc123 --json

- **Dashboard**: the document drawer's **Token cost** panel (total, prompt/completion,
  per-step × model table); the **Reports** page aggregates daily.
- **REST**: `GET /documents/{id}/usage` · `GET /usage?limit=N`
- **Events**: `done`/`verified` events and ingest reports carry `tokens`.

**Reports page** — daily run summaries backed by the `pro_daily_metrics` rollup table
(one row per day, refreshed after each worker batch/ingest run, past days lazily
finalized): documents/day by outcome, facts/day, **tokens/day by pipeline step**,
extraction tier mix, quality trends (gate / judge-verified / confidence), stage p95
latency/day, the full daily table, top-cost documents, and a learning/graph coverage
card. 7/30/90-day selector, **CSV/JSON export** (`GET /metrics/daily/export`). The
Overview page carries a last-7-days strip (docs/day, tokens/day, success rate, gate rate).

## Data Engineering: sources, business areas & token budgets

The dashboard's **Data Engineering** page consolidates every ingestion origin —
SharePoint libraries, server/shared folders and browser upload batches — into one
**data-source registry**. Each source carries **tags** (free-form labels for organizing
and filtering), one or more **business areas** (cost ownership), an optional **token
budget** on a calendar period, and a per-source over-budget policy. Sources are
persistent and editable: revisit them to change tags/areas/budget, re-sync SharePoint
or re-enqueue a folder, and watch spend vs budget.

    docgraph pro source-add cardiology-library --kind folder --path /data/cardiology \
        --tag medical --tag 2026 --area Cardiology --budget 20000000 --period monthly \
        --mode realtime --sensitive --freq daily --at 02:00 --retention 365 \
        --owner "Cardiology Data Team" --format pdf --format docx
    docgraph pro source-list               # mode, sensitivity, schedule, budgets, spend
    docgraph pro source-sync cardiology-library   # SharePoint sync / folder re-enqueue
    docgraph pro source-usage --periods 6  # per-source spend history
    docgraph pro source-rm cardiology-library
    docgraph pro enqueue <folder> --source cardiology-library   # inherits its settings
    docgraph pro ingest <file> --source cardiology-library --tag pilot

**Intake parameters drive processing** (all set per source in the Data Engineering
form or `source-add`):

- **Mode** — `realtime`: high-priority queue lane (claimed first) and synced every
  watch cycle / instantly on SharePoint webhooks; `batch`: processed on its schedule.
- **Sensitive** — content (facts, evidence, document text, graph) visible only to
  **admin + ontologist**; filtered at SQL level from search, document/entity lists,
  graph, history, review queue and cost leaderboards for other roles; direct access
  attempts return 404 and are audited (`sensitive_access_denied`). Toggling the flag
  propagates to the source's documents.
- **Schedule** — `manual` / every N `minutes` / `hourly` / `daily --at HH:MM` /
  `weekly --weekday 0..6 --at HH:MM`. The watch loop (`sharepoint-watch` service)
  runs due sources each cycle and advances `next_run`; SharePoint sources also
  delta-sync every cycle as before. Due sources are **claimed with a lease**
  (`FOR UPDATE SKIP LOCKED` + `next_run` lease: realtime +60s, batch +10min), so
  multiple scheduler replicas never double-trigger and a crashed run retries
  after its lease expires. The `auto-improve` service runs the self-improvement
  cycle hourly (feedback mining, routing, drift, adaptive profiles + exploration
  trials); external orchestrators can instead set sources to `manual` and drive
  `POST /sources/{id}/sync` / `pro source-sync` themselves.
- **Retention** — `--retention N` days: the source's documents and their facts
  (vectors, reviews, corroboration, feedback, contradictions, metrics/usage) are
  pruned past the window — audited (`source_retention_prune`), other sources untouched.
- **Owner** — responsible team, shown in the registry.
- **Allowed formats** — e.g. `--format pdf --format docx`; other file types are
  skipped at enqueue/ingest for that source.

A company has multiple **business areas**; area budgets attribute and cap cost per
business unit:

    docgraph pro area-add Cardiology --budget 50000000 --period monthly --warn-pct 80
    docgraph pro area-list                 # current-period spend vs budget + state
    docgraph pro area-usage --periods 6    # spend history + unattributed cost
    docgraph pro enqueue <folder> --area Cardiology --area Research --over-budget stop
    docgraph pro ingest <file> --area Cardiology
    docgraph pro sharepoint-add --name policy-library --site-url ... --area Cardiology

- **Source registry**: `pro_data_sources` holds every registered origin (kind `folder` /
  `upload` / `sharepoint`) with tags, area tags, budget, policy, vocab/model defaults and
  last-run status. SharePoint connections auto-register (and re-registering preserves
  registry tags/budget); uploads register under their source name; `--source` on
  enqueue/ingest inherits the source's settings unless explicitly overridden. Tags and
  `source_id` flow queue → worker → `pro_documents`.
- **Tagging**: area tags are **required once any area exists**; legacy untagged documents
  report as **unattributed**. Free-form tags are optional labels for organizing/filtering.
- **Attribution**: a document's tokens are split **evenly** across its area tags
  (remainder to the first tag) into `pro_area_spend`, and counted **in full** against its
  owning source in `pro_source_spend` — both incremental ledgers updated at cost-flush
  time, so budget checks stay O(areas + sources), no usage-table aggregation at scale.
- **Budgets**: areas and sources each may carry a token budget on a calendar period —
  **monthly / weekly / daily** (configurable, default monthly), reset automatically at
  the boundary. Crossing the warn threshold (default 80%) raises an audited,
  once-per-period alert; at 100% the budget is **exceeded**.
- **Enforcement is per data source**: `stop` (default) holds the source's new documents
  at claim time when **either** a tagged area's budget **or** the source's own cap is
  exceeded — queued, not claimed; in-flight documents finish, and the hold releases
  automatically on the next period or a budget raise. `warn` sources keep ingesting and
  only alert. Direct ingests over a stopped budget are refused (CLI error / HTTP 409).
  The queue panel shows the held count.
- **Surfaces**: Data Engineering page — source table (tags, areas, budget, spend, policy,
  last run; edit / sync / delete), register/edit form, upload-with-registration, queue
  status; Reports page — area spend-vs-budget meters, history, unattributed bucket,
  **CSV export** (`GET /areas/usage?format=csv`); Admin page — area create/edit.
  `GET /sources` · `GET /sources/usage` (all roles read) · `POST /sources` ·
  `POST /sources/{id}/sync` · `DELETE /sources/{id}` (data_engineer/admin) ·
  `GET /areas` · `POST /admin/areas` (admin). Every budget alert is audited
  (`area_budget_*` / `source_budget_*`).

**Access control (4 roles)** — set `DOCGRAPH_PRO_DASHBOARD_PASSWORD` (compose passthrough;
keep it in gitignored `pro/.env`); on first start it bootstraps the **admin** account.
Admin manages users in the dashboard's **Users & Roles** page or via CLI:

    docgraph pro user-add alice <password> --role ontologist
    docgraph pro user-list
    docgraph pro user-role alice data_engineer
    docgraph pro user-disable alice            # --enable to restore
    docgraph pro user-password alice <new>

| Role | Access |
|---|---|
| `admin` | everything, incl. user management, champion promotion, improve-cycle, run-profile learn/explore/pin |
| `ontologist` | knowledge decisions: fact review/correct, aliases, vocabulary governance + proposals, reference graphs, relink/re-ingest orchestration, inference |
| `data_engineer` | pipeline runs: ingest/enqueue/upload, queue retries, SharePoint sources/sync, refine, routing-learn |
| `management` | read-only: dashboards, graph, search, reports, cost, exports |

All roles read; writes are enforced server-side (centralized permission rules in the
SSE-safe ASGI middleware) and hidden in the UI per role. Passwords are PBKDF2-HMAC-SHA256;
sessions are server-side revocable tokens (HttpOnly cookie, 7 days) — role changes,
disable, and password resets take effect immediately. `/login` `/logout` `/session`.
Empty password + no users = open dev mode. Workers and MCP are unaffected (host CLI =
operational access).

**Weekly reports** — the Reports page has a daily/weekly toggle; weekly aggregates
ISO weeks (volume, cost by step, quality, top-cost documents) with CSV/JSON export
(`GET /reports/weekly`, `/reports/weekly/export`). Management lands on Reports by default.

**Models & runtime configuration** — the admin console (Users & Roles page) manages
a model registry and live settings, no restarts:

- **Model registry**: register models manually or **discover** them from any
  OpenAI-compatible endpoint (`/v1/models` — llama-server, vLLM, Ollama, OpenAI…).
  API keys are stored write-only and never shown again (masked in listings).
- **Per-purpose dropdowns**: extraction, judge/verification, big tier, embeddings —
  pick any registered model; “env default” falls back to `DOCGRAPH_MODEL` etc.
- **Per-run override**: choose a model when uploading/enqueuing (dashboard dropdown,
  `--model` on `ingest`/`enqueue`, `model` in the REST bodies) — applies to that
  run/job only.
- **Live settings**: worker concurrency/batch, cascade + big-tier thresholds,
  verification (enabled/sample/guard/consensus), feature flags (cascade, ML tier).
  Workers pick changes up per batch (~30 s cache); every change is audited.

CLI: `pro models`, `pro models-discover <base-url> [--api-key]`, `pro config`,
`pro config-set <key> <value|null>`. REST: `GET /models` (all roles, masked),
`GET/POST /admin/models`, `POST /admin/models/discover`,
`POST /admin/models/{id}/enabled`, `DELETE /admin/models/{id}`,
`GET/POST /admin/config` (admin only).

## Controlled vocabularies & reference graphs

Users can load their own taxonomies and bring existing graphs — versioned, governed,
and bound per source. The `[vocab]` extra (rdflib + openpyxl, both pure Python) is
included in the container images.

**Vocabularies** — CSV/TSV term sheets (`term,aliases,type,broader,definition`), XLSX,
or SKOS/RDF Turtle (`prefLabel`/`altLabel`/`broader`/`definition`):

    docgraph pro vocab-load taxonomy.csv --name hr --mode open
    docgraph pro vocab-load ontology.ttl --name mesh
    docgraph pro vocab-load terms.xlsx --predicates predicates.csv
    docgraph pro vocab-list
    docgraph pro vocab-terms hr "leave"

- **Versioned & append-only**: reloads create a new version and supersede the previous
  active one; old versions stay queryable.
- **Predicate sheets** (`name,aliases,subject_type,object_type,transitive,symmetric,inverse`)
  merge into the extraction ontology: the guided-decoding schema, predicate normalization,
  and reasoning rules all honor them.
- **Extraction binding** per SharePoint source / enqueue / ingest / browser upload
  (`--vocab`, `--vocab-mode`):
  - **open** (default): extracted subjects/objects link to preferred terms
    (exact → alias → trigram fuzzy) and get vocabulary types; out-of-vocab terms pass
    through unchanged.
  - **closed**: relations with out-of-vocabulary subjects or predicates are dropped
    (literal values still allowed as objects); drops are audited.
- Browse: dashboard **Vocabularies & Graphs** page (upload cards, registries, term
  browser), `GET /vocabularies`, `GET /vocabularies/{name}/terms?q=`.

**Production governance** — every load is validated (duplicate terms, alias collisions,
hierarchy cycles, predicate conflicts) and change-classified against the active version.
Hybrid activation: **additive** changes (new terms/aliases) auto-activate; **structural**
changes (removals, renames, type/hierarchy/rule changes) stage for ontologist approval;
errors reject the load. Approve/reject/rollback are append-only and audited.
`pro vocab-impact <id>` shows affected documents, the estimated re-ingestion cost (from
measured tokens/doc), and a dry-run relink sample before you approve. Canary: bind a
staged version to a pilot source (`vocab_version`), compare quality with Wilson-bounded
verdicts (`GET /vocabularies/{id}/canary`).

**Self-correcting loop** — ingestion accumulates out-of-vocabulary surfaces and fuzzy-link
evidence; `pro vocab-proposals --mine` turns them into reviewable proposals (novel surface
→ new term, similar surface → alias, concentrated rejects on a linked term → mislink flag).
Ontologists approve/reject in the dashboard or CLI; `pro vocab-apply <name>` builds a new
version from approved proposals (additive → auto-activates). Applying a change to existing
documents is orchestrated: linking-only changes use a cheap **append-only relink** pass
(corrected copies with supersedes pointers, zero LLM cost); schema changes queue a
**budgeted re-ingestion** — over budget stages for approval, never silently spent.
`pro improve-cycle` mines proposals automatically and rolls back a degraded version once
the evidence is sufficient (Wilson-gated, n≥20).

**Advanced linking** — when trigram candidates are ambiguous, embedding disambiguation
ranks them by mention-in-context vs term label+definition similarity: confident → link,
middling → **abstain** to OOV/review instead of a silent mislink. Extraction prompts for
vocabulary-bound documents receive bounded **reference knowledge** (canonical names,
types, definitions, and 1-hop reference-graph relations for mentioned terms), and the
verification judge sees the predicate vocabulary with domain→range so entailment is
judged against the ontology's semantics. Every link is audited (`pro_vocab_links`:
exact/alias/fuzzy/embedding) — the substrate for mislink detection.

**Reference graphs** — import existing knowledge graphs into a **separate layer** that
never mixes into extracted-fact search, reasoning, or corroboration:

    docgraph pro graph-load edges.csv --name org        # CSV/TSV edge list
    docgraph pro graph-load graph.ttl                   # RDF/Turtle
    docgraph pro graph-load export.graphml              # round-trips our GraphML export
    docgraph pro graph-load graph.json                  # {nodes, edges}
    docgraph pro graph-list
    docgraph pro graph-triples org "leave"

Versioned like vocabularies; browsable via the dashboard triple browser,
`GET /reference/graphs`, `GET /reference/graphs/{name}/triples?q=`, and
`GET /reference/graphs/{name}/entity/{term}` (indexed neighborhood).
Examples: `examples/vocabularies/`, `examples/reference/`.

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
    docgraph pro profiles                    # learned run defaults per doc type × format
    docgraph pro profiles-learn              # re-learn defaults from measured outcomes
    docgraph pro profiles-explore            # budget-capped champion/challenger trials
    docgraph pro profile-pin <id>            # freeze a profile (--unpin to release)
    docgraph pro profile-trials              # trial history with verdicts + token spend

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
- **Adaptive run profiles**: self-learning defaults **per type of run**, keyed by
  `doc_type × format` (e.g. `article × pdf` vs `article × md`) with fallbacks
  `(type, '*') → ('*', '*')`. A profile bundles the levers that shape a run — tier policy
  (force LLM vs cascade), extraction model, chunk size, verify sample, cascade threshold —
  and is learned from measured outcomes (verified/gate rate, tokens/doc, seconds/doc)
  recorded on every ingest. The pipeline resolves the active profile per document and
  applies it automatically. Promotion is **autonomous within statistical safety gates**:
  minimum sample (default 8 docs), Wilson lower-bound ranking, and either a confident
  accuracy gain or a ≥15% cost reduction with no accuracy regression. Degradation is
  detected against the profile's recorded baseline and **auto-rolled-back** to the
  superseded profile (Wilson upper bound, n≥10). Admins can **pin** any profile to freeze
  it. Every activation/rollback/pin is audited; fact rows are never touched.
  `GET /profiles` · `POST /admin/profiles/learn` · `POST /admin/profiles/{id}/pin`.
- **Budget-capped exploration**: `pro profiles-explore` (or the improve cycle with
  `profiles.explore_enabled`) re-extracts small samples of recent documents with a
  mutated challenger config — a **dry run, no facts written** — compares Wilson bounds
  against the incumbent, and promotes only confident improvements. Spend is capped by a
  daily token budget (`profiles.explore_budget`, default 200k) tracked in
  `pro_profile_trials`; every trial records its verdict and token cost.
  `GET /profiles/trials` · `POST /admin/profiles/explore`.
- **Autonomous improvement loop**: `pro improve-cycle` re-mines feedback (aliases, ±examples,
  calibration), re-learns routing, checks drift (degradation triggers re-learning), and
  adapts run profiles (learn → drift rollback → optional exploration trials);
  `pro auto-improve --interval N` runs it on a schedule. `pro evaluate --auto-promote`
  promotes a challenger that beats the champion automatically. `POST /improve/cycle`.
  Profile autonomy is configurable live from the admin console: `profiles.auto_apply`,
  `profiles.min_sample`, `profiles.explore_enabled`, `profiles.explore_budget`.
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
  communities run over true entities instead of being skewed by values. Bare values never
  become nodes even if older ingestions registered them as entities; value-subject facts
  attach to the object entity, value-to-value rows stay stored but out of the graph.
- **Bounded analytics at corpus scale** — whole-graph PageRank/communities/paths run on a
  bounded recent-fact sample (200K facts); ego drill-down (`graph_view`, neighbors) is
  exact via indexed SQL expansion. Full-graph exports beyond 500K facts are a batch job
  (see PRODUCTION.md).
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
| Versions | heuristic supersession | stable source identity, version lineage, auto-supersession on update, `pro versions` |
| Vocabularies | fixed ontology | loadable CSV/XLSX/SKOS taxonomies + predicate sheets, open/closed per-source binding |
| External graphs | — | reference-graph import (CSV/RDF/GraphML/JSON), separate versioned layer |
| Cost | — | per-document per-step token attribution, daily reports, CSV/JSON export |
| Connectors | — | SharePoint Online (Graph delta + webhooks) / On-Prem REST, near-real-time |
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

**Version lineage** — every ingestion carries a stable `source_uri` (SharePoint item
path, or the normalized file path for folder/CLI ingests). A content change at the same
source ingests as a **new version** (`pro_documents.version`, `superseded_by`) whose
facts auto-supersede the prior versions' matching (subject, predicate) facts. Current
queries see the latest version; time travel reconstructs the rest. Re-ingesting identical
content never bumps the version; re-ingesting an old version never supersedes newer ones.
Inspect: `pro versions <doc-id>` · `GET /documents/{id}/versions` · the drawer's
**Version history** panel (click-through between versions).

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
| `DOCGRAPH_PRO_DASHBOARD_PASSWORD` | _(empty)_ | dashboard/API login password; empty = open (dev default) |
| `DOCGRAPH_PRO_UPLOAD_DIR` | `uploads` | shared upload directory (volume in compose) |
| `DOCGRAPH_PRO_STORAGE` | `paths` | `paths` or `cas` (sha-prefix sharded content-addressed uploads) |
| `DOCGRAPH_PRO_VERIFY_GUARD` | `0.8` | evidence coverage that protects a fact from a single judge reject |
| `DOCGRAPH_PRO_VERIFY_CONSENSUS` | `1` | re-judge weakly-grounded rejects; quarantine only on consensus |
| `DOCGRAPH_SP_TENANT_ID` | _(empty)_ | Azure AD tenant for SharePoint app-only auth |
| `DOCGRAPH_SP_CLIENT_ID` | _(empty)_ | app registration client id |
| `DOCGRAPH_SP_CLIENT_SECRET` | _(empty)_ | app registration client secret |
| `DOCGRAPH_SP_TOKEN` | _(empty)_ | supplied bearer token (skips token acquisition) |
| `DOCGRAPH_SP_WEBHOOK_URL` | _(empty)_ | public `https://<host>/sharepoint/notifications` for near-real-time push |

Workers also read the core endpoint vars: `DOCGRAPH_BASE_URL`, `DOCGRAPH_MODEL`,
`DOCGRAPH_API_KEY` (any OpenAI-compatible server — vLLM, llama-server, Ollama, Azure).

## Live team dashboard

    docgraph pro serve-api --host 0.0.0.0 --port 8000
    # the team opens http://<host>:8000/dashboard

Every ingestion — CLI, API, or scheduled job — writes stage events to the
`pro_events` log; the dashboard tails them over Server-Sent Events, so everyone
watches the same live view.

The dashboard is a **professional multi-page app** with a left sidebar organizing themed
pages: **Overview** (live monitoring + last-7-days strip), **Knowledge Graph** (interactive
viewer), **Reports** (daily run-summary charts, cost leaderboard, CSV/JSON export),
**Accuracy & Learning** (champion / drift / evaluations / routing / re-processing),
**Review & Governance** (active-learning queue, aliases, dead-letter), **Vocabularies &
Graphs** (taxonomy/reference-graph loading and browsing), and **Data Engineering**
(consolidated data sources with tags, business areas and budgets, uploads, queue status).
Set `DOCGRAPH_PRO_DASHBOARD_PASSWORD` to require login (signed session cookie; empty =
open dev default).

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
  comparison, a **Token cost** panel (whole pipeline + per-step × model), a **Version
  history** panel (click-through between versions), and a **Refine accuracy** button with
  live SSE progress.
- **Reports page**: daily charts (outcomes, facts, tokens by step, tier mix, quality trends,
  stage p95), 7/30/90-day selector, full daily table, CSV/JSON export, top-cost documents,
  learning/graph coverage card.
- **Self-improvement panels**: champion card, drift monitor (stable / DEGRADED), an
  evaluation-history F1 trend chart with inline **promote**, a cost-aware routing table with
  **Learn routing**, an active-learning review queue with accept / reject, and an
  **adaptive run profiles** panel — active profile per type × format (tier policy, model,
  chunk size, verified rate, tokens/doc, s/doc), admin **pin/unpin**, **Learn profiles** /
  **Run trials** actions, and the exploration-trial history with verdicts and token spend.
- **Interactive knowledge-graph viewer**: a self-contained force-directed graph (no external
  libraries) — entity-type colors, degree-sized nodes, predicate-labeled edges, drag / zoom /
  pan, hover tooltips, and click-to-expand a node's neighborhood. Search an entity or load the
  top entities; the document drawer's **Explore in graph** button centers it on that document.

## REST API

FastAPI (`docgraph pro serve-api`), the same surface the dashboard uses.

**Search & history** — `GET /health` · `GET /search?q=&as_of=&known_at=&limit=&mode=` ·
`GET /history?term=` · `GET /facts/{id}/history`

**Documents & entities** — `GET /documents?limit=&offset=` · `GET /documents/{id}/graph` ·
`GET /documents/{id}/metrics` · `GET /documents/{id}/usage` · `GET /documents/{id}/versions` ·
`GET /entities?limit=&offset=` · `GET /reprocessed`

**Governance (append-only)** — `POST /facts/{id}/correct` · `POST /facts/{id}/review` ·
`GET /aliases` · `POST /aliases/{alias}/approve` · `POST /aliases/{alias}/reject` ·
`GET /contradictions` · `GET /feedback` · `GET /audit`

**Ingest, queue & fleet** — `POST /ingest` · `POST /enqueue` · `GET /queue/stats` ·
`GET /queue/dead` · `POST /queue/{id}/retry` · `GET /workers` · `GET /runs` ·
`GET /runs/{id}/events`

**Analytics** — `GET /analytics/{pagerank,communities,paths,neighbors}`

**Accuracy & self-improvement** — `POST /documents/{id}/refine` ·
`GET /metrics/throughput` · `GET /metrics/stages` · `GET /evaluations` · `GET /champion` ·
`POST /promote` · `GET /routing` · `POST /routing/learn` · `GET /drift` · `GET /review-queue` ·
`GET /profiles` · `GET /profiles/trials` · `POST /admin/profiles/learn` ·
`POST /admin/profiles/explore` · `POST /admin/profiles/{id}/pin` (admin only)

**Cost & reports** — `GET /usage?limit=` · `GET /metrics/daily?days=` ·
`GET /metrics/daily/export?days=&format=csv|json` · `GET /metrics/coverage` ·
`GET /areas` · `GET /areas/usage?periods=&format=csv|json` · `POST /admin/areas` (admin) ·
`GET /sources` · `GET /sources/usage` · `POST /sources` · `POST /sources/{id}/sync` ·
`DELETE /sources/{id}` (pipeline)

**Vocabularies & reference graphs** — `POST /vocabularies` (multipart) ·
`GET /vocabularies?all=` · `GET /vocabularies/{name}/terms?q=` ·
`GET /vocabularies/{id}/validation|diff|impact|canary` ·
`POST /vocabularies/{id}/approve|reject|reingest` · `POST /vocabularies/rollback` ·
`POST /vocabularies/mine` · `GET /vocabularies/proposals` ·
`POST /vocabularies/proposals/{id}/approve|reject` · `POST /vocabularies/{name}/apply-proposals` ·
`POST /reference/graphs` (multipart) · `GET /reference/graphs` ·
`GET /reference/graphs/{name}/triples?q=` · `GET /reference/graphs/{name}/entity/{term}`

**SharePoint** — `GET/POST /sharepoint/sources` · `POST /sharepoint/sync` ·
`POST /sharepoint/notifications` (Graph webhook receiver, clientState-gated)

**Auth & admin** — `GET/POST /login` (username+password) · `POST /logout` · `GET /session` ·
`GET/POST /admin/users` · `POST /admin/users/{username}/role|disable|password` (admin only)

**Reports** — `GET /reports/weekly?weeks=` · `GET /reports/weekly/export?weeks=&format=csv|json`

**Dashboard & live stream** — `GET /dashboard` · `GET /events` (SSE, `Last-Event-ID` replay)

## CLI at a glance

`docgraph pro <command>` (or `docgraph-pro <command>`):

| Group | Commands |
|---|---|
| Store | `migrate` · `reindex` · `bench` · `audit` · `prune` |
| Ingest & scale | `ingest` · `enqueue` (`--force`, `--vocab`, `--model`) · `worker` · `queue` · `corpus` |
| Models & config | `models` · `models-discover` · `config` · `config-set` |
| Query | `search` · `history` · `entities` · `analytics` · `export` · `versions` |
| Governance | `correct` · `review` · `merge` · `aliases` · `alias-approve` · `alias-reject` |
| Accuracy & cost | `evaluate` · `metrics` · `reprocessed` · `refine` · `usage` |
| Vocabularies & graphs | `vocab-load` · `vocab-list` · `vocab-terms` · `vocab-approve` · `vocab-reject` · `vocab-rollback` · `vocab-diff` · `vocab-impact` · `vocab-proposals` · `vocab-proposal-approve` · `vocab-proposal-reject` · `vocab-apply` · `vocab-relink` · `vocab-reingest` · `graph-load` · `graph-list` · `graph-triples` |
| SharePoint | `sharepoint-add` · `sharepoint-sources` · `sharepoint-sync` · `sharepoint-watch` · `sharepoint-subscribe` |
| Self-correction | `contradictions` · `feedback` |
| Self-learning | `learn` · `export-training` |
| Self-improvement | `evaluations` · `promote` · `champion` · `routing` · `drift` · `review-queue` · `improve-cycle` · `auto-improve` |
| Adaptive profiles | `profiles` · `profiles-learn` · `profiles-explore` · `profile-pin` · `profile-trials` |
| Data engineering | `source-add` (mode/sensitive/schedule/retention/owner/formats) · `source-list` · `source-sync` · `source-usage` · `source-rm` · `area-add` · `area-list` · `area-usage` · `sharepoint-watch` (scheduler) (+ `--source`/`--tag`/`--area`/`--over-budget` on `ingest`/`enqueue`) |
| Users (RBAC) | `user-add` · `user-list` · `user-role` · `user-disable` · `user-password` |
| Serve | `serve-api` · `serve-mcp` |

## Development

    docker compose -f pro/docker-compose.yml up -d
    uv pip install -e "./pro[pdf,ml,sharepoint,vocab]" httpx
    uv run pytest pro/tests -q          # integration tests skip without Postgres
    uv run ruff check pro

**Test isolation (important):** the test fixture truncates *every* pro table. Always
point tests at a disposable database, never the live store:

    # PowerShell
    $env:DOCGRAPH_PRO_TEST_DSN="postgresql://docgraph:docgraph@localhost:55432/docgraph_test"
    # cmd
    set "DOCGRAPH_PRO_TEST_DSN=postgresql://docgraph:docgraph@localhost:55432/docgraph_test"
    uv run pytest pro/tests -q

The `docgraph_test` database exists on the compose Postgres; create it once with
`CREATE DATABASE docgraph_test` if needed. Core `tests/` are SQLite-based and safe
without the variable.

## License

DocGraph Pro is **dual-licensed**:

- **AGPL-3.0-or-later** (`LICENSE`) — free to use, modify, and distribute under
  the Affero GPL, including its network clause: running a modified version as a
  network service requires offering its source to that service's users.
- **Commercial license** (`COMMERCIAL.md`, complete terms v1.0) — for embedding
  Pro in proprietary products/services or offering it as a managed service
  without AGPL obligations. Document-volume tiers (Team/Business/Enterprise),
  annual subscription, support SLAs, perpetual fallback on non-renewal;
  executed via an Order Form. Contact: info@globalpredictive.com.

The core package (`docgraph-kg`) remains **Apache-2.0**. Versions of Pro released
before the license change remain available under Apache-2.0; the change applies
to releases from this commit forward.

AGPL-3.0-or-later OR commercial · https://docgraph.co.uk
