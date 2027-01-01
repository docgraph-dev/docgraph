# SPDX-License-Identifier: AGPL-3.0-or-later
"""Partition conversion, retention pruning, queue archival — exercised on
scratch tables so the shared test store's real tables stay plain."""

from docgraph_pro import lifecycle

from conftest import requires_pg

pytestmark = requires_pg


@requires_pg
def test_partition_convert_and_prune(conn):
    conn.execute("DROP TABLE IF EXISTS pro_scratch_ev CASCADE")
    conn.execute("DROP TABLE IF EXISTS pro_scratch_ev_old CASCADE")
    conn.execute("DROP TABLE IF EXISTS pro_scratch_ev_part CASCADE")
    conn.execute(
        "CREATE TABLE pro_scratch_ev (id BIGSERIAL PRIMARY KEY, "
        "at TIMESTAMPTZ NOT NULL DEFAULT now(), payload TEXT)"
    )
    conn.execute(
        "INSERT INTO pro_scratch_ev(at, payload) VALUES "
        "(now() - interval '150 days', 'old'), (now() - interval '20 days', 'mid'), "
        "(now(), 'new')"
    )
    conn.commit()
    res = lifecycle.partition_table(
        conn, "pro_scratch_ev",
        indexes=["CREATE INDEX IF NOT EXISTS idx_scratch_ev_at ON pro_scratch_ev (at)"],
    )
    assert res["status"] == "partitioned" and res["rows"] == 3
    assert lifecycle.is_partitioned(conn, "pro_scratch_ev")
    assert conn.execute("SELECT count(*) FROM pro_scratch_ev").fetchone()[0] == 3
    # idempotent
    assert lifecycle.partition_table(conn, "pro_scratch_ev")["status"] == "already partitioned"
    # new inserts route into partitions
    conn.execute("INSERT INTO pro_scratch_ev(payload) VALUES ('fresh')")
    conn.commit()
    assert conn.execute("SELECT count(*) FROM pro_scratch_ev").fetchone()[0] == 4
    # 60-day retention drops every partition whose month ended before the
    # cutoff (Aug/Sep/Oct — including the empty intermediate months); the
    # 150-day-old row goes with August, recent rows stay
    dropped = lifecycle.prune_partitions(conn, "pro_scratch_ev", days=60)
    assert len(dropped) == 3
    assert conn.execute("SELECT count(*) FROM pro_scratch_ev").fetchone()[0] == 3
    conn.execute("DROP TABLE pro_scratch_ev CASCADE")
    conn.commit()


@requires_pg
def test_archive_queue(conn):
    conn.execute(
        "INSERT INTO pro_queue(path, sha256, status, finished_at) VALUES "
        "('old', 'sha:arch-old', 'done', now() - interval '200 days'), "
        "('new', 'sha:arch-new', 'done', now())"
    )
    conn.commit()
    assert lifecycle.archive_queue(conn, days=180, dry_run=True) == 1
    assert conn.execute("SELECT count(*) FROM pro_queue").fetchone()[0] == 2
    assert lifecycle.archive_queue(conn, days=180) == 1
    assert conn.execute("SELECT count(*) FROM pro_queue").fetchone()[0] == 1
    assert conn.execute(
        "SELECT path FROM pro_queue_archive"
    ).fetchall() == [("old",)]
    conn.execute("DROP TABLE pro_queue_archive")
    conn.commit()
