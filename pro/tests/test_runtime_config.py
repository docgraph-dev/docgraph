# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runtime configuration: model registry, discovery, live settings, resolution
precedence, per-run overrides, admin gating. Isolated test store only."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from docgraph_pro import queue, runtime_config

from conftest import FakeEmbedder, requires_pg

pytestmark = requires_pg


@pytest.fixture(autouse=True)
def _clean_cache():
    runtime_config.invalidate()
    yield
    runtime_config.invalidate()


def test_registry_masking_and_lifecycle(conn):
    r = runtime_config.register_model(conn, "local-3b", "http://localhost:8002/v1",
                                      "qwen2.5-3b", api_key="supersecretkey")
    rows = runtime_config.list_models(conn)
    assert rows[0]["api_key_masked"] == "••••tkey"
    assert rows[0]["has_key"] is True
    assert "supersecretkey" not in str(rows)
    runtime_config.set_model_enabled(conn, r["id"], False)
    assert runtime_config.list_models(conn) == []
    assert len(runtime_config.list_models(conn, include_disabled=True)) == 1
    runtime_config.set_model_enabled(conn, r["id"], True)
    runtime_config.set_config(conn, {"model.extraction": r["id"]})
    runtime_config.delete_model(conn, r["id"])
    assert runtime_config.get_config(conn, force=True)["model.extraction"] is None


def test_discovery_registers_served_models(conn, monkeypatch):
    import httpx

    def fake_get(url, headers=None, timeout=None):
        assert url.endswith("/models")
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"data": [{"id": "model-a"}, {"id": "model-b"}]})

    monkeypatch.setattr(httpx, "get", fake_get)
    regs = runtime_config.discover_models(conn, "http://engine:8000/v1", "k")
    assert {m["model_id"] for m in regs} == {"model-a", "model-b"}
    # second discovery dedupes
    assert runtime_config.discover_models(conn, "http://engine:8000/v1", "k") == []


def test_config_validation_and_roundtrip(conn):
    with pytest.raises(SystemExit):
        runtime_config.set_config(conn, {"bogus.key": 1})
    with pytest.raises(SystemExit):
        runtime_config.set_config(conn, {"pipeline.concurrency": 999})
    with pytest.raises(SystemExit):
        runtime_config.set_config(conn, {"verify.guard": 1.5})
    with pytest.raises(SystemExit):
        runtime_config.set_config(conn, {"model.extraction": 12345})  # not registered
    cfg = runtime_config.set_config(conn, {"pipeline.concurrency": 12,
                                           "flags.ml": "false",
                                           "verify.guard": 0.9})
    assert cfg["pipeline.concurrency"] == 12
    assert cfg["flags.ml"] is False
    assert cfg["verify.guard"] == 0.9
    # live: a fresh read sees the change without restart
    assert runtime_config.get_config(conn)["pipeline.concurrency"] == 12


def test_resolution_precedence(conn, settings, monkeypatch):
    monkeypatch.setenv("DOCGRAPH_BASE_URL", "http://env:11434/v1")
    monkeypatch.setenv("DOCGRAPH_MODEL", "env-model")
    monkeypatch.setenv("DOCGRAPH_API_KEY", "envkey")
    # env fallback
    assert runtime_config.resolve_llm(conn, settings) == (
        "http://env:11434/v1", "envkey", "env-model")
    a = runtime_config.register_model(conn, "A", "http://a/v1", "model-a", "key-a")
    b = runtime_config.register_model(conn, "B", "http://b/v1", "model-b", "key-b")
    runtime_config.set_config(conn, {"model.extraction": a["id"], "model.judge": b["id"]})
    assert runtime_config.resolve_llm(conn, settings, "extraction")[2] == "model-a"
    assert runtime_config.resolve_llm(conn, settings, "judge")[2] == "model-b"
    # big falls back to the extraction selection
    assert runtime_config.resolve_llm(conn, settings, "big")[2] == "model-a"
    # per-run override wins (by registry id or model id string)
    assert runtime_config.resolve_llm(conn, settings, "extraction", override=b["id"])[2] == "model-b"
    assert runtime_config.resolve_llm(conn, settings, "extraction", override="model-b")[0] == "http://b/v1"


def test_effective_settings_overlay(settings):
    cfg = {"pipeline.concurrency": 20, "verify.enabled": False, "flags.cascade": False,
           "pipeline.batch": None}
    eff = runtime_config.effective_settings(settings, cfg)
    assert eff.concurrency == 20 and eff.verify_on_ingest is False and eff.cascade is False
    assert runtime_config.effective_settings(settings, {}) is settings


def test_worker_per_run_override(conn, settings, tmp_path, embedder, fake_llm, monkeypatch):
    from docgraph_pro.worker import run_worker

    monkeypatch.setattr("docgraph_pro.worker.get_embedder", lambda s, c=None: embedder)
    monkeypatch.setattr("docgraph_pro.worker._make_llm", lambda s, **kw: fake_llm)
    doc = tmp_path / "p.md"
    doc.write_text("Title: T\nEffective from: 2025-01-01\n"
                   "All permanent staff are entitled to 25 days of annual leave per leave year.\n",
                   encoding="utf-8")
    r = queue.enqueue([str(doc)], settings, model_override="model-x")
    row = conn.execute("SELECT model_override FROM pro_queue WHERE job_id = %s",
                       (r["job_id"],)).fetchone()
    assert row[0] == "model-x"
    res = run_worker(settings, worker_id="w-rc", batch=10, once=True)
    assert res["processed"] == 1


def test_admin_config_gating(conn, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    secured = replace(settings, dashboard_password="bootpw")
    app = api.create_app(secured)
    with TestClient(app) as admin:
        admin.post("/login", json={"username": "admin", "password": "bootpw"})
        admin.post("/admin/users", json={"username": "mgr2", "password": "pw12345",
                                         "role": "management"})
        assert admin.get("/admin/config").status_code == 200
        assert admin.post("/admin/models", json={"label": "m", "base_url": "http://x/v1",
                                                 "model_id": "m1"}).status_code == 200
        assert admin.get("/models").status_code == 200
    with TestClient(app) as mgr:
        mgr.post("/login", json={"username": "mgr2", "password": "pw12345"})
        assert mgr.get("/admin/config").status_code == 403
        assert mgr.post("/admin/config", json={"pipeline.concurrency": 4}).status_code == 403
        assert mgr.get("/models").status_code == 200  # read-only listing allowed
