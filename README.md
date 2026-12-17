# DocGraph

Any document in. Evidence-backed, version-aware knowledge graph out.

DocGraph turns documents (PDF, DOCX, HTML, email, scans) into a governed knowledge graph:
every fact carries verbatim evidence, every change carries history. Ask what a policy said
on any date â€” and what the system knew when.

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

## Status

Early (v0.x): substring retrieval, heuristic supersession, mutating valid_to.
Append-only history corrections and entity resolution are next.

Apache-2.0 Â· https://docgraph.co.uk