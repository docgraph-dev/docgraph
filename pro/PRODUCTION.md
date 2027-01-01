# DocGraph Pro — Production Architecture for 18M Documents

Target profile (confirmed with the product owner): **18 million documents**,
mostly prose/PDF, different types and formats; **bulk backfill then continuous
ingestion**; **cloud VMs + managed Postgres**. This document sizes the fleet,
defines the topology, and gives the provisioning + backfill runbook. The dev
laptop fleet (2 workers, 20 W-capped GPU) is a development environment only.

Code-level scale fixes already shipped (see CHANGELOG): per-document scoped
contradiction/corroboration detection, bounded graph analytics with exact
indexed ego expansion, paginated `/documents` + `/entities`, bulk chunked
enqueue, an index-covered claim path, throttled + incremental daily rollups,
monthly partitioning + retention tooling, and content-addressed upload storage.

---

## 1. Capacity model

Assumptions (measure and refine with `pro evaluate --live` + the Reports page
on the first 50 K documents — all numbers below scale linearly):

| Quantity | Estimate | Basis |
|---|---|---|
| LLM-bound share | ~80 % prose/PDF, ~20 % cheap-tier (tables/office/structured) | cascade: regex + table tiers handle structured content nearly free |
| LLM calls / prose doc | ~3 extraction chunks (12 K chars) + ~0.3 metadata + ~1 judge | measured pipeline |
| Tokens / prose doc | ~13 K prompt + ~1.8 K completion | chunk ≈ 3 K tok + prompt overhead; relations JSON output |
| Corpus tokens | **~190 B prompt + ~26 B completion** (14.4 M LLM docs) | 18 M × 80 % × per-doc |
| Facts | ~1 B (30–100/prose doc; up to 2 000/table doc) | corpus audits |
| Raw document storage | ~3–4 TB (avg 200 KB, PDF-heavy) | CAS-sharded uploads / object storage |
| Postgres data | ~2–3 TB incl. indexes, vectors, events | facts ≈ 600 B/row + tsv + indexes |

Cost attribution is built in: `pro_doc_usage` records tokens per document per
step, the Reports page aggregates daily, and `pro usage` ranks documents.
**Budget the backfill from the first 50 K docs' measured tokens/doc, not from
these estimates.**

## 2. Topology

```
                        ┌────────────────────────┐
   users ── HTTPS ────► │ dashboard (1–2 VMs)    │  password gate, Reports, SSE
                        └───────────┬────────────┘
                                    │
                        ┌───────────▼────────────┐
                        │ managed Postgres 17    │  pgvector, PITR, read replica
                        │ (primary + replica)    │  partitioned operational tables
                        └───────────▲────────────┘
                                    │ SKIP LOCKED claims
              ┌─────────────────────┼─────────────────────┐
        ┌─────┴─────┐         ┌─────┴─────┐         ┌─────┴─────┐
        │ worker ×N │   ...   │ worker    │         │ worker    │  CPU VMs/containers
        └─────┬─────┘         └─────┬─────┘         └─────┬─────┘  parse, tiers, embed,
              └─────────────────────┼─────────────────────┘         resolve, write
                        ┌───────────▼────────────┐
                        │ GPU inference (vLLM)   │  7–14 B AWQ, continuous batching
                        │ 8–32 GPUs, autoscaled  │  OpenAI-compatible /v1
                        └────────────────────────┘
   uploads: CAS-sharded shared volume → object storage (S3/GCS) at scale
```

- **Managed Postgres** (RDS/Cloud SQL/Aurora with pgvector): primary + one read
  replica for dashboard/search reads. Start `db.r6g.4xlarge`-class (128 GB) or
  equivalent; scale RAM with the vector working set (§3).
- **GPU inference**: vLLM serving `Qwen2.5-7B-Instruct-AWQ` (or 14 B if the
  accuracy gate demands it — champion/challenger promotion is built in).
  Continuous batching, `--max-num-seqs 64`, 16 K context. The 3 B dev model's
  relaxed F1 ≈ 0.52 is below production bar; evaluate 7 B/14 B on the gold
  corpus before the backfill (`pro evaluate --live`).
- **Workers**: CPU containers, 4–8 vCPU / 16 GB each. They parse (docling),
  run cheap tiers, embed (fastembed, content-hash cached), resolve, and write.
  GPU-bound extraction means workers mostly orchestrate; scale with §4.
- **Embeddings**: local fastembed (CPU, cached) is fine to start — embeddings
  are one-time per unique fact text. Beyond ~100 M unique texts, move to a
  dedicated TEI GPU service and `DOCGRAPH_PRO_EMBED_PROVIDER=endpoint`.
- **Uploads**: `DOCGRAPH_PRO_STORAGE=cas` shards files by sha prefix
  (`ab/cd/<sha>.ext`) so directories stay small at 18 M files; mount object
  storage (S3/GCS via volume driver) or a large shared FS.

## 3. The fact-store wall (decision gate)

~1 B facts + 384-d vectors ≈ **1.7 TB of vectors + HNSW links** — beyond any
single node's RAM. pgvector HNSW queries degrade sharply once the index does
not fit memory. Plan:

- **Phase A (≤ ~200–300 M facts, first ~3–5 M docs):** single managed primary,
  RAM ≥ vector working set (256–512 GB class). Everything shipped works as-is.
- **Phase B (beyond):** pick one, decided on measured query load:
  1. **External vector engine** (Qdrant/Milvus cluster) for ANN; Postgres keeps
     facts, governance, tsvector text search. Hybrid RRF fuses across engines.
     Recommended when search QPS is high.
  2. **Hash-shard Postgres** by `doc_id` across K nodes: writes are already
     doc-scoped; search becomes scatter-gather (a fusion layer to build).
     Recommended when staying fully in the Postgres ecosystem.
  3. Managed hybrid search (OpenSearch) for both legs, Postgres for governance.

The code is shard-ready: all writes are doc-scoped, reads are indexed and
LIMIT-bounded, and whole-graph analytics are explicitly sampled. **Do not
start the 18 M backfill without choosing the Phase B path** — re-sharding
mid-backfill is far more expensive than provisioning for it.

## 4. Fleet sizing (worked example)

Per-GPU aggregate throughput, 7 B AWQ, vLLM continuous batching (measure on
your hardware; ±2× uncertainty):

| GPU | Prefill (tok/s) | Decode aggregate (tok/s) |
|---|---|---|
| L4 24 GB | ~3 000 | ~700 |
| A100 80 GB | ~8 000 | ~2 000 |
| H100 | ~16 000 | ~4 000 |

GPU-hours ≈ prompt_tokens/prefill + completion_tokens/decode (conservative sum):

- **L4:** 190 B/3 000 + 26 B/700 ≈ 17 300 + 10 300 ≈ **27 600 GPU-h**
  → 8×L4 ≈ 144 days · 16×L4 ≈ 72 days · 32×L4 ≈ 36 days
- **A100:** ≈ 6 500 + 3 600 ≈ **10 100 GPU-h**
  → 8×A100 ≈ 53 days · 16×A100 ≈ 26 days
- **H100:** ≈ **5 000 GPU-h** → 8×H100 ≈ 26 days

API alternative (mini-class pricing $0.15/M in, $0.60/M out): ≈ **$44 K** for
the corpus — comparable to renting 16×L4, but data leaves your boundary and
per-document cost attribution still applies via provider usage. Bigger models
multiply this. Self-hosting wins on privacy and on spot/preemptible pricing.

**Workers:** `workers ≈ target_docs_per_s × avg_doc_wall_s / concurrency`.
Example: 16×L4 backfill ≈ 2.3 docs/s aggregate, ~45 s wall/doc, concurrency 16
→ ≈ 7 → run **8 workers**. Continuous ingestion (e.g. 50 K docs/day ≈ 0.6
docs/s) needs ~2 GPUs + 2 workers steady-state; autoscale the GPU pool on queue
depth (`pro queue` / Reports).

**Connections:** replicas × `DOCGRAPH_PRO_POOL_MAX` ≤ DB `max_connections` −
reserve. Beyond ~8 workers put **PgBouncer** (transaction pooling) in front.

## 5. Provisioning runbook

1. Managed Postgres 17 + pgvector; private network, TLS, PITR backups, replica.
2. `pro/.env` from `.env.example` (DSN, strong dashboard password, fleet sizes).
3. `docgraph pro migrate` (schema + indexes). On a large existing store create
   new indexes `CONCURRENTLY` instead of the plain migrate path.
4. **Workers stopped:** `uv run python pro/scripts/partition_large_tables.py`
   (events/usage/stage-times/audit → monthly partitions; idempotent; keeps
   sequence ownership correct).
5. GPU node: `docker compose -f pro/docker-compose.prod.yml --env-file pro/.env up -d vllm`;
   warm up one JSON-schema request (first grammar compile is slow).
6. `... up -d dashboard worker` (scale with `--scale worker=N`).
7. Verify: login → Reports shows today's rollup; enqueue a 100-doc pilot;
   check `pro usage` tokens/doc and the gold-corpus F1 gate.
8. Schedule `docgraph pro prune` daily (retention: events 90 d, stage times
   30 d, audit 365 d, usage 730 d; archives done queue rows > 180 d; creates
   partitions ahead).

## 6. Backfill runbook

- Enqueue in batches of ~50 K files: `docgraph pro enqueue <dir> -r` (bulk
  chunked inserts; sha256 dedupe makes re-runs idempotent). Keep the source
  tree readable by workers via `DOCGRAPH_PRO_PATH_MAP`, or upload through CAS.
- Monitor: Reports (docs/day, tokens/day, tier mix, quality), `pro queue`,
  dead-letter panel. **Budget gate:** tokens/day from the daily rollup vs the
  §1 estimate × batch size; investigate drift before continuing.
- Failures: dead-letter retries are append-only; `force` re-enqueue revives
  done/dead rows (`pro enqueue --force`) — never delete facts.
- Recovery after any worker restart: requeue claimed rows **with attempts
  reset** (`UPDATE pro_queue SET status='queued', attempts=0, ... WHERE
  status='claimed'`); verify via events, not queue counts alone.
- Accuracy loop during backfill: weekly stratified `pro evaluate --live`,
  champion/challenger promotion (F1 + latency gate), drift alerts, impact-
  ranked human review queue. The judge's grounding guard + consensus protects
  against small-model false negatives.

## 7. Database tuning

- `shared_buffers` ≈ 25 % RAM, `effective_cache_size` ≈ 75 %,
  `maintenance_work_mem` 2 GB, `work_mem` 64–256 MB.
- Append-heavy tables (`pro_facts`, `pro_queue`, `pro_events`):
  `autovacuum_vacuum_scale_factor = 0.02`, `autovacuum_naptime = 10s`;
  facts are never UPDATEd — keep fillfactor 100.
- `idle_in_transaction_session_timeout = 60s` (pool-leak lesson: an orphaned
  idle transaction blocks TRUNCATE/migrate indefinitely),
  `statement_timeout = 60s` for the API role.
- Search legs are indexed + LIMIT-bounded (tsvector GIN, HNSW ANN, RRF fusion);
  keep `hnsw.ef_search` at the default unless recall testing says otherwise.

## 8. Known boundaries (deliberate, documented)

- Contradiction/corroboration detection is **doc-scoped with a 5 000-candidate
  cap** — approximate for ultra-common subjects; full-corpus mining remains
  available as an explicit maintenance call (`db.detect_*(conn)` unscoped).
- Whole-graph analytics (PageRank/communities/paths) run on a **bounded recent
  sample** (`MAX_GRAPH_FACTS = 200 K`); ego drill-down is exact and indexed.
  Full-graph exports beyond 500 K facts are a future sharded batch job.
- The **ML (GLiNER) tier is disabled** in production compose: CPU NER costs
  minutes per prose doc and the cheap-tier loop is serial per batch. Re-enable
  only with a GPU NER service, and parallelize the cheap-tier loop first.
- Supersession reference lookups use trigram GIN indexes (ILIKE stays
  index-assisted); if correction volume makes the recursive visibility CTE
  hot, materialize the supersession closure into a cache table refreshed on
  correction.

## 9. SharePoint near-real-time + versions

- Set `DOCGRAPH_SP_WEBHOOK_URL=https://<public-host>/sharepoint/notifications`
  (the dashboard must be publicly reachable over HTTPS — Graph validates the
  endpoint at subscription time). The watch service subscribes automatically
  and renews before the ~3-day Graph expiry; 60 s delta polling covers dropped
  notifications and On-Prem sources.
- Latency budget: change → webhook → delta sync → enqueue → worker claim (≤1 s)
  → extraction. Cheap-tier docs update in seconds; LLM prose in tens of seconds.
- Every synced file has a stable `source_uri`; an updated file ingests as a new
  **version** whose facts auto-supersede the prior version's matching facts.
  History stays queryable (`as_of`/`known_at`); inspect via `pro versions` or
  the drawer's Version history panel.

## 10. Security & DR

- RBAC: four roles (admin / ontologist / data_engineer / management), DB users
  with PBKDF2 password hashes, server-side revocable sessions (HttpOnly cookie,
  7 d). The env `DOCGRAPH_PRO_DASHBOARD_PASSWORD` bootstraps the first admin;
  manage accounts in the Users & Roles page or `pro user-*`. Writes are enforced
  server-side per role; all roles read. Rotate a password: `pro user-password`
  (revokes sessions immediately).
- DB on a private subnet with TLS; secrets only in env/`.env` (gitignored).
- PITR + replica promotion tested quarterly; CAS uploads versioned in object
  storage; the append-only fact/review/audit trail is the governance record.
