# SPDX-License-Identifier: AGPL-3.0-or-later
"""Table lifecycle for corpus-scale operation.

The append-only operational tables (events, token usage, stage times, audit)
grow without bound at 18M documents. Monthly range partitioning keeps scans
and vacuum bounded and makes retention a cheap DROP of whole partitions.
Conversion is an offline/provisioning operation (workers stopped); pruning
and queue archival are safe online.
"""

import re
from datetime import date, timedelta

# table -> (timestamp column, indexes to recreate on the partitioned parent)
PARTITIONED = {
    "pro_events": ("at", ["CREATE INDEX IF NOT EXISTS idx_events_run ON pro_events (run_id, id)"]),
    "pro_doc_usage": ("at", ["CREATE INDEX IF NOT EXISTS idx_doc_usage_doc ON pro_doc_usage (doc_id, id DESC)"]),
    "pro_stage_times": ("at", ["CREATE INDEX IF NOT EXISTS idx_stage_times ON pro_stage_times (stage, at DESC)"]),
    "pro_audit": ("at", []),
}
RETENTION_DAYS = {
    "pro_events": 90,
    "pro_stage_times": 30,
    "pro_audit": 365,
    "pro_doc_usage": 730,  # cost history kept longer for reporting
}
_PART_NAME = re.compile(r"_p(\d{4})_(\d{2})$")


def is_partitioned(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT relkind FROM pg_class WHERE relname = %s", (table,)
    ).fetchone()
    return bool(row) and row[0] == "p"


def _months(start: date, end: date):
    cur = start.replace(day=1)
    while cur <= end:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        yield cur, nxt
        cur = nxt


def ensure_partitions(conn, table: str, months_ahead: int = 3) -> int:
    """Create monthly partitions up to months_ahead beyond the latest data."""
    ts = PARTITIONED.get(table, ("at", []))[0]
    row = conn.execute(f"SELECT max({ts})::date FROM {table}").fetchone()
    latest = row[0] or date.today()
    end = latest + timedelta(days=31 * months_ahead)
    created = 0
    for start, nxt in _months(date.today().replace(day=1), end):
        name = f"{table}_p{start.year}_{start.month:02d}"
        exists = conn.execute(
            "SELECT 1 FROM pg_class WHERE relname = %s", (name,)
        ).fetchone()
        if not exists:
            conn.execute(
                f"CREATE TABLE {name} PARTITION OF {table} "
                f"FOR VALUES FROM ('{start.isoformat()}') TO ('{nxt.isoformat()}')"
            )
            created += 1
    conn.commit()
    return created


def partition_table(conn, table: str, indexes=(), keep_backup: bool = False) -> dict:
    """Convert a plain table to monthly range partitions (offline operation).

    Creates a partitioned copy, moves data month by month, verifies counts,
    swaps names, recreates indexes. The original is dropped unless keep_backup.
    """
    if is_partitioned(conn, table):
        return {"table": table, "status": "already partitioned"}
    ts = PARTITIONED.get(table, ("at", []))[0]
    part = f"{table}_part"
    conn.execute(f"DROP TABLE IF EXISTS {part} CASCADE")
    conn.execute(
        f"CREATE TABLE {part} (LIKE {table} INCLUDING DEFAULTS) PARTITION BY RANGE ({ts})"
    )
    conn.execute(f"ALTER TABLE {part} ADD PRIMARY KEY (id, {ts})")
    row = conn.execute(
        f"SELECT min({ts})::date, max({ts})::date, count(*) FROM {table}"
    ).fetchone()
    lo, hi, total = row
    if lo:
        for start, nxt in _months(lo, hi):
            # final names up front: after the parent rename, ensure_partitions
            # must find these children instead of creating overlapping ones
            name = f"{table}_p{start.year}_{start.month:02d}"
            conn.execute(
                f"CREATE TABLE {name} PARTITION OF {part} "
                f"FOR VALUES FROM ('{start.isoformat()}') TO ('{nxt.isoformat()}')"
            )
    conn.execute(f"CREATE TABLE {part}_default PARTITION OF {part} DEFAULT")
    conn.commit()
    if lo:
        for start, nxt in _months(lo, hi):
            conn.execute(
                f"INSERT INTO {part} SELECT * FROM {table} "
                f"WHERE {ts} >= '{start.isoformat()}' AND {ts} < '{nxt.isoformat()}'"
            )
            conn.commit()
    moved = conn.execute(f"SELECT count(*) FROM {part}").fetchone()[0]
    if moved != total:
        conn.execute(f"DROP TABLE {part} CASCADE")
        conn.commit()
        raise RuntimeError(f"{table}: copy count {moved} != source {total}; aborted")
    conn.execute(f"DROP TABLE IF EXISTS {table}_old CASCADE")
    conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
    conn.execute(f"ALTER TABLE {part} RENAME TO {table}")
    conn.commit()
    for sql in indexes:
        conn.execute(sql)
    conn.commit()
    # the original table owns its BIGSERIAL sequence; the new table's defaults
    # depend on it — move ownership before dropping the original (CASCADE would
    # take the sequence with it and break the new table)
    seqs = conn.execute(
        "SELECT s.relname FROM pg_class s "
        "JOIN pg_depend d ON d.objid = s.oid "
        "JOIN pg_class t ON t.oid = d.refobjid "
        "WHERE s.relkind = 'S' AND d.deptype = 'a' AND t.relname = %s",
        (f"{table}_old",),
    ).fetchall()
    for (seq,) in seqs:
        conn.execute(f"ALTER SEQUENCE {seq} OWNED BY {table}.id")
    conn.commit()
    ensure_partitions(conn, table)
    if not keep_backup:
        conn.execute(f"DROP TABLE {table}_old")
        conn.commit()
    return {"table": table, "status": "partitioned", "rows": moved}


def prune_partitions(conn, table: str, days: int, dry_run: bool = False) -> list[str]:
    """Drop whole monthly partitions older than the retention window."""
    cutoff = date.today() - timedelta(days=days)
    children = conn.execute(
        "SELECT c.relname FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhrelid "
        "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = %s",
        (table,),
    ).fetchall()
    dropped = []
    for (name,) in children:
        m = _PART_NAME.search(name)
        if not m:
            continue  # default partition stays
        year, month = int(m.group(1)), int(m.group(2))
        end = date(year + (month == 12), month % 12 + 1, 1)
        if end <= cutoff:
            if not dry_run:
                conn.execute(f"DROP TABLE {name}")
            dropped.append(name)
    conn.commit()
    return dropped


def archive_queue(conn, days: int = 180, dry_run: bool = False,
                  batch: int = 5000) -> int:
    """Move finished queue rows older than `days` to pro_queue_archive so the
    hot claim path never walks millions of historical rows."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pro_queue_archive (LIKE pro_queue INCLUDING ALL)"
    )
    conn.commit()
    moved = 0
    while True:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM pro_queue WHERE status = 'done' "
            "AND finished_at < now() - (%s || ' days')::interval LIMIT %s",
            (days, batch),
        ).fetchall()]
        if not ids:
            break
        if not dry_run:
            conn.execute(
                "INSERT INTO pro_queue_archive SELECT * FROM pro_queue WHERE id = ANY(%s)",
                (ids,),
            )
            conn.execute("DELETE FROM pro_queue WHERE id = ANY(%s)", (ids,))
            conn.commit()
        moved += len(ids)
        if dry_run:
            break
    return moved
