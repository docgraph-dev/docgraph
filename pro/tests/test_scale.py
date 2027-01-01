# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scale-safety: scoped detection, bounded analytics, pagination, bulk enqueue,
indexed claiming, throttled/incremental rollups.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

from docgraph_pro import analytics, daily, db, queue

from conftest import requires_pg

pytestmark = requires_pg


def _doc(conn, doc_id):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type) "
        "VALUES (%s,%s,'x','t','article')", (doc_id, f"sha:{doc_id}")
    )


def _fact(conn, doc_id, s, p, o):
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status) "
        "VALUES (%s,%s,%s,%s,'ev','candidate')", (doc_id, s, p, o)
    )


def test_scoped_contradictions(conn):
    _doc(conn, "doc:a")
    _doc(conn, "doc:b")
    _doc(conn, "doc:c")
    _fact(conn, "doc:a", "France", "capital", "Paris")
    _fact(conn, "doc:b", "France", "capital", "Lyon")
    _fact(conn, "doc:c", "Germany", "capital", "Berlin")
    conn.commit()
    new = db.detect_contradictions(conn, "doc:a")
    assert len(new) == 1
    # grouping key is the lowercased subject (long-standing behavior)
    assert new[0]["subject"] == "france" and new[0]["predicate"] == "capital"
    # unrelated doc's keys are never scanned: no contradiction for Germany
    assert db.detect_contradictions(conn, "doc:c") == []
    # deduped on second call
    assert db.detect_contradictions(conn, "doc:a") == []


def test_scoped_corroboration(conn):
    _doc(conn, "doc:a")
    _doc(conn, "doc:b")
    _fact(conn, "doc:a", "France", "year", "2020")
    _fact(conn, "doc:b", "France", "year", "2020")
    conn.commit()
    new = db.detect_corroboration(conn, "doc:b")
    assert len(new) == 1
    rows = conn.execute(
        "SELECT fact_id, doc_id FROM pro_corroboration"
    ).fetchall()
    assert len(rows) == 1
    # canonical = earliest fact (doc:a); support recorded from doc:b
    fid_a = conn.execute(
        "SELECT id FROM pro_facts WHERE doc_id = 'doc:a'"
    ).fetchone()[0]
    assert rows[0] == (fid_a, "doc:b")


def test_documents_and_entities_pagination(conn, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api
    from conftest import FakeEmbedder

    for i in range(5):
        _doc(conn, f"doc:p{i}")
    for i in range(5):
        conn.execute(
            "INSERT INTO pro_entities(canonical, type) VALUES (%s,'Concept')", (f"ent{i}",)
        )
    conn.commit()
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    with TestClient(api.create_app(settings)) as client:
        assert len(client.get("/documents?limit=2").json()) == 2
        assert len(client.get("/documents?limit=2&offset=4").json()) == 1
        assert len(client.get("/documents?limit=99999").json()) == 5  # capped at 1000
        ents = client.get("/entities?limit=2").json()
        assert len(ents) == 2 and "aliases" in ents[0]


def test_claim_uses_partial_index(conn):
    _doc(conn, "doc:q")
    for i in range(3):
        conn.execute(
            "INSERT INTO pro_queue(job_id, path, sha256, doc_id, complexity) "
            "VALUES (NULL,%s,%s,'doc:q','standard')", (f"p{i}", f"sha:q{i}")
        )
    conn.commit()
    conn.execute("SET enable_seqscan = off")
    plan = conn.execute(
        "EXPLAIN SELECT id FROM pro_queue "
        "WHERE attempts < max_attempts AND status = 'queued' "
        "AND (retry_after IS NULL OR retry_after <= now()) "
        "ORDER BY priority DESC, CASE complexity WHEN 'simple' THEN 0 "
        "WHEN 'standard' THEN 1 ELSE 2 END, id LIMIT 12"
    ).fetchall()
    conn.execute("SET enable_seqscan = on")
    assert any("idx_queue_claimable" in str(r) for r in plan)


def test_bulk_enqueue_and_force(conn, settings, tmp_path):
    files = []
    for i in range(3):
        p = tmp_path / f"d{i}.md"
        p.write_text(f"Title: Doc {i}\nEffective from: 2025-01-01\nBody {i}.\n",
                     encoding="utf-8")
        files.append(str(p))
    dup = tmp_path / "dup.md"
    dup.write_text("Title: Doc 0\nEffective from: 2025-01-01\nBody 0.\n", encoding="utf-8")
    r = queue.enqueue(files + [str(dup)], settings)
    assert r["enqueued"] == 3 and r["duplicates"] == 1  # same content deduped
    r2 = queue.enqueue(files, settings)
    assert r2["enqueued"] == 0 and r2["duplicates"] == 3
    conn.execute("UPDATE pro_queue SET status='done', finished_at=now()")
    conn.commit()
    r3 = queue.enqueue(files, settings, force=True)
    assert r3["enqueued"] == 3
    rows = conn.execute("SELECT status, attempts, force FROM pro_queue").fetchall()
    assert all(s == "queued" and a == 0 and f for s, a, f in rows)


def test_daily_throttle_and_incremental(conn):
    today = conn.execute("SELECT current_date").fetchone()[0]
    daily.refresh_day(conn, today)
    upd = conn.execute(
        "SELECT updated_at FROM pro_daily_metrics WHERE day = %s", (today,)
    ).fetchone()[0]
    daily.add_batch(conn, done=2, failed=1, facts=7, tokens=500)
    row = conn.execute(
        "SELECT docs_done, docs_failed, facts, tokens_total, updated_at "
        "FROM pro_daily_metrics WHERE day = %s", (today,)
    ).fetchone()
    assert row[:4] == (2, 1, 7, 500)
    assert row[4] == upd  # incremental add must not reset the throttle clock
    # throttled refresh keeps the deltas (no recompute within REFRESH_SECONDS)
    daily.refresh_day(conn, today)
    row2 = conn.execute(
        "SELECT docs_done, tokens_total FROM pro_daily_metrics WHERE day = %s", (today,)
    ).fetchone()
    assert row2 == (2, 500)
    # forced refresh recomputes from raw tables (no events seeded -> zeros)
    daily.refresh_day(conn, today, force=True)
    row3 = conn.execute(
        "SELECT docs_done, tokens_total FROM pro_daily_metrics WHERE day = %s", (today,)
    ).fetchone()
    assert row3 == (0, 0)


def test_cas_upload_shards_by_sha(conn, settings, tmp_path, monkeypatch):
    import hashlib
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from conftest import FakeEmbedder
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    s = replace(settings, storage="cas", uploads_dir=str(tmp_path / "uploads"))
    body = b"Title: T\nEffective from: 2025-01-01\nBody.\n"
    with TestClient(api.create_app(s)) as client:
        r = client.post(
            "/upload",
            files={"files": ("a.md", body, "text/markdown")},
            data={"label": "cas-test"},
        )
        assert r.status_code == 200 and r.json()["saved"] == 1
    sha = hashlib.sha256(body).hexdigest()
    assert (tmp_path / "uploads" / sha[:2] / sha[2:4] / f"{sha}.md").exists()


def test_bounded_graph_and_exact_ego(conn):
    _doc(conn, "doc:g")
    for i in range(6):
        _fact(conn, "doc:g", "X", f"p{i}", f"Y{i}")
    conn.commit()
    g = analytics.build_graph(conn, max_facts=2)
    assert g.number_of_edges() <= 2
    view = analytics.graph_view(conn, entity="X", hops=1, limit=50)
    # ego expansion is exact: all six facts reachable regardless of the sample cap
    assert len(view["edges"]) == 6
    nbrs = analytics.neighbors(conn, "X", depth=1)
    assert nbrs["found"] and len(nbrs["facts"]) == 6
