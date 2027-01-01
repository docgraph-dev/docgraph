# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dashboard ops backend: stage latency, throughput, dead-letter retry, alias review."""

import pytest

from docgraph_pro import db, queue, resolve
from docgraph_pro.pipeline import ingest_paths

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


@pytest.fixture
def docs(tmp_path):
    a = tmp_path / "leave-2025.md"
    a.write_text(
        "Title: Annual Leave Policy 2025\nEffective from: 2025-04-01\n"
        "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    return (a,)


def test_stage_times_and_throughput(conn, settings, docs, embedder, fake_llm):
    ingest_paths([str(docs[0])], settings, embedder=embedder)
    stages = {s["stage"]: s for s in db.stage_percentiles(conn, minutes=60)}
    assert "parse" in stages and "write" in stages
    assert stages["write"]["p50"] >= 0 and stages["write"]["p95"] >= stages["write"]["p50"]
    assert isinstance(db.throughput_series(conn, minutes=60), list)


def test_dead_letter_and_retry(conn, settings, docs):
    queue.enqueue([str(docs[0])], settings)
    qid = conn.execute("SELECT id FROM pro_queue LIMIT 1").fetchone()[0]
    conn.execute("UPDATE pro_queue SET status='dead', last_error='boom' WHERE id=%s", (qid,))
    conn.commit()
    dead = db.dead_items(conn)
    assert any(d["id"] == qid and d["error"] == "boom" for d in dead)
    assert db.retry_item(conn, qid) is True
    conn.commit()
    row = conn.execute("SELECT status, attempts FROM pro_queue WHERE id=%s", (qid,)).fetchone()
    assert row == ("queued", 0)
    assert db.retry_item(conn, qid) is False  # no longer dead


def test_ops_api(conn, settings, docs, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    ingest_paths([str(docs[0])], settings, embedder=embedder)
    resolve.resolve_entity(conn, "Human Resources", "Organisation")
    conn.execute(
        "INSERT INTO pro_aliases(alias, entity_id, source) "
        "SELECT 'human resourse', id, 'review' FROM pro_entities WHERE canonical='Human Resources'"
    )
    queue.enqueue([str(docs[0])], settings, force=True)
    qid = conn.execute("SELECT id FROM pro_queue LIMIT 1").fetchone()[0]
    conn.execute("UPDATE pro_queue SET status='dead', last_error='x' WHERE id=%s", (qid,))
    conn.commit()

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(settings)
    with TestClient(app) as client:
        assert client.get("/metrics/stages").json()
        assert isinstance(client.get("/metrics/throughput").json(), list)
        assert any(d["id"] == qid for d in client.get("/queue/dead").json())
        assert client.post(f"/queue/{qid}/retry").json()["status"] == "queued"
        assert client.post(f"/queue/{qid}/retry").status_code == 404
        aliases = client.get("/aliases").json()
        assert any(a["alias"] == "human resourse" for a in aliases)
        assert client.post("/aliases/human resourse/approve").json()["status"] == "approved"
        assert client.get("/aliases").json() == []
        page = client.get("/dashboard")
        assert "dead-letter" in page.text.lower() and "review" in page.text.lower()


def test_upload_and_enqueue_api(conn, settings, monkeypatch, tmp_path):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from docgraph_pro import api

    updir = tmp_path / "uploads"
    s = replace(settings, uploads_dir=str(updir))
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(s)
    with TestClient(app) as client:
        files = [("files", ("a.md", b"# T\n\nStaff are entitled to 25 days of annual leave.",
                            "text/markdown"))]
        r = client.post("/upload", files=files,
                        data={"relpaths": '["sub/a.md"]', "label": "test"})
        assert r.status_code == 200
        j = r.json()
        assert j["saved"] == 1 and j["enqueued"] == 1
        assert (updir / "sub" / "a.md").exists()
        # path traversal is rejected
        r2 = client.post("/upload", files=[("files", ("x.md", b"x", "text/markdown"))],
                         data={"relpaths": '["../evil.md"]'})
        assert r2.status_code == 400
        # the professional shell + data engineering page are served
        page = client.get("/dashboard")
        assert "sidebar" in page.text and "Data Engineering" in page.text
