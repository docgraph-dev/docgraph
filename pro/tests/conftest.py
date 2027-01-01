# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import os
import socket
from urllib.parse import urlparse

import pytest

from docgraph_pro.config import Settings

TEST_DSN = os.getenv(
    "DOCGRAPH_PRO_TEST_DSN", "postgresql://docgraph:docgraph@localhost:55432/docgraph"
)
TEST_DIM = 8


def _reachable(dsn: str) -> bool:
    u = urlparse(dsn)
    try:
        with socket.create_connection((u.hostname or "localhost", u.port or 5432), timeout=1.5):
            return True
    except OSError:
        return False


PG_AVAILABLE = _reachable(TEST_DSN)
requires_pg = pytest.mark.skipif(not PG_AVAILABLE, reason="Postgres not reachable")


class FakeEmbedder:
    """Deterministic hash vectors; identical texts -> identical vectors."""

    model = "fake-test"

    def __init__(self, dim: int = TEST_DIM):
        self.dim = dim

    def embed(self, texts):
        out = []
        for t in texts:
            vals = []
            block = hashlib.sha256(t.encode()).digest()
            while len(vals) < self.dim:
                vals.extend(b / 255.0 for b in block)
                block = hashlib.sha256(block).digest()
            out.append(vals[: self.dim])
        return out


@pytest.fixture
def settings():
    # tiered=False/cascade=False keep the deterministic LLM path for pipeline
    # tests; production defaults to the cascade, covered by dedicated tests
    return Settings(dsn=TEST_DSN, embed_provider="local", concurrency=4,
                    tiered=False, cascade=False, verify_on_ingest=False)


@pytest.fixture
def conn(settings):
    from docgraph_pro import db

    with db.connection(settings) as c:
        db.migrate(c, TEST_DIM)
        db.truncate_all(c)
        db.migrate(c, TEST_DIM)
        yield c
    db.close_pools()


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def fake_llm(monkeypatch):
    """Deterministic stand-in for the extraction LLM (no network).

    Metadata is driven by the document text so tests control dates/supersession:
      Title: ... / Effective from: YYYY-MM-DD / Supersedes: ...
    """
    import re
    from datetime import date

    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

    def llm(text, schema, system):
        if schema is DocMeta:
            title = re.search(r"Title: (.+)", text)
            eff = re.search(r"Effective from: (\d{4}-\d{2}-\d{2})", text)
            sup = re.search(r"Supersedes: (.+)", text)
            return DocMeta(
                title=title.group(1).strip() if title else "Annual Leave Policy",
                doc_type="policy",
                reference="HR-POL-014",
                effective_from=date.fromisoformat(eff.group(1)) if eff else None,
                supersedes=[sup.group(1).strip()] if sup else [],
            )
        days = 27 if "27 days" in text else 25
        return ChunkExtraction(
            entities=[Entity(name="Staff", type="Concept")],
            relations=[Relation(
                subject="Staff",
                predicate="entitled_to",
                object=f"{days} days annual leave",
                evidence=f"All permanent staff are entitled to {days} days of annual leave per leave year.",
            )],
        )

    monkeypatch.setattr("docgraph.extract._llm", llm)
    monkeypatch.setattr("docgraph_pro.pipeline._make_llm", lambda settings, **kw: llm)
    return llm
