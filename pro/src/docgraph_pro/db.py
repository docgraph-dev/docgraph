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
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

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

CREATE TABLE IF NOT EXISTS pro_jobs (
    id TEXT PRIMARY KEY,
    label TEXT,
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

CREATE TABLE IF NOT EXISTS pro_workers (
    id TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_beat TIMESTAMPTZ NOT NULL DEFAULT now(),
    concurrency INT NOT NULL DEFAULT 8,
    model TEXT,
    processed INT NOT NULL DEFAULT 0,
    failed INT NOT NULL DEFAULT 0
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
        except Exception:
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
    conn.execute(
        "ALTER TABLE pro_reviews DROP CONSTRAINT IF EXISTS pro_reviews_action_check"
    )
    conn.execute(
        "ALTER TABLE pro_reviews ADD CONSTRAINT pro_reviews_action_check "
        "CHECK (action IN ('accepted', 'rejected'))"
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
        "pro_queue, pro_jobs, pro_workers RESTART IDENTITY CASCADE"
    )
    conn.commit()


def defaults(conn: Connection, as_of: str | None, known_at: str | None) -> dict:
    # known_at defaults to the DATABASE clock: recorded_at/reviewed_at are set by
    # now(), so mixing in the host clock would let skew hide just-committed rows.
    return {
        "as_of": date.fromisoformat(as_of) if as_of else date.today(),
        "known_at": (
            datetime.fromisoformat(known_at)
            if known_at
            else conn.execute("SELECT now()").fetchone()[0]
        ),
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
