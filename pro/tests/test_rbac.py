# SPDX-License-Identifier: AGPL-3.0-or-later
"""RBAC: bootstrap admin, login/sessions, role enforcement, user management,
weekly reports. Integration tests use the isolated test store."""

from dataclasses import replace

import pytest

from docgraph_pro import auth

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


@pytest.fixture
def rbac_settings(settings):
    return replace(settings, dashboard_password="bootpw")


@pytest.fixture
def app(rbac_settings, monkeypatch):
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    return api.create_app(rbac_settings)


def _login(client, username, password):
    return client.post("/login", json={"username": username, "password": password})


def _seed_fact(conn):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, path, title, doc_type) "
        "VALUES ('doc:rbac','sha:rbac','x','t','article')"
    )
    conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status) "
        "VALUES ('doc:rbac','Staff','entitled_to','25 days','ev','candidate')"
    )
    conn.commit()
    return conn.execute("SELECT id FROM pro_facts LIMIT 1").fetchone()[0]


def test_bootstrap_login_and_session(app, conn):
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        # env password bootstrapped the admin account
        users = auth.list_users(conn)
        assert any(u["username"] == "admin" and u["role"] == "admin" for u in users)
        assert _login(client, "admin", "wrong").status_code == 401
        r = _login(client, "admin", "bootpw")
        assert r.status_code == 200 and r.json()["role"] == "admin"
        s = client.get("/session").json()
        assert s["authenticated"] and s["username"] == "admin" and s["role"] == "admin"
        assert client.get("/metrics/daily?days=7").status_code == 200
        client.post("/logout")
        assert client.get("/session").json()["authenticated"] is False
        assert client.get("/metrics/daily").status_code == 401


def test_role_enforcement(app, conn, tmp_path):
    from fastapi.testclient import TestClient

    fid = _seed_fact(conn)
    doc = tmp_path / "p.md"
    doc.write_text("Title: T\nEffective from: 2025-01-01\nBody.\n", encoding="utf-8")
    with TestClient(app) as admin:
        _login(admin, "admin", "bootpw")
        for name, role in (("onto", "ontologist"), ("eng", "data_engineer"),
                           ("mgr", "management")):
            r = admin.post("/admin/users", json={"username": name, "password": "pw12345",
                                                 "role": role})
            assert r.status_code == 200
        assert admin.get("/admin/users").status_code == 200

    def client_for(name):
        c = TestClient(app)
        c.__enter__()
        assert _login(c, name, "pw12345").status_code == 200
        return c

    onto, eng, mgr = client_for("onto"), client_for("eng"), client_for("mgr")
    try:
        # knowledge writes: ontologist yes, engineer/management no
        assert onto.post(f"/facts/{fid}/review", json={"action": "accepted"}).status_code == 200
        assert eng.post(f"/facts/{fid}/review", json={"action": "accepted"}).status_code == 403
        assert mgr.post(f"/facts/{fid}/review", json={"action": "accepted"}).status_code == 403
        # pipeline writes: engineer yes, ontologist/management no
        assert eng.post("/enqueue", json={"paths": [str(doc)]}).status_code == 200
        assert onto.post("/enqueue", json={"paths": [str(doc)]}).status_code == 403
        assert mgr.post("/enqueue", json={"paths": [str(doc)]}).status_code == 403
        # reads: everyone
        for c in (onto, eng, mgr):
            assert c.get("/metrics/daily?days=7").status_code == 200
            assert c.get("/documents").status_code == 200
        # admin surface: admin only
        assert mgr.get("/admin/users").status_code == 403
        assert onto.get("/admin/users").status_code == 403
        # vocab governance: ontologist yes, engineer no
        assert onto.post("/vocabularies/mine", json={}).status_code == 200
        assert eng.post("/vocabularies/mine", json={}).status_code == 403
    finally:
        for c in (onto, eng, mgr):
            c.__exit__(None, None, None)


def test_user_management_revokes_sessions(app, conn):
    from fastapi.testclient import TestClient

    with TestClient(app) as admin:
        _login(admin, "admin", "bootpw")
        admin.post("/admin/users", json={"username": "temp", "password": "pw12345",
                                         "role": "management"})
    with TestClient(app) as user:
        _login(user, "temp", "pw12345")
        assert user.get("/session").json()["authenticated"] is True
        # role change revokes the session immediately
        with TestClient(app) as admin:
            _login(admin, "admin", "bootpw")
            admin.post("/admin/users/temp/role", json={"role": "data_engineer"})
        assert user.get("/session").json()["authenticated"] is False
        assert _login(user, "temp", "pw12345").status_code == 200
        assert user.get("/session").json()["role"] == "data_engineer"
        # disable revokes too
        with TestClient(app) as admin:
            _login(admin, "admin", "bootpw")
            admin.post("/admin/users/temp/disable", json={"disabled": True})
        assert user.get("/session").json()["authenticated"] is False
        assert _login(user, "temp", "pw12345").status_code == 401
        # re-enable + password reset
        with TestClient(app) as admin:
            _login(admin, "admin", "bootpw")
            admin.post("/admin/users/temp/disable", json={"disabled": False})
            admin.post("/admin/users/temp/password", json={"password": "newpw999"})
        assert _login(user, "temp", "pw12345").status_code == 401
        assert _login(user, "temp", "newpw999").status_code == 200


def test_open_mode_unchanged(conn, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(settings)  # no password, no users
    with TestClient(app) as client:
        assert client.get("/dashboard").status_code == 200
        assert client.get("/session").json() == {"auth_enabled": False, "authenticated": True,
                                                 "username": None, "role": None}
        assert client.get("/login", follow_redirects=False).status_code in (302, 307)


def test_weekly_reports(app, conn):
    from fastapi.testclient import TestClient

    conn.execute(
        "INSERT INTO pro_daily_metrics(day, docs_done, docs_failed, facts, tokens_total, "
        "llm_calls, tokens_by_step, gate_rate) VALUES "
        "(current_date - 1, 5, 1, 40, 50000, 40, '{\"extract\": 45000, \"verify\": 5000}', 0.8),"
        "(current_date - 8, 3, 0, 20, 25000, 20, '{\"extract\": 25000}', 0.9)"
    )
    conn.commit()
    with TestClient(app) as client:
        _login(client, "admin", "bootpw")
        data = client.get("/reports/weekly?weeks=4").json()
        assert len(data["weeks"]) == 2
        total = sum(w["docs_done"] for w in data["weeks"])
        assert total == 8
        assert sum(w["tokens_total"] for w in data["weeks"]) == 75000
        steps = data["weeks"][-1]["tokens_by_step"]
        assert steps.get("extract", 0) >= 25000
        csv_r = client.get("/reports/weekly/export?weeks=4&format=csv")
        assert csv_r.status_code == 200 and csv_r.text.startswith("week,docs_done")
        js = client.get("/reports/weekly/export?weeks=4&format=json")
        assert js.status_code == 200 and "weeks" in js.json()
