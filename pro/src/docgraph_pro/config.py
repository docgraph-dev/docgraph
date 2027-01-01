# SPDX-License-Identifier: AGPL-3.0-or-later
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
    uploads_dir: str = "uploads"
    storage: str = "paths"  # paths | cas (sha-prefix sharded content-addressed)
    tiered: bool = True
    tier_threshold: float = 0.7
    cascade: bool = True
    cascade_ml: bool = True
    cascade_threshold: float = 0.7
    gliner_model: str = "gliner-community/gliner_small-v2.5"
    big_model: str = ""  # empty = big-LLM tier disabled (enable on production compute)
    big_threshold: float = 0.7
    judge_sample: int = 6
    verify_on_ingest: bool = True
    verify_sample: int = 8
    verify_guard: float = 0.8
    verify_consensus: bool = True
    dashboard_password: str = ""  # empty = dashboard/API open (dev default)
    vocab_auto_additive: bool = True  # additive vocab versions activate automatically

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
            uploads_dir=os.getenv("DOCGRAPH_PRO_UPLOAD_DIR", "uploads"),
            storage=os.getenv("DOCGRAPH_PRO_STORAGE", "paths"),
            tiered=os.getenv("DOCGRAPH_PRO_TIERED", "1") not in ("0", "false", "no"),
            tier_threshold=float(os.getenv("DOCGRAPH_PRO_TIER_THRESHOLD", "0.7")),
            cascade=os.getenv("DOCGRAPH_PRO_CASCADE", "1") not in ("0", "false", "no"),
            cascade_ml=os.getenv("DOCGRAPH_PRO_CASCADE_ML", "1") not in ("0", "false", "no"),
            cascade_threshold=float(os.getenv("DOCGRAPH_PRO_CASCADE_THRESHOLD", "0.7")),
            gliner_model=os.getenv("DOCGRAPH_PRO_GLINER_MODEL", "gliner-community/gliner_small-v2.5"),
            big_model=os.getenv("DOCGRAPH_PRO_BIG_MODEL", ""),
            big_threshold=float(os.getenv("DOCGRAPH_PRO_BIG_THRESHOLD", "0.7")),
            judge_sample=int(os.getenv("DOCGRAPH_PRO_JUDGE_SAMPLE", "6")),
            verify_on_ingest=os.getenv("DOCGRAPH_PRO_VERIFY", "1") not in ("0", "false", "no"),
            verify_sample=int(os.getenv("DOCGRAPH_PRO_VERIFY_SAMPLE", "8")),
            verify_guard=float(os.getenv("DOCGRAPH_PRO_VERIFY_GUARD", "0.8")),
            verify_consensus=os.getenv("DOCGRAPH_PRO_VERIFY_CONSENSUS", "1") not in ("0", "false", "no"),
            dashboard_password=os.getenv("DOCGRAPH_PRO_DASHBOARD_PASSWORD", ""),
            vocab_auto_additive=os.getenv("DOCGRAPH_PRO_VOCAB_AUTO_ADDITIVE", "1")
            not in ("0", "false", "no"),
        )
