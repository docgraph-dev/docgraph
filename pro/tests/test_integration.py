# SPDX-License-Identifier: AGPL-3.0-or-later
"""Integration tests against Postgres + pgvector (skipped when unreachable).

Run a local store with: docker compose -f pro/docker-compose.yml up -d
"""

import pytest

from docgraph_pro import analytics, db, history, resolve, search
from docgraph_pro.pipeline import ingest_paths

from conftest import TEST_DIM, FakeEmbedder, requires_pg

pytestmark = requires_pg

DOC_2025 = """Title: Annual Leave Policy 2025
Effective from: 2025-04-01
All permanent staff are entitled to 25 days of annual leave per leave year.
"""
DOC_2026 = """Title: Annual Leave Policy 2026
Effective from: 2026-04-01
Supersedes: Annual Leave Policy 2025
All permanent staff are entitled to 27 days of annual leave per leave year.
"""


@pytest.fixture
def docs(tmp_path):
    a = tmp_path / "leave-2025.md"
    b = tmp_path / "leave-2026.md"
    a.write_text(DOC_2025, encoding="utf-8")
    b.write_text(DOC_2026, encoding="utf-8")
    return a, b


def _ingest(conn, settings, docs, embedder, fake_llm, force=False):
    return ingest_paths(
        [str(p) for p in docs], settings, embedder=embedder, force=force
    )


def _objects(conn, term, as_of=None, known_at=None):
    hits = search.text_search(conn, term, as_of, known_at, 50)
    return [h.object for h in hits]


def test_ingest_and_temporal_supersession(conn, settings, docs, embedder, fake_llm):
    reports = _ingest(conn, settings, docs, embedder, fake_llm)
    assert all(r.status == "ingested" for r in reports)
    assert sum(r.facts for r in reports) == 2

    assert _objects(conn, "annual leave", as_of="2026-03-03") == ["25 days annual leave"]
    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["27 days annual leave"]

    old = conn.execute(
        "SELECT valid_to, status FROM pro_facts WHERE object = '25 days annual leave'"
    ).fetchone()
    assert old == (None, "candidate")  # append-only: old row never mutated
    link = conn.execute(
        "SELECT supersedes FROM pro_facts WHERE object = '27 days annual leave'"
    ).fetchone()[0]
    assert link is not None


def test_incremental_skip_unchanged(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    again = _ingest(conn, settings, docs, embedder, fake_llm)
    assert all(r.status == "skipped" for r in again)
    forced = _ingest(conn, settings, docs, embedder, fake_llm, force=True)
    assert all(r.status == "ingested" for r in forced)


def test_known_at_time_travel(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    conn.execute(
        "UPDATE pro_facts SET recorded_at = '2025-04-02T09:00:00+00:00' "
        "WHERE object = '25 days annual leave'"
    )
    conn.execute(
        "UPDATE pro_facts SET recorded_at = '2026-04-02T09:00:00+00:00' "
        "WHERE object = '27 days annual leave'"
    )
    conn.commit()
    assert _objects(conn, "annual leave", as_of="2026-06-01",
                    known_at="2026-04-01T00:00:00+00:00") == ["25 days annual leave"]
    assert _objects(conn, "annual leave", as_of="2026-06-01",
                    known_at="2026-04-03T00:00:00+00:00") == ["27 days annual leave"]


def test_correction_is_append_only(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    # backdate ingestion so "before the correction" is a well-defined instant
    conn.execute("UPDATE pro_facts SET recorded_at = '2026-04-02T09:00:00+00:00'")
    conn.commit()
    fid = conn.execute(
        "SELECT id FROM pro_facts WHERE object = '27 days annual leave'"
    ).fetchone()[0]
    before = conn.execute(
        "SELECT object, valid_to, status, recorded_at FROM pro_facts WHERE id = %s", (fid,)
    ).fetchone()

    new = history.correct_fact(
        conn, fid, object="28 days annual leave", valid_from="2026-07-01", reason="amendment"
    )
    after = conn.execute(
        "SELECT object, valid_to, status, recorded_at FROM pro_facts WHERE id = %s", (fid,)
    ).fetchone()
    assert before == after  # history immutable

    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["27 days annual leave"]
    assert _objects(conn, "annual leave", as_of="2026-08-01") == ["28 days annual leave"]

    assert _objects(conn, "annual leave", as_of="2026-08-01",
                    known_at="2026-05-01T00:00:00+00:00") == ["27 days annual leave"]
    chain = history.fact_history(conn, new)
    assert [c["object"] for c in chain] == [
        "25 days annual leave", "27 days annual leave", "28 days annual leave"
    ]
    assert chain[-1]["supersedes"] == fid


def test_review_reject_and_accept(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    fid = conn.execute(
        "SELECT id FROM pro_facts WHERE object = '27 days annual leave'"
    ).fetchone()[0]
    history.review_fact(conn, fid, "rejected", "wrong source")
    # rejecting a successor revives its predecessor
    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["25 days annual leave"]
    history.review_fact(conn, fid, "accepted", "verified")
    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["27 days annual leave"]
    n = conn.execute("SELECT count(*) FROM pro_reviews WHERE fact_id = %s", (fid,)).fetchone()[0]
    assert n == 2  # both reviews preserved
    actions = [a["action"] for a in history.audit_log(conn, 10)]
    assert "review" in actions


def test_hybrid_and_vector_search(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    hits = search.search(conn, "annual leave", settings, embedder,
                         as_of="2026-06-01", limit=5, mode="hybrid")
    assert hits and hits[0].object == "27 days annual leave"
    assert hits[0].score > 0

    exact = "Staff entitled_to 27 days annual leave"
    vhits = search.search(conn, exact, settings, embedder,
                          as_of="2026-06-01", limit=5, mode="vector")
    assert vhits[0].object == "27 days annual leave"
    assert vhits[0].vector_distance == pytest.approx(0.0, abs=1e-6)

    thits = search.search(conn, "annual leave", settings, embedder,
                          as_of="2026-06-01", mode="text")
    assert thits[0].text_rank > 0


def test_embedding_cache_reused(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    n1 = conn.execute("SELECT count(*) FROM pro_embeddings").fetchone()[0]
    _ingest(conn, settings, docs, embedder, fake_llm, force=True)
    n2 = conn.execute("SELECT count(*) FROM pro_embeddings").fetchone()[0]
    assert n1 == n2  # identical claim texts embedded once ever


def test_entity_resolution_and_merge(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    canonical, eid, created = resolve.resolve_entity(conn, "STAFF")
    assert canonical == "Staff" and not created
    _, hr_id, _ = resolve.resolve_entity(conn, "Human Resources", "Organisation")
    resolve.resolve_entity(conn, "HR", "Organisation")
    resolve.merge_entities(conn, "HR", "Human Resources")
    canonical2, eid2, _ = resolve.resolve_entity(conn, "hr")
    assert canonical2 == "Human Resources" and eid2 == hr_id


def test_analytics(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    doc_id = conn.execute("SELECT id FROM pro_documents LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT INTO pro_facts (doc_id, subject, predicate, object, evidence, status) "
        "VALUES (%s, '27 days annual leave', 'measured_in', 'Leave Year', "
        "'Entitlement is measured per leave year.', 'candidate')",
        (doc_id,),
    )
    conn.commit()
    pr = analytics.pagerank(conn, as_of="2026-06-01")
    assert any(d["entity"] == "Staff" for d in pr)
    path = analytics.paths(conn, "Staff", "Leave Year", as_of="2026-06-01")
    assert path["path"] == ["Staff", "27 days annual leave", "Leave Year"]
    nbr = analytics.neighbors(conn, "Staff", as_of="2026-06-01")
    assert nbr["found"] and nbr["facts"]
    comms = analytics.communities(conn, as_of="2026-06-01")
    assert comms and comms[0]["size"] >= 2


def test_export_json_and_graphml(conn, settings, docs, embedder, fake_llm, tmp_path):
    _ingest(conn, settings, docs, embedder, fake_llm)
    doc_id = conn.execute("SELECT id FROM pro_documents LIMIT 1").fetchone()[0]
    # an entity-entity relation (the entitled_to object is a literal value leaf)
    conn.execute(
        "INSERT INTO pro_facts (doc_id, subject, predicate, object, evidence, status) "
        "VALUES (%s, 'Staff', 'references', 'Leave Policy', 'Staff refer to Leave Policy.', 'candidate')",
        (doc_id,),
    )
    conn.commit()
    j = tmp_path / "g.json"
    g = tmp_path / "g.graphml"
    assert analytics.export_json(conn, str(j), as_of="2026-06-01") >= 1
    assert analytics.export_graphml(conn, str(g), as_of="2026-06-01") >= 1
    assert j.stat().st_size > 0 and g.stat().st_size > 0


def test_transitive_supersession_after_rejected_correction(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    fid27 = conn.execute(
        "SELECT id FROM pro_facts WHERE object = '27 days annual leave'"
    ).fetchone()[0]
    history.review_fact(conn, fid27, "rejected", "bad source")
    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["25 days annual leave"]
    new = history.correct_fact(conn, fid27, object="28 days annual leave", reason="fix")
    # accepted descendant of a rejected fact still hides the revived ancestor
    assert _objects(conn, "annual leave", as_of="2026-06-01") == ["28 days annual leave"]
    chain = history.fact_history(conn, new)
    assert len(chain) == 3


def test_migrate_dim_guard_and_reindex(conn, settings, docs, embedder, fake_llm):
    _ingest(conn, settings, docs, embedder, fake_llm)
    with pytest.raises(SystemExit):
        db.migrate(conn, TEST_DIM + 1)
    db.reindex(conn, TEST_DIM)
    assert conn.execute("SELECT count(*) FROM pro_fact_vectors").fetchone()[0] == 0
    # guard must detect the real table dimension even if settings are lost
    conn.execute("DELETE FROM pro_settings WHERE key = 'vector_dim'")
    conn.commit()
    assert db.stored_dim(conn) == TEST_DIM
    with pytest.raises(SystemExit):
        db.migrate(conn, TEST_DIM + 1)
    db.migrate(conn, TEST_DIM)


def test_rest_api(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    _ingest(conn, settings, docs, embedder, fake_llm)
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    application = api.create_app(settings)
    with TestClient(application) as client:
        assert client.get("/health").json() == {"status": "ok"}
        hits = client.get("/search", params={"q": "annual leave", "as_of": "2026-06-01"}).json()
        assert hits[0]["object"] == "27 days annual leave"
        assert client.get("/documents").json()
        assert client.get("/entities").json()
        assert client.get("/analytics/pagerank", params={"as_of": "2026-06-01"}).json()
        fid = hits[0]["id"]
        r = client.post(f"/facts/{fid}/review", json={"action": "rejected", "reason": "test"})
        assert r.status_code == 200
        revived = client.get("/search", params={"q": "annual leave", "as_of": "2026-06-01"}).json()
        assert [h["object"] for h in revived] == ["25 days annual leave"]
        r = client.post(f"/facts/{fid}/correct", json={"object": "30 days annual leave"})
        assert r.status_code == 200 and r.json()["supersedes"] == fid
        corrected = client.get("/search", params={"q": "annual leave", "as_of": "2026-06-01"}).json()
        assert [h["object"] for h in corrected] == ["30 days annual leave"]
        assert client.get("/audit").json()


def test_events_emitted_for_run(conn, settings, docs, embedder, fake_llm):
    from docgraph_pro.events import EventEmitter, read_events, recent_runs, run_events

    em = EventEmitter(settings)
    reports = ingest_paths([str(p) for p in docs], settings, embedder=embedder, events=em)
    assert all(r.status == "ingested" for r in reports)
    evs = run_events(settings, em.run_id)
    stages = [e["stage"] for e in evs]
    assert stages[0] == "run_start" and stages[-1] == "run_end"
    # start + completion events per phase (1 chunk per doc here)
    for stage, n in (("parse", 2), ("metadata", 4), ("extract", 4),
                     ("write", 2), ("embed", 4), ("done", 2)):
        assert stages.count(stage) == n
    starts = [e for e in evs if e["stage"] == "metadata" and e["detail"].get("started")]
    assert len(starts) == 2
    assert [e["id"] for e in evs] == sorted(e["id"] for e in evs)
    start = evs[0]["detail"]
    assert start["files"] == 2 and start["extraction_model"]
    done = [e for e in evs if e["stage"] == "done"]
    assert all(e["detail"]["facts"] == 1 for e in done)
    assert read_events(settings, after_id=evs[-1]["id"]) == []
    runs = recent_runs(settings)["runs"]
    assert runs[0]["run_id"] == em.run_id and runs[0]["done"] == 2


def test_failed_and_skipped_events(conn, settings, docs, embedder, fake_llm, tmp_path, monkeypatch):
    from docgraph_pro.events import EventEmitter, run_events

    em = EventEmitter(settings)
    ingest_paths([str(p) for p in docs], settings, embedder=embedder, events=em)
    again = ingest_paths([str(p) for p in docs], settings, embedder=embedder, events=em)
    assert all(r.status == "skipped" for r in again)

    boom = tmp_path / "boom.md"
    # unstructured head: metadata must go through the (exploding) LLM
    boom.write_text("BOOM prose with no title line.\n", encoding="utf-8")

    def exploding_llm(text, schema, system):
        if "BOOM" in text:
            raise RuntimeError("model exploded")
        return fake_llm(text, schema, system)

    em2 = EventEmitter(settings)
    reports = ingest_paths([str(boom)], settings, embedder=embedder,
                           llm=exploding_llm, events=em2)
    assert reports[0].status == "failed"
    evs = run_events(settings, em2.run_id)
    failed = [e for e in evs if e["stage"] == "failed"]
    assert failed and "model exploded" in failed[0]["detail"]["reason"]
    skipped = [e for e in run_events(settings, em.run_id) if e["stage"] == "skipped"]
    assert len(skipped) == 2


def test_dashboard_api(conn, settings, docs, embedder, fake_llm, monkeypatch):
    import json as jsonlib

    from fastapi.testclient import TestClient

    from docgraph_pro import api
    from docgraph_pro.events import EventEmitter

    em = EventEmitter(settings)
    ingest_paths([str(p) for p in docs], settings, embedder=embedder, events=em)
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    application = api.create_app(settings)
    with TestClient(application) as client:
        page = client.get("/dashboard")
        assert page.status_code == 200 and "Ingestion Monitor" in page.text
        runs = client.get("/runs").json()
        assert runs["runs"][0]["run_id"] == em.run_id
        evs = client.get(f"/runs/{em.run_id}/events").json()
        assert evs[0]["stage"] == "run_start"
        doc_id = conn.execute("SELECT id FROM pro_documents LIMIT 1").fetchone()[0]
        g = client.get(f"/documents/{doc_id}/graph").json()
        assert g["document"]["id"] == doc_id
        assert g["entities"] and g["relations"]
        assert g["relations"][0]["evidence"]
        assert client.get("/documents/doc:nope/graph").status_code == 404
        with client.stream("GET", f"/events?after_id={evs[-1]['id'] - 1}") as r:
            assert r.status_code == 200
            got = None
            for line in r.iter_lines():
                if line.startswith("data:"):
                    got = jsonlib.loads(line[5:].strip())
                    break
            assert got and got["run_id"] == em.run_id


def test_enqueue_idempotent(conn, settings, docs):
    from docgraph_pro import queue

    r1 = queue.enqueue([str(p) for p in docs], settings, label="test-job")
    assert r1["enqueued"] == 2 and r1["scanned"] == 2
    r2 = queue.enqueue([str(p) for p in docs], settings)
    assert r2["enqueued"] == 0 and r2["duplicates"] == 2
    rows = conn.execute("SELECT complexity, status FROM pro_queue").fetchall()
    assert all(s == "queued" for _, s in rows)
    assert all(c == "simple" for c, _ in rows)  # tiny test docs


def test_claim_skip_locked_disjoint(conn, settings, docs):
    from docgraph_pro import db, queue

    queue.enqueue([str(p) for p in docs], settings)
    with db.connection(settings) as c1, db.connection(settings) as c2:
        b1 = queue.claim_batch(c1, "w1", 1)
        b2 = queue.claim_batch(c2, "w2", 1)
    ids1 = {r[0] for r in b1}
    ids2 = {r[0] for r in b2}
    assert ids1 and ids2 and not (ids1 & ids2)
    assert conn.execute(
        "SELECT count(*) FROM pro_queue WHERE status='claimed'"
    ).fetchone()[0] == 2


def test_stale_claim_reclaimed(conn, settings, docs):
    from docgraph_pro import db, queue

    queue.enqueue([str(p) for p in docs], settings)
    with db.connection(settings) as c1:
        b1 = queue.claim_batch(c1, "w-dead", 2)
    assert len(b1) == 2
    conn.execute(
        "UPDATE pro_queue SET claimed_at = now() - interval '20 minutes' WHERE status='claimed'"
    )
    conn.commit()
    with db.connection(settings) as c2:
        b2 = queue.claim_batch(c2, "w-live", 2)
    assert {r[0] for r in b2} == {r[0] for r in b1}  # orphaned claims recovered


def test_worker_end_to_end(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from docgraph_pro import queue
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)
    r = queue.enqueue([str(p) for p in docs], settings, label="job")
    res = run_worker(settings, worker_id="w-test", batch=10, once=True)
    assert res["processed"] == 2 and res["failed"] == 0
    statuses = dict(conn.execute(
        "SELECT status, count(*) FROM pro_queue GROUP BY status"
    ).fetchall())
    assert statuses == {"done": 2}
    assert conn.execute(
        "SELECT finished_at FROM pro_jobs WHERE id = %s", (r["job_id"],)
    ).fetchone()[0] is not None
    stages = [e[0] for e in conn.execute(
        "SELECT stage FROM pro_events WHERE run_id = %s ORDER BY id", (r["job_id"],)
    ).fetchall()]
    assert stages[0] == "run_start" and stages[-1] == "run_end"
    assert "done" in stages and "embed" in stages
    assert conn.execute("SELECT count(*) FROM pro_facts").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM pro_workers").fetchone()[0] == 1


def test_force_enqueue_reprocesses_known_doc(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from docgraph_pro import queue
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)
    monkeypatch.setattr("docgraph_pro.worker._make_llm", lambda s, **kw: fake_llm)
    queue.enqueue([str(docs[0])], settings, label="first")
    run_worker(settings, worker_id="w-force", batch=10, once=True)
    assert conn.execute("SELECT count(*) FROM pro_documents").fetchone()[0] == 1

    # plain re-enqueue dedupes; force revives the done row for re-processing
    assert queue.enqueue([str(docs[0])], settings)["enqueued"] == 0
    r2 = queue.enqueue([str(docs[0])], settings, force=True, label="rerun")
    assert r2["enqueued"] == 1
    res = run_worker(settings, worker_id="w-force", batch=10, once=True)
    assert res["processed"] == 1 and res["failed"] == 0
    stages = [e[0] for e in conn.execute(
        "SELECT stage FROM pro_events WHERE run_id = %s ORDER BY id", (r2["job_id"],)
    ).fetchall()]
    assert "done" in stages and "skipped" not in stages
    # append-only: the re-ingest adds a second fact row, never mutates the first
    assert conn.execute("SELECT count(*) FROM pro_facts").fetchone()[0] == 2


def test_worker_retry_then_dead_letter(conn, settings, embedder, tmp_path, monkeypatch):
    from docgraph_pro import queue
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)

    def boom(text, schema, system):
        raise RuntimeError("always fails")

    monkeypatch.setattr("docgraph_pro.worker._make_llm", lambda s, **kw: boom)
    # unstructured head so the failing LLM is hit at the metadata stage
    plain = tmp_path / "plain.md"
    plain.write_text("Just prose, no structured head.\n", encoding="utf-8")
    queue.enqueue([str(plain)], settings)
    for _ in range(3):
        conn.execute("UPDATE pro_queue SET retry_after = NULL WHERE status = 'queued'")
        conn.commit()
        run_worker(settings, worker_id="w-test", batch=10, once=True)
    row = conn.execute("SELECT status, attempts, last_error FROM pro_queue").fetchone()
    assert row[0] == "dead" and row[1] == 3 and "always fails" in row[2]


def test_queue_stats_and_enqueue_api(conn, settings, docs, embedder, fake_llm, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from docgraph_pro import api, queue

    queue.enqueue([str(p) for p in docs], settings, label="api-job")
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    application = api.create_app(settings)
    with TestClient(application) as client:
        s = client.get("/queue/stats").json()
        assert s["queue"]["queued"] == 2
        assert s["jobs"][0]["label"] == "api-job"
        assert client.get("/workers").json() == []
        extra = tmp_path / "extra.md"
        extra.write_text("Title: Extra\nAll permanent staff are entitled to 25 days of annual leave per leave year.\n", encoding="utf-8")
        r = client.post("/enqueue", json={"paths": [str(extra)]}).json()
        assert r["enqueued"] == 1


def test_version_digits_block_merge(conn, settings):
    from docgraph_pro import resolve

    c1, id1, created1 = resolve.resolve_entity(conn, "Annual Leave Policy 2025", "Policy")
    c2, id2, created2 = resolve.resolve_entity(conn, "Annual Leave Policy 2026", "Policy")
    assert created1 and created2 and id1 != id2  # years must not auto-merge
    assert c1 != c2


def test_review_alias_flow(conn, settings, monkeypatch):
    from docgraph_pro import resolve

    resolve.resolve_entity(conn, "Human Resources", "Organisation")
    sim = conn.execute(
        "SELECT similarity('human resourse', 'human resources')"
    ).fetchone()[0]
    monkeypatch.setattr(resolve, "REVIEW_THRESHOLD", sim - 0.05)
    canonical, eid, created = resolve.resolve_entity(
        conn, "Human Resourse", "Organisation", threshold=sim + 0.05
    )
    assert created  # borderline: new entity, not auto-merge
    pending = resolve.pending_aliases(conn)
    assert any(p["alias"] == "human resourse" and p["candidate"] == "Human Resources" for p in pending)
    # review aliases do not canonicalize until approved
    assert resolve.resolve_object(conn, "Human Resourse") == "Human Resourse"
    resolve.approve_alias(conn, "Human Resourse")
    conn.commit()
    assert resolve.resolve_object(conn, "Human Resourse") == "Human Resources"
    assert resolve.pending_aliases(conn) == []


def test_alias_reject(conn, settings, monkeypatch):
    from docgraph_pro import resolve

    resolve.resolve_entity(conn, "Human Resources", "Organisation")
    sim = conn.execute(
        "SELECT similarity('human resourse', 'human resources')"
    ).fetchone()[0]
    monkeypatch.setattr(resolve, "REVIEW_THRESHOLD", sim - 0.05)
    resolve.resolve_entity(conn, "Human Resourse", "Organisation", threshold=sim + 0.05)
    resolve.reject_alias(conn, "Human Resourse")
    conn.commit()
    assert resolve.pending_aliases(conn) == []
    assert resolve.resolve_object(conn, "Human Resourse") == "Human Resourse"


def test_doc_metrics_recorded_on_ingest(conn, settings, docs, embedder, fake_llm):
    from docgraph_pro import db

    reports = ingest_paths([str(docs[0])], settings, embedder=embedder)
    doc_id = reports[0].doc_id
    rows = db.doc_metrics(conn, doc_id)
    assert rows and rows[0]["kind"] == "ingest"
    m = rows[0]
    assert m["proposed"] >= m["kept"] >= 1
    assert 0.0 <= m["gate_rate"] <= 1.0
    assert m["methods"] == ["llm"]  # tiered=False fixture -> LLM extraction tier
    assert m["facts_final"] == reports[0].facts


def test_refine_confirms_append_only(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation
    from docgraph_pro import db
    from docgraph_pro.refine import refine_document

    reports = ingest_paths([str(docs[0])], settings, embedder=embedder)
    doc_id = reports[0].doc_id
    fid = conn.execute("SELECT id FROM pro_facts WHERE doc_id=%s", (doc_id,)).fetchone()[0]
    before = conn.execute(
        "SELECT object, evidence, status FROM pro_facts WHERE id=%s", (fid,)
    ).fetchone()

    def refine_llm(text, schema, system):
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": True, "corrected_predicate": None, "reason": "ok"}
                for i in range(n)
            ])
        if schema is DocMeta:
            return DocMeta(title="Annual Leave Policy", doc_type="policy")
        return ChunkExtraction(
            entities=[Entity(name="Staff", type="Concept")],
            relations=[Relation(
                subject="Staff", predicate="entitled_to", object="25 days annual leave",
                evidence="All permanent staff are entitled to 25 days of annual leave per leave year.",
            )],
        )

    monkeypatch.setattr("docgraph_pro.refine._make_llm", lambda s, **kw: refine_llm)
    report = refine_document(conn, settings, doc_id, emb=embedder, llm=refine_llm)
    assert report["confirmed"] == 1 and report["rejected"] == 0 and report["added"] == 0
    after = conn.execute(
        "SELECT object, evidence, status FROM pro_facts WHERE id=%s", (fid,)
    ).fetchone()
    assert before == after  # fact row immutable; review appended instead
    reviews = conn.execute(
        "SELECT action FROM pro_reviews WHERE fact_id=%s ORDER BY id", (fid,)
    ).fetchall()
    assert reviews[-1][0] == "accepted"
    m = db.doc_metrics(conn, doc_id)[0]
    assert m["kind"] == "refine" and m["verified_rate"] == 1.0
    assert "verify" in m["methods"]


def test_refine_rejects_and_adds(conn, settings, embedder, tmp_path, monkeypatch):
    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation
    from docgraph_pro.refine import refine_document

    doc = tmp_path / "refine.md"
    doc.write_text(
        "Title: Refine Policy\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n"
        "Up to 5 days of unused annual leave may be carried into the following leave year.\n",
        encoding="utf-8",
    )

    def llm_v1(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Refine Policy", doc_type="policy")
        return ChunkExtraction(entities=[Entity(name="Staff", type="Concept")], relations=[
            Relation(subject="Staff", predicate="entitled_to", object="25 days annual leave",
                     evidence="All permanent staff are entitled to 25 days of annual leave per leave year."),
        ])

    reports = ingest_paths([str(doc)], settings, embedder=embedder, llm=llm_v1)
    doc_id = reports[0].doc_id

    def llm_v2(text, schema, system):
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": True, "corrected_predicate": None, "reason": "ok"}
                for i in range(n)
            ])
        if schema is DocMeta:
            return DocMeta(title="Refine Policy", doc_type="policy")
        return ChunkExtraction(entities=[], relations=[
            Relation(subject="unused annual leave", predicate="carried_into",
                     object="following leave year",
                     evidence="Up to 5 days of unused annual leave may be carried into the following leave year."),
        ])

    report = refine_document(conn, settings, doc_id, emb=embedder, llm=llm_v2)
    assert report["rejected"] == 1  # old entitlement claim not re-confirmed
    assert report["added"] == 1     # newly discovered carry-over claim
    statuses = dict(conn.execute(
        "SELECT action, count(*) FROM pro_reviews WHERE reviewer='refine' GROUP BY action"
    ).fetchall())
    assert statuses.get("rejected") == 1 and statuses.get("accepted", 0) == 0
    facts = conn.execute(
        "SELECT object FROM pro_facts WHERE doc_id=%s ORDER BY id", (doc_id,)
    ).fetchall()
    assert len(facts) == 2  # append-only: old row kept, new row added


def test_metrics_and_refine_api(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    reports = ingest_paths([str(docs[0])], settings, embedder=embedder)
    doc_id = reports[0].doc_id
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())

    def refine_llm(text, schema, system):
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": i, "entailed": True, "corrected_predicate": None, "reason": "ok"}
                for i in range(n)
            ])
        return fake_llm(text, schema, system)

    # refine holds its own _make_llm reference (module-level import)
    monkeypatch.setattr("docgraph_pro.refine._make_llm", lambda s, **kw: refine_llm)
    application = api.create_app(settings)
    with TestClient(application) as client:
        mets = client.get(f"/documents/{doc_id}/metrics").json()
        assert mets and mets[0]["kind"] == "ingest"
        r = client.post(f"/documents/{doc_id}/refine")
        assert r.status_code == 200
        assert r.json()["status"] == "started" and r.json()["run_id"]
        # fire-and-forget: wait for the background refine to finish so its
        # pooled connection is returned before teardown truncates the store
        import time
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if any(m["kind"] == "refine" for m in db.doc_metrics(conn, doc_id)):
                break
            time.sleep(0.05)
        else:
            pytest.fail("background refine did not finish within 15s")
        page = client.get("/dashboard")
        assert "Accuracy metrics" in page.text and "refine-btn" in page.text


def test_pool_rolls_back_on_system_exit(conn, settings):
    """A connection returned after SystemExit must hold no locks (regression:
    an open transaction left behind blocked every later TRUNCATE forever)."""
    with pytest.raises(SystemExit):
        with db.connection(settings) as c:
            c.execute("SELECT 1 FROM pro_documents LIMIT 1")
            raise SystemExit("boom")
    conn.execute("SET lock_timeout = '3s'")
    try:
        db.truncate_all(conn)  # raises LockNotAvailable if the pool leaked a lock
    finally:
        conn.execute("SET lock_timeout = '0'")


def test_tiered_regex_skips_llm(conn, settings, embedder, tmp_path):
    from dataclasses import replace

    from docgraph.models import DocMeta
    from docgraph_pro import db

    doc = tmp_path / "policy.md"
    doc.write_text(
        "Title: Tier Policy\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n"
        "Annual leave must be approved by the employee's line manager before booking.\n"
        "Up to 5 days of unused annual leave may be carried into the following leave year.\n",
        encoding="utf-8",
    )

    def meta_only_llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Tier Policy", doc_type="policy")
        raise AssertionError("LLM extraction must not run when tier 1 is accepted")

    reports = ingest_paths([str(doc)], replace(settings, tiered=True),
                           embedder=embedder, llm=meta_only_llm)
    assert reports[0].status == "ingested" and reports[0].facts >= 3
    m = db.doc_metrics(conn, reports[0].doc_id)[0]
    assert m["extraction_tier"] == "regex" and m["escalated"] is False
    assert m["tier1_score"] >= 0.7


def test_tiered_escalates_to_llm(conn, settings, embedder, tmp_path):
    from dataclasses import replace

    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation
    from docgraph_pro import db

    doc = tmp_path / "prose.md"
    doc.write_text(
        "Title: Prose\nThe committee reviewed the proposal and recorded attendance.\n",
        encoding="utf-8",
    )

    def llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Prose", doc_type="other")
        return ChunkExtraction(
            entities=[Entity(name="committee", type="Organisation")],
            relations=[Relation(
                subject="committee", predicate="references", object="proposal",
                evidence="The committee reviewed the proposal and recorded attendance.",
            )],
        )

    reports = ingest_paths([str(doc)], replace(settings, tiered=True),
                           embedder=embedder, llm=llm)
    assert reports[0].status == "ingested" and reports[0].facts == 1
    m = db.doc_metrics(conn, reports[0].doc_id)[0]
    assert m["extraction_tier"] == "llm" and m["escalated"] is True
    assert m["reprocess_reason"]


def test_reprocessed_api(conn, settings, embedder, tmp_path, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation
    from docgraph_pro import api

    doc = tmp_path / "prose2.md"
    doc.write_text(
        "Title: Prose2\nThe committee reviewed the proposal and recorded attendance.\n",
        encoding="utf-8",
    )

    def llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Prose2", doc_type="other")
        return ChunkExtraction(
            entities=[Entity(name="committee", type="Organisation")],
            relations=[Relation(
                subject="committee", predicate="references", object="proposal",
                evidence="The committee reviewed the proposal and recorded attendance.",
            )],
        )

    reports = ingest_paths([str(doc)], replace(settings, tiered=True),
                           embedder=embedder, llm=llm)
    doc_id = reports[0].doc_id
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    application = api.create_app(settings)
    with TestClient(application) as client:
        rows = client.get("/reprocessed").json()
        assert any(r["doc_id"] == doc_id and r["escalated"] for r in rows)
        row = next(r for r in rows if r["doc_id"] == doc_id)
        assert row["before"] and row["after"]
        page = client.get("/dashboard")
        assert "Re-processed for accuracy" in page.text


def test_mcp_server_tools(settings, monkeypatch):
    from docgraph_pro import mcp_ext

    monkeypatch.setattr(mcp_ext, "get_embedder", lambda s: FakeEmbedder())
    server = mcp_ext.build_server(settings)
    names = set(server._tool_manager._tools)
    assert {
        "search_facts", "fact_history", "term_history", "correct_fact", "review_fact",
        "entities", "pagerank", "communities", "shortest_path", "neighborhood",
        "documents", "audit",
    } <= names


def test_regex_metadata_skips_llm(conn, settings, embedder, tmp_path):
    from docgraph_pro.events import EventEmitter

    doc = tmp_path / "article.md"
    doc.write_text(
        "# Remnant Cholesterol in Young Adulthood\n\n"
        "Journal: Circulation · 2023\nDOI: 10.1161/CIRCIMAGING.123.015589\n"
        "PMCID: PMC10659242\n\n## Abstract\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )

    def llm(text, schema, system):
        from docgraph.models import DocMeta
        if schema is DocMeta:
            raise AssertionError("structured head must not need the metadata LLM")
        from docgraph.models import ChunkExtraction
        return ChunkExtraction()

    reports = ingest_paths([str(doc)], settings, embedder=embedder, llm=llm,
                           events=EventEmitter(settings))
    assert reports[0].status == "ingested"
    row = conn.execute(
        "SELECT title, doc_type, meta->>'reference' FROM pro_documents WHERE id=%s",
        (reports[0].doc_id,),
    ).fetchone()
    assert row[0] == "Remnant Cholesterol in Young Adulthood"
    assert row[1] == "article" and row[2] == "10.1161/CIRCIMAGING.123.015589"
    evs = conn.execute(
        "SELECT detail->>'source' FROM pro_events WHERE stage='metadata' AND doc_id=%s",
        (reports[0].doc_id,),
    ).fetchall()
    assert ("regex",) in evs


def test_parallel_verify_on_ingest(conn, settings, embedder, tmp_path):
    from dataclasses import replace

    from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation

    docs = []
    for i in (1, 2):
        d = tmp_path / f"pol{i}.md"
        d.write_text(
            f"Title: Policy {i}\nEffective from: 2026-0{i}-01\n"
            "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
            encoding="utf-8",
        )
        docs.append(str(d))

    def llm(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Policy", doc_type="policy")
        if getattr(schema, "__name__", "") == "Verdicts":
            n = text.count("\n") + 1
            return schema(verdicts=[
                {"index": j, "entailed": True, "corrected_predicate": None, "reason": "ok"}
                for j in range(n)
            ])
        return ChunkExtraction(
            entities=[Entity(name="Staff", type="Concept")],
            relations=[Relation(
                subject="Staff", predicate="entitled_to", object="25 days annual leave",
                evidence="All permanent staff are entitled to 25 days of annual leave per leave year.",
            )],
        )

    from docgraph_pro.events import EventEmitter

    s = replace(settings, verify_on_ingest=True)
    reports = ingest_paths(docs, s, embedder=embedder, llm=llm,
                           events=EventEmitter(s))
    assert all(r.status == "ingested" and r.facts for r in reports)
    for r in reports:
        kinds = [m["kind"] for m in db.doc_metrics(conn, r.doc_id)]
        assert "verify" in kinds  # parallel verify recorded metrics per doc
        evs = conn.execute(
            "SELECT count(*) FROM pro_events WHERE stage='verified' AND doc_id=%s",
            (r.doc_id,),
        ).fetchone()[0]
        assert evs == 1


def test_claim_prefers_simple(conn, settings, tmp_path):
    from docgraph_pro import queue

    small = tmp_path / "small.md"
    small.write_text("Title: Small\nEffective from: 2026-01-01\nShort policy.\n",
                     encoding="utf-8")
    bigs = []
    for i in (1, 2):
        b = tmp_path / f"big{i}.md"
        b.write_text(f"Title: Big {i}\nEffective from: 2026-01-01\n" + "x" * 30_000,
                     encoding="utf-8")
        bigs.append(str(b))
    queue.enqueue(bigs + [str(small)], settings)  # standard complexity enqueued first
    items = queue.claim_batch(conn, "w-order-test", 2)
    claimed = {it[2] for it in items}
    assert str(small) in claimed  # simple jumps ahead of the two standard docs
    assert len(claimed & set(bigs)) == 1
    left = conn.execute("SELECT path FROM pro_queue WHERE status='queued'").fetchall()
    assert len(left) == 1 and left[0][0] in bigs


def test_csv_table_tier_skips_llm(conn, settings, embedder, tmp_path):
    from dataclasses import replace

    from docgraph.models import DocMeta
    from docgraph_pro import db

    csv = tmp_path / "deaths.csv"
    csv.write_text(
        "country,year,deaths\nFrance,2020,42\nGermany,2020,51\n"
        "Spain,2021,33\nItaly,2021,29\n",
        encoding="utf-8",
    )

    def meta_only(text, schema, system):
        if schema is DocMeta:
            return DocMeta(title="Deaths dataset", doc_type="dataset")
        raise AssertionError("table tier must extract CSV without the LLM")

    reports = ingest_paths([str(csv)], replace(settings, tiered=True),
                           embedder=embedder, llm=meta_only)
    assert reports[0].status == "ingested" and reports[0].facts >= 6
    m = db.doc_metrics(conn, reports[0].doc_id)[0]
    assert m["extraction_tier"] == "regex" and m["escalated"] is False
    rows = conn.execute(
        "SELECT subject, predicate, object FROM pro_facts WHERE doc_id=%s ORDER BY id",
        (reports[0].doc_id,),
    ).fetchall()
    assert ("France", "year", "2020") in rows
    assert ("Germany", "deaths", "51") in rows
