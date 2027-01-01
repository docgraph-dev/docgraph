# SPDX-License-Identifier: AGPL-3.0-or-later
"""Postgres + pgvector store on pg8000 (pure Python — no native libpq required,
so it runs under strict Application Control policies and on any platform).

Design rules:
- pro_facts is append-only. Corrections and supersession insert new rows linked
  by `supersedes`; existing rows are never UPDATEd or DELETEd.
- Reviews are append-only too; effective status = latest review at known_at.
- One visibility predicate (VISIBILITY) answers "what was valid at as_of, as
  known at known_at" everywhere: search, history, analytics, API, MCP.
"""

import json
import queue
import re
import threading
from contextlib import contextmanager
from datetime import date, datetime
from urllib.parse import urlparse

import pg8000.dbapi

from .config import Settings

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS pro_documents (
    id TEXT PRIMARY KEY,
    sha256 TEXT UNIQUE NOT NULL,
    path TEXT, title TEXT, doc_type TEXT,
    meta JSONB NOT NULL DEFAULT '{}',
    source_uri TEXT,
    version INT NOT NULL DEFAULT 1,
    superseded_by TEXT,
    source_modified TIMESTAMPTZ,
    vocab_name TEXT,
    vocab_mode TEXT,
    vocab_version BIGINT,
    format TEXT,
    business_areas TEXT[],
    tags TEXT[],
    source_id BIGINT,
    sensitive BOOLEAN NOT NULL DEFAULT FALSE,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- idx_documents_source (source_uri, version DESC) is created in migrate()
-- AFTER the column ALTERs, so existing stores don't fail the SCHEMA batch
-- supersession reference lookups (ILIKE '%ref%') stay index-assisted at scale
CREATE INDEX IF NOT EXISTS idx_documents_title_trgm ON pro_documents USING gin (title gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_documents_meta_trgm ON pro_documents USING gin ((meta::text) gin_trgm_ops);

CREATE TABLE IF NOT EXISTS pro_entities (
    id BIGSERIAL PRIMARY KEY,
    canonical TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'Concept',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (canonical, type)
);

CREATE TABLE IF NOT EXISTS pro_aliases (
    alias TEXT NOT NULL,
    entity_id BIGINT NOT NULL REFERENCES pro_entities(id),
    source TEXT NOT NULL DEFAULT 'extracted',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (alias, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_aliases_trgm ON pro_aliases USING gin (alias gin_trgm_ops);

CREATE TABLE IF NOT EXISTS pro_facts (
    id BIGSERIAL PRIMARY KEY,
    doc_id TEXT REFERENCES pro_documents(id),
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    evidence TEXT NOT NULL,
    valid_from DATE,
    valid_to DATE,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status TEXT NOT NULL DEFAULT 'candidate',
    supersedes BIGINT REFERENCES pro_facts(id),
    confidence REAL NOT NULL DEFAULT 0.5,
    evidence_offset INT,
    section TEXT,
    tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('english',
            coalesce(subject, '') || ' ' || coalesce(predicate, '') || ' ' ||
            coalesce(object, '') || ' ' || coalesce(evidence, ''))
    ) STORED
);
CREATE INDEX IF NOT EXISTS idx_facts_tsv ON pro_facts USING gin (tsv);
CREATE INDEX IF NOT EXISTS idx_facts_sp ON pro_facts (subject, predicate);
CREATE INDEX IF NOT EXISTS idx_facts_recorded ON pro_facts (recorded_at);
CREATE INDEX IF NOT EXISTS idx_facts_doc ON pro_facts (doc_id);
CREATE INDEX IF NOT EXISTS idx_facts_supersedes ON pro_facts (supersedes);
CREATE INDEX IF NOT EXISTS idx_facts_object ON pro_facts (object);

CREATE TABLE IF NOT EXISTS pro_reviews (
    id BIGSERIAL PRIMARY KEY,
    fact_id BIGINT NOT NULL REFERENCES pro_facts(id),
    action TEXT NOT NULL CHECK (action IN ('accepted', 'rejected')),
    reason TEXT,
    reviewer TEXT NOT NULL DEFAULT 'cli',
    reviewed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_reviews_fact ON pro_reviews (fact_id, reviewed_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS pro_audit (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor TEXT NOT NULL DEFAULT 'cli',
    action TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS pro_embeddings (
    text_sha TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INT NOT NULL,
    vec vector NOT NULL,
    PRIMARY KEY (text_sha, model)
);

CREATE TABLE IF NOT EXISTS pro_fact_vectors (
    fact_id BIGINT PRIMARY KEY REFERENCES pro_facts(id),
    vec vector({dim}) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fact_vectors_hnsw
    ON pro_fact_vectors USING hnsw (vec vector_cosine_ops);

CREATE TABLE IF NOT EXISTS pro_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pro_events (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id TEXT NOT NULL,
    doc_id TEXT,
    path TEXT,
    stage TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_run ON pro_events (run_id, id);

CREATE TABLE IF NOT EXISTS pro_doc_metrics (
    id BIGSERIAL PRIMARY KEY,
    doc_id TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind TEXT NOT NULL DEFAULT 'ingest',
    proposed INT NOT NULL DEFAULT 0,
    kept INT NOT NULL DEFAULT 0,
    gate_rate REAL NOT NULL DEFAULT 0,
    mean_conf REAL NOT NULL DEFAULT 0,
    anchor_strength REAL NOT NULL DEFAULT 0,
    verified_rate REAL,
    facts_final INT NOT NULL DEFAULT 0,
    methods JSONB NOT NULL DEFAULT '[]',
    extraction_tier TEXT NOT NULL DEFAULT 'llm',
    tier1_score REAL,
    escalated BOOLEAN NOT NULL DEFAULT FALSE,
    reprocess_reason TEXT,
    vocab_id BIGINT,
    chunk_size INT,
    model TEXT
);
CREATE INDEX IF NOT EXISTS idx_doc_metrics ON pro_doc_metrics (doc_id, id DESC);

CREATE TABLE IF NOT EXISTS pro_jobs (
    id TEXT PRIMARY KEY,
    label TEXT,
    business_areas TEXT[],
    total INT NOT NULL DEFAULT 0,
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS pro_queue (
    id BIGSERIAL PRIMARY KEY,
    job_id TEXT REFERENCES pro_jobs(id),
    path TEXT NOT NULL,
    sha256 TEXT UNIQUE NOT NULL,
    doc_id TEXT,
    complexity TEXT NOT NULL DEFAULT 'standard',
    status TEXT NOT NULL DEFAULT 'queued',
    priority INT NOT NULL DEFAULT 0,
    force BOOLEAN NOT NULL DEFAULT FALSE,
    source_uri TEXT,
    source_modified TIMESTAMPTZ,
    vocab_name TEXT,
    vocab_mode TEXT,
    vocab_version BIGINT,
    model_override TEXT,
    business_areas TEXT[],
    over_budget_policy TEXT NOT NULL DEFAULT 'stop',
    tags TEXT[],
    source_id BIGINT,
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    retry_after TIMESTAMPTZ,
    claimed_by TEXT,
    claimed_at TIMESTAMPTZ,
    last_error TEXT,
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_queue_claim ON pro_queue (status, priority DESC, id);
CREATE INDEX IF NOT EXISTS idx_queue_job ON pro_queue (job_id, status);
-- matches claim_batch's ORDER BY exactly so claiming is an index walk, not a
-- sort over all queued rows (18M-row backfill)
CREATE INDEX IF NOT EXISTS idx_queue_claimable ON pro_queue
    (priority DESC, (CASE complexity WHEN 'simple' THEN 0 WHEN 'standard' THEN 1 ELSE 2 END), id)
    WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS pro_workers (
    id TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_beat TIMESTAMPTZ NOT NULL DEFAULT now(),
    concurrency INT NOT NULL DEFAULT 8,
    model TEXT,
    processed INT NOT NULL DEFAULT 0,
    failed INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pro_stage_times (
    id BIGSERIAL PRIMARY KEY,
    doc_id TEXT,
    run_id TEXT,
    stage TEXT NOT NULL,
    seconds REAL NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_stage_times ON pro_stage_times (stage, at DESC);

CREATE TABLE IF NOT EXISTS pro_doc_usage (
    id BIGSERIAL PRIMARY KEY,
    doc_id TEXT NOT NULL,
    run_id TEXT,
    step TEXT NOT NULL,
    model TEXT,
    prompt_tokens BIGINT NOT NULL DEFAULT 0,
    completion_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    calls INT NOT NULL DEFAULT 0,
    at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_doc_usage_doc ON pro_doc_usage (doc_id, id DESC);

CREATE TABLE IF NOT EXISTS pro_feedback (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    doc_id TEXT,
    fact_id BIGINT,
    source TEXT NOT NULL,
    subject TEXT, predicate TEXT, object TEXT, evidence TEXT,
    verdict TEXT NOT NULL,
    corrected_predicate TEXT,
    corrected_object TEXT,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_feedback_doc ON pro_feedback (doc_id, id DESC);

CREATE TABLE IF NOT EXISTS pro_contradictions (
    id BIGSERIAL PRIMARY KEY,
    detected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    fact_a BIGINT NOT NULL,
    fact_b BIGINT NOT NULL,
    subject TEXT, predicate TEXT,
    object_a TEXT, object_b TEXT,
    doc_id TEXT,
    resolved_at TIMESTAMPTZ,
    resolution TEXT,
    UNIQUE (fact_a, fact_b)
);
CREATE INDEX IF NOT EXISTS idx_contradictions_open ON pro_contradictions (resolved_at, detected_at DESC);

CREATE TABLE IF NOT EXISTS pro_learned_aliases (
    raw TEXT PRIMARY KEY,
    canonical TEXT NOT NULL,
    count INT NOT NULL DEFAULT 1,
    promoted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_examples (
    id BIGSERIAL PRIMARY KEY,
    doc_type TEXT,
    subject TEXT, predicate TEXT, object TEXT, evidence TEXT,
    confidence REAL NOT NULL DEFAULT 0.9,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (subject, predicate, object, evidence)
);
CREATE INDEX IF NOT EXISTS idx_examples_type ON pro_examples (doc_type, confidence DESC);

CREATE TABLE IF NOT EXISTS pro_evaluations (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    model TEXT,
    prompt_version TEXT,
    config JSONB NOT NULL DEFAULT '{}',
    strict_f1 REAL, relaxed_f1 REAL,
    strict_p REAL, strict_r REAL, relaxed_p REAL, relaxed_r REAL,
    latency_s REAL, n_docs INT
);

CREATE TABLE IF NOT EXISTS pro_champions (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    eval_id BIGINT REFERENCES pro_evaluations(id),
    model TEXT,
    config JSONB NOT NULL DEFAULT '{}',
    relaxed_f1 REAL,
    latency_s REAL,
    active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS pro_routing (
    doc_type TEXT NOT NULL,
    tier TEXT NOT NULL,
    accuracy REAL,
    cost_s REAL,
    n INT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (doc_type, tier)
);

CREATE TABLE IF NOT EXISTS pro_ml_routing (
    doc_type TEXT PRIMARY KEY,
    win_rate REAL,
    win_rate_adj REAL,
    upper_bound REAL,
    tried INT NOT NULL DEFAULT 0,
    won INT NOT NULL DEFAULT 0,
    skip BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_conf_calibration (
    bin INT PRIMARY KEY,
    lo REAL NOT NULL,
    hi REAL NOT NULL,
    n INT NOT NULL DEFAULT 0,
    accept_rate REAL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_corroboration (
    id BIGSERIAL PRIMARY KEY,
    fact_id BIGINT NOT NULL REFERENCES pro_facts(id),
    doc_id TEXT NOT NULL,
    evidence TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (fact_id, doc_id, evidence)
);
CREATE INDEX IF NOT EXISTS idx_corroboration_fact ON pro_corroboration (fact_id);

CREATE TABLE IF NOT EXISTS pro_inferred (
    id BIGSERIAL PRIMARY KEY,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    rule TEXT NOT NULL,
    support_facts JSONB NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL DEFAULT 0.5,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (subject, predicate, object)
);

CREATE TABLE IF NOT EXISTS pro_negative_examples (
    id BIGSERIAL PRIMARY KEY,
    doc_type TEXT,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    evidence TEXT NOT NULL,
    reason TEXT,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (subject, predicate, object, evidence)
);

CREATE TABLE IF NOT EXISTS pro_calibration_model (
    id BIGSERIAL PRIMARY KEY,
    weights JSONB NOT NULL,
    bias REAL NOT NULL DEFAULT 0,
    feature_names JSONB NOT NULL,
    n INT NOT NULL DEFAULT 0,
    accuracy REAL,
    trained_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_run_profiles (
    id BIGSERIAL PRIMARY KEY,
    doc_type TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT '*',
    settings JSONB NOT NULL DEFAULT '{}',
    metrics JSONB NOT NULL DEFAULT '{}',
    score REAL,
    status TEXT NOT NULL DEFAULT 'active',
    pinned BOOLEAN NOT NULL DEFAULT FALSE,
    superseded_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_profiles_active
    ON pro_run_profiles (doc_type, format) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS pro_profile_trials (
    id BIGSERIAL PRIMARY KEY,
    doc_type TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT '*',
    challenger JSONB NOT NULL DEFAULT '{}',
    incumbent JSONB NOT NULL DEFAULT '{}',
    sample_docs INT NOT NULL DEFAULT 0,
    tokens_spent BIGINT NOT NULL DEFAULT 0,
    challenger_acc REAL,
    incumbent_acc REAL,
    verdict TEXT NOT NULL DEFAULT 'inconclusive',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_models (
    id BIGSERIAL PRIMARY KEY,
    label TEXT NOT NULL,
    base_url TEXT NOT NULL,
    api_key TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL,
    discovered BOOLEAN NOT NULL DEFAULT FALSE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_users (
    id BIGSERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    disabled BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS pro_sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL REFERENCES pro_users(username),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON pro_sessions (username);

CREATE TABLE IF NOT EXISTS pro_vocabularies (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    version INT NOT NULL DEFAULT 1,
    format TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'open',
    status TEXT NOT NULL DEFAULT 'active',
    change_class TEXT NOT NULL DEFAULT 'initial',
    term_count INT NOT NULL DEFAULT 0,
    predicate_count INT NOT NULL DEFAULT 0,
    superseded_by BIGINT,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (name, version)
);
CREATE TABLE IF NOT EXISTS pro_vocab_validations (
    id BIGSERIAL PRIMARY KEY,
    vocab_id BIGINT NOT NULL REFERENCES pro_vocabularies(id),
    passed BOOLEAN NOT NULL,
    change_class TEXT NOT NULL DEFAULT 'initial',
    errors JSONB NOT NULL DEFAULT '[]',
    warnings JSONB NOT NULL DEFAULT '[]',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS pro_vocab_oov (
    id BIGSERIAL PRIMARY KEY,
    vocab_name TEXT NOT NULL,
    surface TEXT NOT NULL,
    norm_surface TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'subject',
    doc_type TEXT,
    hits INT NOT NULL DEFAULT 1,
    sample_evidence TEXT,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (vocab_name, norm_surface, role)
);
CREATE INDEX IF NOT EXISTS idx_vocab_oov_hits ON pro_vocab_oov (vocab_name, hits DESC);
CREATE TABLE IF NOT EXISTS pro_vocab_proposals (
    id BIGSERIAL PRIMARY KEY,
    vocab_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    surface TEXT NOT NULL,
    target_term TEXT,
    proposed_type TEXT,
    reason TEXT,
    evidence JSONB NOT NULL DEFAULT '{}',
    hits INT NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at TIMESTAMPTZ,
    actor TEXT,
    UNIQUE (vocab_name, kind, surface, target_term)
);
CREATE INDEX IF NOT EXISTS idx_vocab_proposals_pending ON pro_vocab_proposals (vocab_name, status);
CREATE TABLE IF NOT EXISTS pro_vocab_links (
    id BIGSERIAL PRIMARY KEY,
    fact_id BIGINT NOT NULL,
    vocab_id BIGINT NOT NULL,
    term TEXT NOT NULL,
    via TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_vocab_links_term ON pro_vocab_links (vocab_id, term);
CREATE TABLE IF NOT EXISTS pro_vocab_terms (
    id BIGSERIAL PRIMARY KEY,
    vocab_id BIGINT NOT NULL REFERENCES pro_vocabularies(id),
    term TEXT NOT NULL,
    norm_term TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    type TEXT NOT NULL DEFAULT 'Concept',
    broader TEXT,
    definition TEXT,
    source_uri TEXT
);
CREATE INDEX IF NOT EXISTS idx_vocab_terms_lookup ON pro_vocab_terms (vocab_id, norm_term);
CREATE INDEX IF NOT EXISTS idx_vocab_terms_trgm ON pro_vocab_terms USING gin (term gin_trgm_ops);
CREATE TABLE IF NOT EXISTS pro_vocab_predicates (
    id BIGSERIAL PRIMARY KEY,
    vocab_id BIGINT NOT NULL REFERENCES pro_vocabularies(id),
    name TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    subject_type TEXT NOT NULL DEFAULT 'Concept',
    object_type TEXT NOT NULL DEFAULT 'Concept',
    is_transitive BOOLEAN NOT NULL DEFAULT FALSE,
    is_symmetric BOOLEAN NOT NULL DEFAULT FALSE,
    inverse TEXT
);
CREATE INDEX IF NOT EXISTS idx_vocab_preds ON pro_vocab_predicates (vocab_id, name);

CREATE TABLE IF NOT EXISTS pro_reference_graphs (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    version INT NOT NULL DEFAULT 1,
    format TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    triple_count INT NOT NULL DEFAULT 0,
    superseded_by BIGINT,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (name, version)
);
CREATE TABLE IF NOT EXISTS pro_reference_triples (
    id BIGSERIAL PRIMARY KEY,
    graph_id BIGINT NOT NULL REFERENCES pro_reference_graphs(id),
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    subject_type TEXT,
    object_type TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    valid_from DATE,
    valid_to DATE,
    source_uri TEXT,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ref_triples_subj ON pro_reference_triples (graph_id, subject);
CREATE INDEX IF NOT EXISTS idx_ref_triples_obj ON pro_reference_triples (graph_id, object);

CREATE TABLE IF NOT EXISTS pro_daily_metrics (
    day DATE PRIMARY KEY,
    docs_done INT NOT NULL DEFAULT 0,
    docs_failed INT NOT NULL DEFAULT 0,
    docs_skipped INT NOT NULL DEFAULT 0,
    facts INT NOT NULL DEFAULT 0,
    runs INT NOT NULL DEFAULT 0,
    avg_run_seconds REAL,
    tokens_prompt BIGINT NOT NULL DEFAULT 0,
    tokens_completion BIGINT NOT NULL DEFAULT 0,
    tokens_total BIGINT NOT NULL DEFAULT 0,
    llm_calls INT NOT NULL DEFAULT 0,
    tokens_by_step JSONB NOT NULL DEFAULT '{}',
    tier_mix JSONB NOT NULL DEFAULT '{}',
    escalated INT NOT NULL DEFAULT 0,
    gate_rate REAL,
    mean_conf REAL,
    verified_rate REAL,
    stage_p50 JSONB NOT NULL DEFAULT '{}',
    stage_p95 JSONB NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_queue_finished ON pro_queue (finished_at);
CREATE INDEX IF NOT EXISTS idx_doc_usage_at ON pro_doc_usage (at);
CREATE INDEX IF NOT EXISTS idx_doc_metrics_at ON pro_doc_metrics (at);
CREATE INDEX IF NOT EXISTS idx_events_at ON pro_events (at);
CREATE INDEX IF NOT EXISTS idx_stage_times_at ON pro_stage_times (at);

CREATE TABLE IF NOT EXISTS pro_sharepoint_sources (
    id BIGSERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    backend TEXT NOT NULL DEFAULT 'online',
    site_url TEXT NOT NULL,
    drive_id TEXT NOT NULL DEFAULT '',
    library TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    delta_token TEXT,
    subscription_id TEXT,
    subscription_expires TIMESTAMPTZ,
    client_state TEXT,
    vocab_name TEXT,
    vocab_mode TEXT,
    vocab_version BIGINT,
    business_areas TEXT[],
    over_budget_policy TEXT NOT NULL DEFAULT 'stop',
    last_sync TIMESTAMPTZ,
    last_status TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pro_business_areas (
    id BIGSERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    budget_tokens BIGINT,
    budget_period TEXT NOT NULL DEFAULT 'monthly',
    warn_pct INT NOT NULL DEFAULT 80,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS pro_area_spend (
    area_id BIGINT NOT NULL,
    period_start DATE NOT NULL,
    tokens BIGINT NOT NULL DEFAULT 0,
    docs BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (area_id, period_start)
);
CREATE TABLE IF NOT EXISTS pro_area_alerts (
    area_id BIGINT NOT NULL,
    period_start DATE NOT NULL,
    kind TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (area_id, period_start, kind)
);

CREATE TABLE IF NOT EXISTS pro_data_sources (
    id BIGSERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'folder',
    path TEXT NOT NULL DEFAULT '',
    sharepoint_source_id BIGINT,
    tags TEXT[] NOT NULL DEFAULT '{}',
    business_areas TEXT[],
    budget_tokens BIGINT,
    budget_period TEXT NOT NULL DEFAULT 'monthly',
    warn_pct INT NOT NULL DEFAULT 80,
    over_budget_policy TEXT NOT NULL DEFAULT 'stop',
    vocab_name TEXT,
    vocab_mode TEXT,
    vocab_version BIGINT,
    model_override TEXT,
    mode TEXT NOT NULL DEFAULT 'batch',
    sensitive BOOLEAN NOT NULL DEFAULT FALSE,
    schedule_freq TEXT NOT NULL DEFAULT 'manual',
    schedule_minutes INT,
    schedule_time TEXT,
    schedule_weekday INT,
    next_run TIMESTAMPTZ,
    retention_days INT,
    owner TEXT NOT NULL DEFAULT '',
    allowed_formats TEXT[],
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    last_run TIMESTAMPTZ,
    last_status TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS pro_source_spend (
    source_id BIGINT NOT NULL,
    period_start DATE NOT NULL,
    tokens BIGINT NOT NULL DEFAULT 0,
    docs BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (source_id, period_start)
);
CREATE TABLE IF NOT EXISTS pro_source_alerts (
    source_id BIGINT NOT NULL,
    period_start DATE NOT NULL,
    kind TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, period_start, kind)
);
"""

# Effective status at known_at: latest review wins, else the fact's own status.
STATUS_LATERAL = """
LEFT JOIN LATERAL (
    SELECT r.action FROM pro_reviews r
    WHERE r.fact_id = {alias}.id AND r.reviewed_at <= %(known_at)s
    ORDER BY r.reviewed_at DESC, r.id DESC LIMIT 1
) {rev} ON true
"""

FACT_STATUS = "COALESCE(rev.action, f.status)"

# Transitive supersession closure: (ancestor, descendant) pairs. UNION dedups
# and terminates even if links ever form a cycle. Prefix every VISIBILITY query.
CHAIN_CTE = """
WITH RECURSIVE pro_chain AS (
    SELECT supersedes AS ancestor, id AS descendant
    FROM pro_facts WHERE supersedes IS NOT NULL
    UNION
    SELECT c.ancestor, f.id
    FROM pro_facts f JOIN pro_chain c ON f.supersedes = c.descendant
)
"""

# Append-only bitemporal visibility. A fact is visible when it is not rejected,
# its valid-time interval covers as_of, it was recorded by known_at, and no
# non-rejected DESCENDANT recorded by known_at has taken effect by as_of.
# Rejecting a successor revives its predecessor; correcting a rejected fact
# hides the revived predecessor again (transitivity).
VISIBILITY = (
    STATUS_LATERAL.format(alias="f", rev="rev")
    + """
WHERE COALESCE(rev.action, f.status) <> 'rejected'
  AND (f.valid_from IS NULL OR f.valid_from <= %(as_of)s::date)
  AND (f.valid_to IS NULL OR f.valid_to > %(as_of)s::date)
  AND f.recorded_at <= %(known_at)s
  AND NOT EXISTS (
      SELECT 1 FROM pro_chain c
      JOIN pro_facts s ON s.id = c.descendant
"""
    + STATUS_LATERAL.format(alias="s", rev="srev")
    + """
      WHERE c.ancestor = f.id
        AND s.recorded_at <= %(known_at)s
        AND COALESCE(srev.action, s.status) <> 'rejected'
        AND (s.valid_from IS NULL OR s.valid_from <= %(as_of)s::date)
  )
  AND (%(show_sensitive)s OR NOT EXISTS (
      SELECT 1 FROM pro_documents sd WHERE sd.id = f.doc_id AND sd.sensitive))
"""
)

FACT_COLUMNS = """
    f.id, f.doc_id, f.subject, f.predicate, f.object, f.evidence,
    f.valid_from, f.valid_to, f.recorded_at, f.confidence, f.supersedes,
    COALESCE(rev.action, f.status) AS status
"""

_NAMED = re.compile(r"%\((\w+)\)s")


def _convert(sql: str, params):
    """psycopg-style named params -> pg8000 positional %s."""
    if params is None:
        return sql, ()
    if isinstance(params, (tuple, list)):
        return sql, tuple(params)
    order: list[str] = []
    converted = _NAMED.sub(lambda m: (order.append(m.group(1)), "%s")[1], sql)
    return converted, tuple(params[k] for k in order)


class Cursor:
    """psycopg-like row semantics: fetchone/fetchall return tuples."""

    def __init__(self, cur):
        self._cur = cur

    def fetchone(self):
        row = self._cur.fetchone()
        return tuple(row) if row is not None else None

    def fetchall(self):
        return [tuple(r) for r in self._cur.fetchall()]

    def __iter__(self):
        return (tuple(r) for r in self._cur)


class Connection:
    """Thin psycopg-like facade over a pg8000 DB-API connection."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql: str, params=None):
        cur = self._raw.cursor()
        s, p = _convert(sql, params)
        if p:
            cur.execute(s, p)
        else:
            cur.execute(s)
        return Cursor(cur)

    def executemany(self, sql: str, seq):
        cur = self._raw.cursor()
        cur.executemany(sql, [tuple(x) for x in seq])
        return Cursor(cur)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()


class Pool:
    """Small thread-safe LIFO pool; connections are rolled back on return."""

    def __init__(self, dsn: str, max_size: int):
        u = urlparse(dsn)
        self._kwargs = {
            "user": u.username or "postgres",
            "password": u.password or "",
            "host": u.hostname or "localhost",
            "port": u.port or 5432,
            "database": u.path.lstrip("/") or "postgres",
        }
        self._idle: queue.LifoQueue = queue.LifoQueue()
        self._lock = threading.Lock()
        self._size = 0
        self._max = max_size

    def _new(self) -> Connection:
        return Connection(pg8000.dbapi.connect(**self._kwargs))

    @contextmanager
    def connection(self):
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = None
            with self._lock:
                if self._size < self._max:
                    self._size += 1
                    conn = self._new()
            if conn is None:
                conn = self._idle.get()
        try:
            yield conn
            conn.rollback()
        except BaseException:
            # SystemExit/GeneratorExit included: a connection must never go back
            # to the pool with an open transaction — its locks would block
            # TRUNCATE/migrate indefinitely (no deadlock detection: holder idle).
            conn.rollback()
            raise
        finally:
            self._idle.put(conn)

    def close(self):
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                break


_pools: dict[str, Pool] = {}
_pools_lock = threading.Lock()


def get_pool(settings: Settings) -> Pool:
    with _pools_lock:
        pool = _pools.get(settings.dsn)
        if pool is None:
            pool = Pool(settings.dsn, settings.pool_max)
            _pools[settings.dsn] = pool
        return pool


@contextmanager
def connection(settings: Settings):
    with get_pool(settings).connection() as conn:
        yield conn


def close_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


def _actual_dim(conn: Connection) -> int | None:
    if not _table_exists(conn, "pro_fact_vectors"):
        return None
    row = conn.execute(
        "SELECT atttypmod FROM pg_attribute "
        "WHERE attrelid = 'pro_fact_vectors'::regclass AND attname = 'vec'"
    ).fetchone()
    return row[0] if row and row[0] > 0 else None


def migrate(conn: Connection, dim: int) -> None:
    stored = (
        conn.execute("SELECT value FROM pro_settings WHERE key = 'vector_dim'").fetchone()
        if _table_exists(conn, "pro_settings")
        else None
    )
    actual = _actual_dim(conn)
    for existing in {int(stored[0]) if stored else None, actual} - {None}:
        if existing != dim:
            raise SystemExit(
                f"Store already uses vector dim {existing}; requested {dim}. "
                "Run 'docgraph pro reindex --dim N' to rebuild the vector index."
            )
    conn.execute(SCHEMA.replace("{dim}", str(dim)))
    # only rewrite the constraint when it differs — an unconditional ALTER takes
    # an exclusive lock that blocks behind continuous review writes
    cdef = conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'pro_reviews_action_check'"
    ).fetchone()
    if not (cdef and "accepted" in cdef[0] and "rejected" in cdef[0]):
        conn.execute(
            "ALTER TABLE pro_reviews DROP CONSTRAINT IF EXISTS pro_reviews_action_check"
        )
        conn.execute(
            "ALTER TABLE pro_reviews ADD CONSTRAINT pro_reviews_action_check "
            "CHECK (action IN ('accepted', 'rejected'))"
        )
    for col, ddl in (
        ("extraction_tier", "TEXT NOT NULL DEFAULT 'llm'"),
        ("tier1_score", "REAL"),
        ("escalated", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("reprocess_reason", "TEXT"),
    ):
        conn.execute(
            f"ALTER TABLE pro_doc_metrics ADD COLUMN IF NOT EXISTS {col} {ddl}"
        )
    for col, ddl in (("win_rate_adj", "REAL"), ("upper_bound", "REAL")):
        conn.execute(
            f"ALTER TABLE pro_ml_routing ADD COLUMN IF NOT EXISTS {col} {ddl}"
        )
    for col, ddl in (("evidence_offset", "INT"), ("section", "TEXT")):
        conn.execute(
            f"ALTER TABLE pro_facts ADD COLUMN IF NOT EXISTS {col} {ddl}"
        )
    conn.execute(
        "ALTER TABLE pro_queue ADD COLUMN IF NOT EXISTS force BOOLEAN NOT NULL DEFAULT FALSE"
    )
    for col, ddl in (("source_uri", "TEXT"), ("version", "INT NOT NULL DEFAULT 1"),
                     ("superseded_by", "TEXT"), ("source_modified", "TIMESTAMPTZ")):
        conn.execute(f"ALTER TABLE pro_documents ADD COLUMN IF NOT EXISTS {col} {ddl}")
    for col, ddl in (("source_uri", "TEXT"), ("source_modified", "TIMESTAMPTZ")):
        conn.execute(f"ALTER TABLE pro_queue ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_source "
        "ON pro_documents (source_uri, version DESC)"
    )
    for col, ddl in (("subscription_id", "TEXT"), ("subscription_expires", "TIMESTAMPTZ"),
                     ("client_state", "TEXT"), ("vocab_name", "TEXT"), ("vocab_mode", "TEXT")):
        conn.execute(
            f"ALTER TABLE pro_sharepoint_sources ADD COLUMN IF NOT EXISTS {col} {ddl}"
        )
    for col, ddl in (("vocab_name", "TEXT"), ("vocab_mode", "TEXT"),
                     ("vocab_version", "BIGINT"), ("model_override", "TEXT")):
        conn.execute(f"ALTER TABLE pro_queue ADD COLUMN IF NOT EXISTS {col} {ddl}")
    for col, ddl in (("vocab_name", "TEXT"), ("vocab_mode", "TEXT"),
                     ("vocab_version", "BIGINT")):
        conn.execute(f"ALTER TABLE pro_documents ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.execute(
        "ALTER TABLE pro_sharepoint_sources ADD COLUMN IF NOT EXISTS vocab_version BIGINT"
    )
    conn.execute(
        "ALTER TABLE pro_vocabularies ADD COLUMN IF NOT EXISTS change_class TEXT NOT NULL DEFAULT 'initial'"
    )
    conn.execute("ALTER TABLE pro_documents ADD COLUMN IF NOT EXISTS format TEXT")
    for col, ddl in (("chunk_size", "INT"), ("model", "TEXT")):
        conn.execute(f"ALTER TABLE pro_doc_metrics ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.execute("ALTER TABLE pro_doc_metrics ADD COLUMN IF NOT EXISTS vocab_id BIGINT")
    for table in ("pro_documents", "pro_jobs", "pro_queue", "pro_sharepoint_sources"):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS business_areas TEXT[]")
    for table in ("pro_queue", "pro_sharepoint_sources"):
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS over_budget_policy "
            "TEXT NOT NULL DEFAULT 'stop'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_queue_areas ON pro_queue USING gin (business_areas) "
        "WHERE status = 'queued'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_areas "
        "ON pro_documents USING gin (business_areas)"
    )
    for table in ("pro_queue", "pro_documents"):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tags TEXT[]")
        conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS source_id BIGINT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_queue_source ON pro_queue (source_id) "
        "WHERE status = 'queued'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_source_id ON pro_documents (source_id)"
    )
    # register existing SharePoint connections in the unified data-source registry
    conn.execute(
        "INSERT INTO pro_data_sources(name, kind, sharepoint_source_id, business_areas, "
        "over_budget_policy) "
        "SELECT name, 'sharepoint', id, business_areas, over_budget_policy "
        "FROM pro_sharepoint_sources ON CONFLICT (name) DO NOTHING"
    )
    for col, ddl in (
        ("mode", "TEXT NOT NULL DEFAULT 'batch'"),
        ("sensitive", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("schedule_freq", "TEXT NOT NULL DEFAULT 'manual'"),
        ("schedule_minutes", "INT"),
        ("schedule_time", "TEXT"),
        ("schedule_weekday", "INT"),
        ("next_run", "TIMESTAMPTZ"),
        ("retention_days", "INT"),
        ("owner", "TEXT NOT NULL DEFAULT ''"),
        ("allowed_formats", "TEXT[]"),
    ):
        conn.execute(f"ALTER TABLE pro_data_sources ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.execute(
        "ALTER TABLE pro_documents ADD COLUMN IF NOT EXISTS sensitive "
        "BOOLEAN NOT NULL DEFAULT FALSE"
    )
    conn.execute(
        "UPDATE pro_documents d SET sensitive = s.sensitive "
        "FROM pro_data_sources s WHERE d.source_id = s.id AND s.sensitive"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sources_next_run ON pro_data_sources (next_run) "
        "WHERE enabled AND next_run IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_retention "
        "ON pro_documents (source_id, ingested_at) WHERE source_id IS NOT NULL"
    )
    conn.execute(
        "INSERT INTO pro_settings(key, value) VALUES ('vector_dim', %s) "
        "ON CONFLICT (key) DO NOTHING",
        (str(dim),),
    )
    conn.commit()


def stored_dim(conn: Connection) -> int | None:
    actual = _actual_dim(conn)
    if actual is not None:
        return actual
    if not _table_exists(conn, "pro_settings"):
        return None
    row = conn.execute(
        "SELECT value FROM pro_settings WHERE key = 'vector_dim'"
    ).fetchone()
    return int(row[0]) if row else None


def _table_exists(conn: Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = %s", (name,)
    ).fetchone() is not None


def reindex(conn: Connection, dim: int) -> None:
    conn.execute("DROP TABLE IF EXISTS pro_fact_vectors")
    conn.execute(
        f"CREATE TABLE pro_fact_vectors ("
        f"fact_id BIGINT PRIMARY KEY REFERENCES pro_facts(id), vec vector({dim}) NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX idx_fact_vectors_hnsw ON pro_fact_vectors "
        "USING hnsw (vec vector_cosine_ops)"
    )
    conn.execute(
        "INSERT INTO pro_settings(key, value) VALUES ('vector_dim', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (str(dim),),
    )
    conn.commit()


def truncate_all(conn: Connection) -> None:
    """Test/dev helper: empty every pro table (facts stay append-only in production)."""
    conn.execute(
        "TRUNCATE pro_fact_vectors, pro_reviews, pro_audit, pro_embeddings, "
        "pro_aliases, pro_facts, pro_entities, pro_documents, pro_settings, pro_events, "
        "pro_queue, pro_jobs, pro_workers, pro_doc_metrics, pro_stage_times, pro_doc_usage, "
        "pro_feedback, pro_contradictions, pro_learned_aliases, pro_examples, "
        "pro_evaluations, pro_champions, pro_routing, pro_ml_routing, "
        "pro_conf_calibration, pro_corroboration, pro_inferred, "
        "pro_negative_examples, pro_calibration_model, "
        "pro_sharepoint_sources, pro_daily_metrics, pro_vocab_terms, pro_vocab_predicates, "
        "pro_vocabularies, pro_vocab_validations, pro_vocab_oov, pro_vocab_proposals, "
        "pro_vocab_links, pro_reference_triples, pro_reference_graphs, "
        "pro_sessions, pro_users, pro_models, pro_profile_trials, pro_run_profiles, "
        "pro_area_alerts, pro_area_spend, pro_business_areas, "
        "pro_source_alerts, pro_source_spend, pro_data_sources "
        "RESTART IDENTITY CASCADE"
    )
    conn.commit()
    from . import analytics, embeddings, runtime_config, vocab  # lazy: they import db

    analytics.clear_graph_cache()
    vocab._CACHE.clear()  # identities restart; cached versions would be stale
    embeddings._EMB_CACHE.clear()
    runtime_config.invalidate()


def record_doc_metrics(conn, doc_id: str, kind: str, proposed: int, kept: int,
                       confs: list[float], anchors: list[bool], facts_final: int,
                       methods: list[str], verified_rate: float | None = None,
                       extraction_tier: str = "llm", tier1_score: float | None = None,
                       escalated: bool = False, reprocess_reason: str | None = None,
                       vocab_id: int | None = None, chunk_size: int | None = None,
                       model: str | None = None) -> dict:
    gate_rate = kept / proposed if proposed else 0.0
    mean_conf = sum(confs) / len(confs) if confs else 0.0
    anchor = sum(anchors) / len(anchors) if anchors else 0.0
    row = conn.execute(
        "INSERT INTO pro_doc_metrics "
        "(doc_id, kind, proposed, kept, gate_rate, mean_conf, anchor_strength, "
        " verified_rate, facts_final, methods, extraction_tier, tier1_score, "
        " escalated, reprocess_reason, vocab_id, chunk_size, model) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s) RETURNING id, at",
        (doc_id, kind, proposed, kept, gate_rate, mean_conf, anchor,
         verified_rate, facts_final, json.dumps(methods), extraction_tier,
         tier1_score, escalated, reprocess_reason, vocab_id, chunk_size, model),
    ).fetchone()
    return {
        "doc_id": doc_id, "kind": kind, "proposed": proposed, "kept": kept,
        "gate_rate": round(gate_rate, 4), "mean_conf": round(mean_conf, 4),
        "anchor_strength": round(anchor, 4),
        "verified_rate": round(verified_rate, 4) if verified_rate is not None else None,
        "facts_final": facts_final, "methods": methods,
        "extraction_tier": extraction_tier, "tier1_score": tier1_score,
        "escalated": escalated, "reprocess_reason": reprocess_reason,
        "metrics_id": row[0], "at": row[1].isoformat(),
    }


def doc_metrics(conn, doc_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, kind, proposed, kept, gate_rate, mean_conf, anchor_strength, "
        "verified_rate, facts_final, methods, extraction_tier, tier1_score, "
        "escalated, reprocess_reason FROM pro_doc_metrics "
        "WHERE doc_id = %s ORDER BY id DESC LIMIT 20",
        (doc_id,),
    ).fetchall()
    return [
        {"metrics_id": i, "at": at.isoformat(), "kind": k, "proposed": p, "kept": kp,
         "gate_rate": round(g, 4), "mean_conf": round(mc, 4),
         "anchor_strength": round(a, 4),
         "verified_rate": round(v, 4) if v is not None else None,
         "facts_final": ff, "methods": m, "extraction_tier": t,
         "tier1_score": ts, "escalated": esc, "reprocess_reason": rr}
        for i, at, k, p, kp, g, mc, a, v, ff, m, t, ts, esc, rr in rows
    ]


def reprocessed_docs(conn, limit: int = 100) -> list[dict]:
    """Documents re-processed for accuracy: tier-1 escalations and refinements,
    with before/after metrics."""
    rows = conn.execute(
        """
        SELECT d.id, d.title, d.path, m.kind, m.at, m.extraction_tier, m.tier1_score,
               m.escalated, m.reprocess_reason, m.gate_rate, m.mean_conf,
               m.verified_rate, m.facts_final
        FROM pro_doc_metrics m JOIN pro_documents d ON d.id = m.doc_id
        WHERE m.escalated OR m.kind = 'refine'
        ORDER BY m.id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    out = []
    for doc_id, title, path, kind, at, tier, ts, esc, rr, g, mc, v, ff in rows:
        before = conn.execute(
            "SELECT gate_rate, mean_conf, verified_rate, facts_final, extraction_tier "
            "FROM pro_doc_metrics WHERE doc_id = %s AND kind = 'ingest' "
            "ORDER BY id ASC LIMIT 1",
            (doc_id,),
        ).fetchone()
        out.append({
            "doc_id": doc_id, "title": title, "path": path, "kind": kind,
            "at": at.isoformat(), "extraction_tier": tier, "tier1_score": ts,
            "escalated": esc, "reason": rr,
            "after": {"gate_rate": round(g, 4), "mean_conf": round(mc, 4),
                      "verified_rate": round(v, 4) if v is not None else None,
                      "facts_final": ff},
            "before": ({"gate_rate": round(before[0], 4), "mean_conf": round(before[1], 4),
                        "verified_rate": round(before[2], 4) if before[2] is not None else None,
                        "facts_final": before[3], "extraction_tier": before[4]}
                       if before else None),
        })
    return out


def defaults(conn: Connection, as_of: str | None, known_at: str | None,
             show_sensitive: bool = True) -> dict:
    # known_at defaults to the DATABASE clock: recorded_at/reviewed_at are set by
    # now(), so mixing in the host clock would let skew hide just-committed rows.
    return {
        "as_of": date.fromisoformat(as_of) if as_of else date.today(),
        "known_at": (
            datetime.fromisoformat(known_at)
            if known_at
            else conn.execute("SELECT now()").fetchone()[0]
        ),
        # sensitive-source content is privileged (admin/ontologist); CLI and
        # internal loops keep full access, API read paths pass the role decision
        "show_sensitive": bool(show_sensitive),
    }


def audit(conn: Connection, action: str, detail: dict, actor: str = "cli") -> None:
    conn.execute(
        "INSERT INTO pro_audit(actor, action, detail) VALUES (%s, %s, %s::jsonb)",
        (actor, action, json.dumps(detail)),
    )


def vec_literal(vec: list[float]) -> str:
    """pgvector text literal; pg8000 sends it as unknown, Postgres coerces to vector."""
    return json.dumps(vec)


def parse_vec(value) -> list[float]:
    return json.loads(value) if isinstance(value, str) else list(value)


def record_stage_time(conn, doc_id: str, run_id: str, stage: str, seconds: float) -> None:
    conn.execute(
        "INSERT INTO pro_stage_times(doc_id, run_id, stage, seconds) VALUES (%s,%s,%s,%s)",
        (doc_id, run_id, stage, round(seconds, 3)),
    )


def stage_percentiles(conn, minutes: int = 60) -> list[dict]:
    rows = conn.execute(
        """
        SELECT stage, count(*),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds)
        FROM pro_stage_times
        WHERE at > now() - (%s || ' minutes')::interval
        GROUP BY stage ORDER BY stage
        """,
        (minutes,),
    ).fetchall()
    return [
        {"stage": s, "count": n, "p50": round(p50, 3), "p95": round(p95, 3)}
        for s, n, p50, p95 in rows
    ]


def throughput_series(conn, minutes: int = 60) -> list[dict]:
    rows = conn.execute(
        """
        SELECT date_trunc('minute', finished_at) AS m, count(*)
        FROM pro_queue
        WHERE status = 'done' AND finished_at > now() - (%s || ' minutes')::interval
        GROUP BY m ORDER BY m
        """,
        (minutes,),
    ).fetchall()
    return [{"t": m.isoformat(), "done": n} for m, n in rows]


def dead_items(conn, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT id, job_id, path, doc_id, attempts, last_error, finished_at "
        "FROM pro_queue WHERE status = 'dead' ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {"id": i, "job_id": j, "path": p, "doc_id": d, "attempts": a,
         "error": e, "finished_at": f.isoformat() if f else None}
        for i, j, p, d, a, e, f in rows
    ]


def retry_item(conn, queue_id: int) -> bool:
    row = conn.execute(
        "UPDATE pro_queue SET status='queued', attempts=0, claimed_by=NULL, "
        "claimed_at=NULL, retry_after=NULL, last_error=NULL, finished_at=NULL "
        "WHERE id = %s AND status = 'dead' RETURNING id",
        (queue_id,),
    ).fetchone()
    return row is not None


def record_feedback(conn, doc_id, fact_id, source: str, subject: str, predicate: str,
                    object_: str, evidence: str, verdict: str,
                    corrected_predicate=None, corrected_object=None, reason="") -> None:
    conn.execute(
        "INSERT INTO pro_feedback(doc_id, fact_id, source, subject, predicate, object, "
        "evidence, verdict, corrected_predicate, corrected_object, reason) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (doc_id, fact_id, source, subject, predicate, object_, evidence, verdict,
         corrected_predicate, corrected_object, reason),
    )


def feedback_list(conn, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, doc_id, fact_id, source, subject, predicate, object, verdict, "
        "corrected_predicate, corrected_object, reason FROM pro_feedback "
        "ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "doc_id": d, "fact_id": f, "source": s,
         "subject": su, "predicate": p, "object": o, "verdict": v,
         "corrected_predicate": cp, "corrected_object": co, "reason": r}
        for i, at, d, f, s, su, p, o, v, cp, co, r in rows
    ]


def detect_contradictions(conn, doc_id: str | None = None,
                          max_candidates: int = 5000) -> list[dict]:
    """Visible facts sharing (subject, predicate) but differing in object are
    contradictions. Returns newly recorded pairs (deduplicated).

    With doc_id, only facts sharing the document's own (subject, predicate)
    keys are scanned via idx_facts_sp — never the whole graph (O(doc) instead
    of O(corpus)). max_candidates bounds pathological fan-out; the unscoped
    form remains available as an explicit maintenance operation."""
    p = defaults(conn, None, None)
    if doc_id:
        keys = conn.execute(
            f"{CHAIN_CTE} SELECT DISTINCT f.subject, f.predicate "
            f"FROM pro_facts f {VISIBILITY} AND f.doc_id = %(doc_id)s",
            {**p, "doc_id": doc_id},
        ).fetchall()
        if not keys:
            return []
        rows = conn.execute(
            f"""
            {CHAIN_CTE}
            SELECT {FACT_COLUMNS}
            FROM pro_facts f
            JOIN unnest(%(subjects)s::text[], %(predicates)s::text[]) AS k(s, p)
              ON f.subject = k.s AND f.predicate = k.p
            {VISIBILITY}
            LIMIT %(max_candidates)s
            """,
            {**p, "subjects": [k[0] for k in keys], "predicates": [k[1] for k in keys],
             "max_candidates": max_candidates},
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            {CHAIN_CTE}
            SELECT {FACT_COLUMNS}
            FROM pro_facts f {VISIBILITY}
            """,
            p,
        ).fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        fid, _doc, subj, pred, obj = r[0], r[1], r[2], r[3], r[4]
        groups.setdefault((subj.strip().lower(), pred), []).append((fid, obj, _doc))
    new = []
    for (subj, pred), members in groups.items():
        objs = {o for _, o, _ in members}
        if len(objs) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, oa, da = members[i]
                b, ob, _ = members[j]
                if oa == ob:
                    continue
                lo, hi = min(a, b), max(a, b)
                ins = conn.execute(
                    "INSERT INTO pro_contradictions(fact_a, fact_b, subject, predicate, "
                    "object_a, object_b, doc_id) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (fact_a, fact_b) DO NOTHING RETURNING id",
                    (lo, hi, subj, pred, oa if a == lo else ob, ob if a == lo else oa, da),
                ).fetchone()
                if ins:
                    new.append({"id": ins[0], "fact_a": lo, "fact_b": hi,
                                "subject": subj, "predicate": pred})
    return new


def contradictions_list(conn, open_only: bool = True, limit: int = 100) -> list[dict]:
    where = "WHERE resolved_at IS NULL" if open_only else ""
    rows = conn.execute(
        f"SELECT id, detected_at, fact_a, fact_b, subject, predicate, object_a, object_b, "
        f"doc_id, resolved_at, resolution FROM pro_contradictions {where} "
        f"ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {"id": i, "detected_at": at.isoformat(), "fact_a": fa, "fact_b": fb,
         "subject": s, "predicate": p, "object_a": oa, "object_b": ob, "doc_id": d,
         "resolved_at": r.isoformat() if r else None, "resolution": res}
        for i, at, fa, fb, s, p, oa, ob, d, r, res in rows
    ]


def detect_corroboration(conn, doc_id: str | None = None,
                         max_candidates: int = 5000) -> list[dict]:
    """Link agreeing facts (same normalized subject/predicate/object) across
    documents. The earliest fact is canonical; other sources' evidence is recorded
    as corroboration of it. Fact rows are never mutated or removed (append-only);
    the support count boosts effective confidence downstream.

    With doc_id, candidates are fetched by the document's subjects (expanded
    with known aliases) and predicates (plus underscore variants) via indexed
    joins — never a full-corpus scan. max_candidates bounds pathological
    fan-out (approximate for ultra-common subjects); the unscoped form remains
    available as an explicit maintenance/mining operation."""
    import re as _re

    from .metrics import triple_key
    from .ontology import Ontology

    ont = Ontology.load()
    p = defaults(conn, None, None)
    if doc_id:
        doc_rows = conn.execute(
            f"{CHAIN_CTE} SELECT {FACT_COLUMNS} FROM pro_facts f {VISIBILITY} "
            "AND f.doc_id = %(doc_id)s", {**p, "doc_id": doc_id},
        ).fetchall()
        if not doc_rows:
            return []
        subjects = {r[2] for r in doc_rows}
        alias_rows = conn.execute(
            "SELECT a.alias FROM pro_aliases a JOIN pro_entities e ON e.id = a.entity_id "
            "WHERE e.canonical = ANY(%s) AND a.source <> 'review'",
            (sorted(subjects),),
        ).fetchall()
        subjects |= {r[0] for r in alias_rows}
        preds = set()
        for r in doc_rows:
            preds.add(r[3])
            preds.add(_re.sub(r"\s+", "_", r[3].strip().lower()))
        cand = conn.execute(
            f"""
            {CHAIN_CTE}
            SELECT {FACT_COLUMNS}
            FROM pro_facts f
            JOIN unnest(%(subjects)s::text[], %(predicates)s::text[]) AS k(s, p)
              ON f.subject = k.s AND f.predicate = k.p
            {VISIBILITY} AND f.doc_id <> %(doc_id)s
            LIMIT %(max_candidates)s
            """,
            {**p, "subjects": sorted(subjects), "predicates": sorted(preds),
             "doc_id": doc_id, "max_candidates": max_candidates},
        ).fetchall()
        rows = doc_rows + cand
    else:
        rows = conn.execute(
            f"{CHAIN_CTE} SELECT {FACT_COLUMNS} FROM pro_facts f {VISIBILITY}", p
        ).fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        fid, did, subj, pred, obj, ev = r[0], r[1], r[2], r[3], r[4], r[5]
        groups.setdefault(triple_key(subj, pred, obj, ont), []).append((fid, did, ev))
    new = []
    for members in groups.values():
        docs = {did for _, did, _ in members}
        if len(docs) < 2 or (doc_id and doc_id not in docs):
            continue
        canonical = min(members, key=lambda m: m[0])
        cfid = canonical[0]
        for fid, did, ev in members:
            if fid == cfid:
                continue
            ins = conn.execute(
                "INSERT INTO pro_corroboration(fact_id, doc_id, evidence) VALUES (%s,%s,%s) "
                "ON CONFLICT (fact_id, doc_id, evidence) DO NOTHING RETURNING id",
                (cfid, did, ev),
            ).fetchone()
            if ins:
                new.append({"fact_id": cfid, "doc_id": did, "supporting_fact": fid})
    if new:
        audit(conn, "corroboration", {"new_links": len(new)}, "graph")
    return new


def corroboration_counts(conn) -> dict[int, int]:
    rows = conn.execute(
        "SELECT fact_id, count(*) FROM pro_corroboration GROUP BY fact_id"
    ).fetchall()
    return {fid: n for fid, n in rows}


def corroboration_list(conn, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT c.fact_id, f.subject, f.predicate, f.object, count(*) AS sources "
        "FROM pro_corroboration c JOIN pro_facts f ON f.id = c.fact_id "
        "GROUP BY c.fact_id, f.subject, f.predicate, f.object "
        "ORDER BY sources DESC, c.fact_id LIMIT %s",
        (limit,),
    ).fetchall()
    return [{"fact_id": fid, "subject": s, "predicate": p, "object": o, "sources": n}
            for fid, s, p, o, n in rows]


def add_sharepoint_source(conn, name, backend, site_url, drive_id="", library="",
                          folder="", vocab_name="", vocab_mode="", vocab_version=None,
                          areas=None, over_budget_policy="stop") -> int:
    from . import areas as areas_mod

    tags = areas_mod.validate_tags(conn, areas)
    if over_budget_policy not in areas_mod.POLICIES:
        raise SystemExit(f"over_budget_policy must be one of {areas_mod.POLICIES}")
    row = conn.execute(
        "INSERT INTO pro_sharepoint_sources(name, backend, site_url, drive_id, library, "
        "folder, vocab_name, vocab_mode, vocab_version, business_areas, over_budget_policy) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (name) DO UPDATE SET "
        "backend=EXCLUDED.backend, site_url=EXCLUDED.site_url, drive_id=EXCLUDED.drive_id, "
        "library=EXCLUDED.library, folder=EXCLUDED.folder, "
        "vocab_name=EXCLUDED.vocab_name, vocab_mode=EXCLUDED.vocab_mode, "
        "vocab_version=EXCLUDED.vocab_version, "
        "business_areas=EXCLUDED.business_areas, "
        "over_budget_policy=EXCLUDED.over_budget_policy RETURNING id",
        (name, backend, site_url, drive_id, library, folder, vocab_name, vocab_mode,
         vocab_version, tags or None, over_budget_policy),
    ).fetchone()
    conn.commit()
    from . import sources

    existing = sources.get_source(conn, name=name)
    if existing:
        # re-registering a connection must not wipe registry tags/budget
        conn.execute(
            "UPDATE pro_data_sources SET sharepoint_source_id=%s, business_areas=%s, "
            "over_budget_policy=%s WHERE id=%s",
            (row[0], tags or None, over_budget_policy, existing["id"]),
        )
        conn.commit()
    else:
        sources.register(conn, name, kind="sharepoint", area_tags=tags,
                         policy=over_budget_policy, vocab_name=vocab_name or None,
                         vocab_mode=vocab_mode or None, vocab_version=vocab_version,
                         sharepoint_source_id=row[0], actor="cli")
    return row[0]


def sharepoint_sources(conn) -> list[dict]:
    # client_state is a webhook secret — never exposed via the API/CLI listing
    rows = conn.execute(
        "SELECT id, name, backend, site_url, drive_id, library, folder, enabled, "
        "last_sync, last_status, subscription_id, subscription_expires, "
        "vocab_name, vocab_mode, vocab_version, business_areas, over_budget_policy "
        "FROM pro_sharepoint_sources ORDER BY name"
    ).fetchall()
    return [{"id": i, "name": n, "backend": b, "site_url": u, "drive_id": d,
             "library": lib, "folder": f, "enabled": en,
             "last_sync": ls.isoformat() if ls else None, "last_status": st,
             "subscription_id": sub,
             "subscription_expires": se.isoformat() if se else None,
             "vocab_name": vn, "vocab_mode": vm, "vocab_version": vv,
             "business_areas": ba or [], "over_budget_policy": obp}
            for i, n, b, u, d, lib, f, en, ls, st, sub, se, vn, vm, vv, ba, obp in rows]
