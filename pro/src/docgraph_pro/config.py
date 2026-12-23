"""Environment-driven settings. Every knob has a sane default; nothing is required."""

import os
from dataclasses import dataclass

DEFAULT_DSN = "postgresql://docgraph:docgraph@localhost:55432/docgraph"


@dataclass(frozen=True)
class Settings:
    dsn: str = DEFAULT_DSN
    embed_provider: str = "auto"  # auto | endpoint | local
    embed_model: str = "nomic-embed-text"
    local_model: str = "BAAI/bge-small-en-v1.5"
    concurrency: int = 8
    embed_batch: int = 64
    resolve_threshold: float = 0.85
    pool_max: int = 16
    rrf_k: int = 60
    llm_timeout: int = 240
    path_map: str = ""
    tiered: bool = True
    tier_threshold: float = 0.7

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            dsn=os.getenv("DOCGRAPH_PRO_DSN", DEFAULT_DSN),
            embed_provider=os.getenv("DOCGRAPH_PRO_EMBED_PROVIDER", "auto"),
            embed_model=os.getenv("DOCGRAPH_PRO_EMBED_MODEL", "nomic-embed-text"),
            local_model=os.getenv("DOCGRAPH_PRO_LOCAL_MODEL", "BAAI/bge-small-en-v1.5"),
            concurrency=int(os.getenv("DOCGRAPH_PRO_CONCURRENCY", "8")),
            embed_batch=int(os.getenv("DOCGRAPH_PRO_EMBED_BATCH", "64")),
            resolve_threshold=float(os.getenv("DOCGRAPH_PRO_RESOLVE_THRESHOLD", "0.85")),
            pool_max=int(os.getenv("DOCGRAPH_PRO_POOL_MAX", "16")),
            llm_timeout=int(os.getenv("DOCGRAPH_PRO_LLM_TIMEOUT", "240")),
            path_map=os.getenv("DOCGRAPH_PRO_PATH_MAP", ""),
            tiered=os.getenv("DOCGRAPH_PRO_TIERED", "1") not in ("0", "false", "no"),
            tier_threshold=float(os.getenv("DOCGRAPH_PRO_TIER_THRESHOLD", "0.7")),
        )
