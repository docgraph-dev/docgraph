# DocGraph

Any document in. Evidence-backed, version-aware knowledge graph out.

DocGraph turns documents (PDF, DOCX, HTML, email, scans) into a governed knowledge graph:
every fact carries verbatim evidence, every change carries history. Ask what a policy said
on any date — and what the system knew when.

## Install

    uv tool install docgraph-kg
    uv tool install "docgraph-kg[pdf]"      # PDF/Office/scans via Docling
    uv tool install "docgraph-kg[serve]"    # MCP server

## Quickstart

    docgraph init
    docgraph ingest examples/policies/annual-leave-2025.md
    docgraph ingest examples/policies/annual-leave-2026.md
    docgraph ask "annual leave" --as-of 2026-03-03   # 25 days, evidenced
    docgraph ask "annual leave" --as-of 2026-06-01   # 27 days, evidenced

Point DOCGRAPH_BASE_URL / DOCGRAPH_MODEL / DOCGRAPH_API_KEY at any OpenAI-compatible
endpoint (local Ollama/vLLM or Azure OpenAI). Documents never leave your machine.

## MCP

    docgraph serve --db .docgraph/graph.db

## DocGraph Pro — the production edition

[pro/](pro/README.md) is the governed, fast edition on **Postgres + pgvector**, mounted
onto the core CLI as `docgraph pro` (core is never modified). It adds:

- **Hybrid retrieval** (BM25 + pgvector ANN, RRF fusion), entity resolution, graph
  analytics (PageRank, communities, paths), and graph-aware search.
- **Append-only bitemporal governance**: fact chains, reviews, corrections, and
  `as_of`/`known_at` time travel — fact rows are never mutated or deleted.
- **Version lineage**: a content change at the same source ingests as a new version
  whose facts auto-supersede the old; every past state stays reconstructable.
- **Multi-format ingestion** (PDF/DOCX/PPTX/XLSX/HTML/email/scans via docling) with a
  cascading **regex → GLiNER → LLM → judge-gated big LLM** extractor.
- **Controlled vocabularies & reference graphs**: load CSV/XLSX/SKOS taxonomies
  (versioned, open/closed extraction binding) and import existing graphs (CSV/RDF/
  GraphML/JSON) into a separate reference layer.
- **Near-real-time SharePoint sync** (Graph webhooks + 60 s delta polling), Online and
  On-Prem.
- **Per-document token cost attribution** and daily **Reports** (charts, CSV/JSON export).
- **Self-correct → self-learn → self-improve loop**: entailment verification with
  grounding guard + consensus, learned aliases/few-shot/negatives, champion/challenger
  promotion, cost-aware routing, drift alerts, active-learning review queue.
- **Queue + worker fleet** for corpus-scale ingestion (SKIP LOCKED claiming, bulk
  enqueue, partitioning + retention tooling), a password-gated live team dashboard,
  REST API, and extended MCP tools.

Production sizing and runbooks for 18M+ documents: [pro/PRODUCTION.md](pro/PRODUCTION.md).

## Status

Core is early (v0.x): substring retrieval, heuristic supersession, mutating valid_to.
Pro is the production path — append-only governance, hybrid retrieval, and the full
feature set above.

## License

- **Core (`docgraph-kg`)**: Apache-2.0.
- **Pro (`docgraph-pro`)**: dual-licensed — **AGPL-3.0-or-later** for community
  use, or a **commercial license** for proprietary/managed-service embedding
  without AGPL obligations (see [pro/COMMERCIAL.md](pro/COMMERCIAL.md)).

Core: Apache-2.0 · Pro: AGPL-3.0-or-later OR commercial · https://docgraph.co.uk