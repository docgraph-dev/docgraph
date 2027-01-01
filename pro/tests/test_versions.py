# SPDX-License-Identifier: AGPL-3.0-or-later
"""Version lineage + temporal auto-supersession + near-real-time SharePoint.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

import time
from dataclasses import replace

import pytest

from docgraph_pro import analytics, db, queue, sharepoint
from docgraph_pro.pipeline import ingest_paths

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg

V1 = ("Title: Leave Policy\nEffective from: 2025-04-01\n"
      "All permanent staff are entitled to 25 days of annual leave per leave year.\n")
V2 = ("Title: Leave Policy\nEffective from: 2026-01-01\n"
      "All permanent staff are entitled to 27 days of annual leave per leave year.\n")


@pytest.fixture
def policy(tmp_path):
    p = tmp_path / "policy.md"
    p.write_text(V1, encoding="utf-8")
    return p


def _objects(conn, as_of=None, known_at=None):
    return {h.object for h in analytics.visible_facts(conn, as_of=as_of, known_at=known_at)}


def test_version_update_supersedes_and_time_travels(conn, settings, policy, embedder, fake_llm):
    r1 = ingest_paths([str(policy)], settings, embedder=embedder)
    d1 = r1[0].doc_id
    between = conn.execute("SELECT now()").fetchone()[0]
    # commit: now() is the TRANSACTION start time — leaving this tx open would
    # pin every later known_at default on this conn to before v2 was recorded
    conn.commit()
    policy.write_text(V2, encoding="utf-8")
    r2 = ingest_paths([str(policy)], settings, embedder=embedder)
    d2 = r2[0].doc_id
    assert d1 != d2

    rows = conn.execute(
        "SELECT id, version, superseded_by, source_uri FROM pro_documents ORDER BY version"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0][0] == d1 and rows[0][1] == 1 and rows[0][2] == d2
    assert rows[1][0] == d2 and rows[1][1] == 2
    assert rows[0][3] == rows[1][3] == str(policy).replace("\\", "/")

    # current truth: only v2's object; v1's fact carries no mutation, just a
    # supersession pointer from v2's fact
    assert _objects(conn) == {"27 days annual leave"}
    sup = conn.execute(
        "SELECT supersedes FROM pro_facts WHERE doc_id = %s", (d2,)
    ).fetchone()[0]
    assert sup == conn.execute(
        "SELECT id FROM pro_facts WHERE doc_id = %s", (d1,)
    ).fetchone()[0]

    # valid-time travel: before v2's effective date, v1 is the truth
    assert _objects(conn, as_of="2025-06-01") == {"25 days annual leave"}
    # knowledge-time travel: before v2 was recorded, only v1 existed
    assert _objects(conn, known_at=between.isoformat()) == {"25 days annual leave"}

    # re-ingesting identical content does not bump the version
    r3 = ingest_paths([str(policy)], settings, embedder=embedder, force=True)
    assert r3[0].doc_id == d2
    assert conn.execute("SELECT count(*) FROM pro_documents").fetchone()[0] == 2
    assert conn.execute(
        "SELECT version FROM pro_documents WHERE id = %s", (d2,)
    ).fetchone()[0] == 2

    # re-ingesting the OLD version never supersedes the newer one
    policy.write_text(V1, encoding="utf-8")
    r4 = ingest_paths([str(policy)], settings, embedder=embedder, force=True)
    assert r4[0].doc_id == d1
    assert conn.execute(
        "SELECT version FROM pro_documents WHERE id = %s", (d1,)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM pro_facts WHERE doc_id = %s AND supersedes IS NOT NULL",
        (d1,),
    ).fetchone()[0] == 0


def test_worker_version_flow(conn, settings, policy, embedder, fake_llm, monkeypatch):
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)
    monkeypatch.setattr("docgraph_pro.worker._make_llm", lambda s, **kw: fake_llm)
    queue.enqueue([str(policy)], settings)
    run_worker(settings, worker_id="w-ver", batch=10, once=True)
    policy.write_text(V2, encoding="utf-8")
    queue.enqueue([str(policy)], settings)
    run_worker(settings, worker_id="w-ver", batch=10, once=True)
    rows = conn.execute(
        "SELECT version, superseded_by FROM pro_documents ORDER BY version"
    ).fetchall()
    assert [r[0] for r in rows] == [1, 2]
    assert rows[0][1] is not None
    assert _objects(conn) == {"27 days annual leave"}


def test_sharepoint_sync_sets_source_identity(conn, settings, tmp_path):
    settings = replace(settings, uploads_dir=str(tmp_path / "uploads"))
    cfg = sharepoint.SourceConfig(name="testsp", backend="online", folder="")
    rf = sharepoint.RemoteFile(name="policy.md", relpath="policy.md", size=len(V1),
                               modified="2025-04-01T00:00:00Z", ref="item-1")

    class FakeClient:
        def __init__(self, content):
            self.content = content

        def delta(self, token=""):
            return [rf], [], "delta-1"

        def download(self, rf, dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(self.content, encoding="utf-8")

    sharepoint.sync_source(conn, settings, cfg, client=FakeClient(V1))
    row = conn.execute(
        "SELECT source_uri, source_modified FROM pro_queue"
    ).fetchone()
    assert row[0] == "sp:testsp:policy.md"
    assert row[1] is not None
    # changed content at the same item -> new queue row, SAME source identity
    rf2 = sharepoint.RemoteFile(name="policy.md", relpath="policy.md", size=len(V2),
                                modified="2026-01-01T00:00:00Z", ref="item-1")

    class FakeClient2(FakeClient):
        def delta(self, token=""):
            return [rf2], [], "delta-2"

    sharepoint.sync_source(conn, settings, cfg, client=FakeClient2(V2))
    uris = conn.execute(
        "SELECT DISTINCT source_uri FROM pro_queue"
    ).fetchall()
    assert uris == [("sp:testsp:policy.md",)]
    assert conn.execute("SELECT count(*) FROM pro_queue").fetchone()[0] == 2


def test_ensure_subscription_subscribe_and_renew(conn):
    db.add_sharepoint_source(conn, "subsp", "online", "https://x/sites/a")
    cfg = sharepoint.SourceConfig(name="subsp", backend="online")

    class FakeSubClient:
        def __init__(self):
            self.calls = []

        def subscribe(self, url, state, exp):
            self.calls.append(("subscribe", url, state))
            return {"id": "sub-1"}

        def renew_subscription(self, sub_id, exp):
            self.calls.append(("renew", sub_id))
            return {"id": sub_id}

    fake = FakeSubClient()
    sub_id = sharepoint.ensure_subscription(conn, cfg, "https://hook/notifications", client=fake)
    assert sub_id == "sub-1" and fake.calls[0][0] == "subscribe"
    state = conn.execute(
        "SELECT client_state FROM pro_sharepoint_sources WHERE name = 'subsp'"
    ).fetchone()[0]
    assert state and state == fake.calls[0][2]
    # fresh subscription: no call
    sharepoint.ensure_subscription(conn, cfg, "https://hook/notifications", client=fake)
    assert len(fake.calls) == 1
    # expiring within 24h: renew
    conn.execute(
        "UPDATE pro_sharepoint_sources SET subscription_expires = now() + interval '1 hour' "
        "WHERE name = 'subsp'"
    )
    conn.commit()
    sharepoint.ensure_subscription(conn, cfg, "https://hook/notifications", client=fake)
    assert fake.calls[-1] == ("renew", "sub-1")


def test_webhook_receiver(conn, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    db.add_sharepoint_source(conn, "whsp", "online", "https://x/sites/a")
    conn.execute(
        "UPDATE pro_sharepoint_sources SET client_state = 'secret-state' WHERE name = 'whsp'"
    )
    conn.commit()
    synced = []

    def fake_sync(c, s, cfg, **kw):
        synced.append(cfg.name)
        return {"source": cfg.name, "downloaded": 0, "deleted": 0,
                "job_id": None, "enqueued": 0, "duplicates": 0,
                "already_ingested": 0, "scanned": 0}

    monkeypatch.setattr(sharepoint, "sync_source", fake_sync)
    secured = replace(settings, dashboard_password="pw")
    with TestClient(api.create_app(secured)) as client:
        # validation handshake — exempt from the password gate
        r = client.post("/sharepoint/notifications?validationToken=abc123")
        assert r.status_code == 200 and r.text == "abc123"
        # wrong clientState: accepted but nothing triggered
        r = client.post("/sharepoint/notifications",
                        json={"value": [{"clientState": "wrong"}]})
        assert r.status_code == 202
        # correct clientState: background delta sync fires
        r = client.post("/sharepoint/notifications",
                        json={"value": [{"clientState": "secret-state"}]})
        assert r.status_code == 202
        deadline = time.time() + 5
        while not synced and time.time() < deadline:
            time.sleep(0.05)
        assert synced == ["whsp"]


def test_versions_api(conn, settings, policy, embedder, fake_llm, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    ingest_paths([str(policy)], settings, embedder=embedder)
    policy.write_text(V2, encoding="utf-8")
    r2 = ingest_paths([str(policy)], settings, embedder=embedder)
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    with TestClient(api.create_app(settings)) as client:
        data = client.get(f"/documents/{r2[0].doc_id}/versions").json()
        assert [v["version"] for v in data["versions"]] == [1, 2]
        assert data["versions"][0]["superseded_by"] == r2[0].doc_id
        assert data["source_uri"] == str(policy).replace("\\", "/")
        assert client.get("/documents/doc:none/versions").status_code == 404
