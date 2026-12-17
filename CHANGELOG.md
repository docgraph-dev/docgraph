# Changelog

## 0.1.0
- Ingest: any document -> markdown (md/txt native; PDF/Office via [pdf] extra)
- Metadata + evidenced fact extraction (evidence gate)
- SQLite bitemporal store: valid_from/valid_to, recorded_at, supersession
- CLI: init / ingest / ask (--as-of, --known-at) / export / serve (MCP)
- Plugin entry points for DocGraph Pro