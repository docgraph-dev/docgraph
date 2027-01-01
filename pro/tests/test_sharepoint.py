# SPDX-License-Identifier: AGPL-3.0-or-later
"""SharePoint connector: source registry, sync via fake clients, Graph delta
parsing (relpaths + folder scoping), unchanged-file skip, REST/API surface."""

from dataclasses import replace

from docgraph_pro import db, sharepoint

from conftest import FakeEmbedder, requires_pg


def rf(name, rel=None, modified="2026-12-01T10:00:00Z"):
    rel = rel or name
    size = len(f"content of {rel}".encode())
    return sharepoint.RemoteFile(name=name, relpath=rel, size=size,
                                 modified=modified, ref=f"id:{rel}")


class FakeClient:
    """Stands in for GraphClient/RestClient: canned listings, real file writes."""

    def __init__(self, files=(), delta_pages=None):
        self.files = list(files)
        self.delta_pages = delta_pages or {}
        self.downloads = []
        self.delta_calls = []
        self.iter_calls = []

    def iter_files(self, folder=""):
        self.iter_calls.append(folder)
        return iter(self.files)

    def delta(self, token=""):
        self.delta_calls.append(token)
        page = self.delta_pages.get(token, ([], [], "tok-next"))
        if isinstance(page, Exception):
            raise page
        return page

    def download(self, remote, dest):
        self.downloads.append(remote.relpath)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(f"content of {remote.relpath}".encode())


class _Gone(Exception):
    """Mimics httpx.HTTPStatusError for an expired delta token (410)."""

    def __init__(self):
        super().__init__("410 Gone")
        self.response = type("R", (), {"status_code": 410})()


def _graph_client(folder=""):
    cfg = sharepoint.SourceConfig(
        name="sp", backend="online", site_url="https://contoso.sharepoint.com/sites/policy",
        drive_id="drv", folder=folder, token="supplied")
    return sharepoint.GraphClient(cfg)  # token + drive_id given: no network in __init__


# ---------------------------------------------------------------- pure tests

def test_credentials_from_env(monkeypatch):
    monkeypatch.setenv("DOCGRAPH_SP_TENANT_ID", "tenant")
    monkeypatch.setenv("DOCGRAPH_SP_CLIENT_ID", "client")
    monkeypatch.setenv("DOCGRAPH_SP_CLIENT_SECRET", "secret")
    monkeypatch.setenv("DOCGRAPH_SP_TOKEN", "bearer")
    assert sharepoint.credentials_from_env() == {
        "tenant_id": "tenant", "client_id": "client",
        "client_secret": "secret", "token": "bearer"}


def test_unchanged_and_stamp(tmp_path):
    dest = tmp_path / "a.md"
    remote = rf("a.md")
    assert not sharepoint._unchanged(dest, remote)  # missing
    dest.write_bytes(f"content of {remote.relpath}".encode())
    sharepoint._stamp(dest, remote)
    assert sharepoint._unchanged(dest, remote)
    newer = rf("a.md", modified="2026-12-02T10:00:00Z")
    assert not sharepoint._unchanged(dest, newer)  # remote modified later
    bigger = sharepoint.RemoteFile(name="a.md", relpath="a.md", size=999,
                                   modified=remote.modified)
    assert not sharepoint._unchanged(dest, bigger)  # size differs
    unstamped = sharepoint.RemoteFile(name="a.md", relpath="a.md", size=remote.size)
    assert not sharepoint._unchanged(dest, unstamped)  # no remote timestamp


def test_graph_delta_relpaths_and_folder_scope():
    client = _graph_client(folder="Policies/2026")
    pages = {
        "https://graph.microsoft.com/v1.0/drives/drv/root/delta": {
            "value": [
                {"id": "1", "name": "a.pdf", "file": {}, "size": 10,
                 "lastModifiedDateTime": "2026-12-01T10:00:00Z",
                 "parentReference": {"path": "/drive/root:/Policies/2026"}},
                {"id": "2", "name": "b.docx", "file": {}, "size": 20,
                 "parentReference": {"path": "/drive/root:/Policies/2026/Sub%20Folder"}},
                {"id": "3", "name": "outside.pdf", "file": {},
                 "parentReference": {"path": "/drive/root:/Other"}},
                {"id": "4", "name": "root.pdf", "file": {},
                 "parentReference": {"path": "/drive/root:"}},
                {"id": "5", "deleted": True},
                {"id": "6", "name": "sub", "folder": {}},
            ],
            "@odata.nextLink": "page2",
        },
        "page2": {
            "value": [{"id": "7", "name": "c.md", "file": {},
                       "parentReference": {"path": "/drive/root:/Policies/2026"}}],
            "@odata.deltaLink": "delta-tok-2",
        },
    }
    client._get = pages.__getitem__
    try:
        files, deleted, token = client.delta("")
    finally:
        client._h.close()
    assert [f.relpath for f in files] == [
        "Policies/2026/a.pdf", "Policies/2026/Sub Folder/b.docx", "Policies/2026/c.md"]
    assert deleted == ["5"] and token == "delta-tok-2"
    assert files[0].modified == "2026-12-01T10:00:00Z" and files[0].ref == "1"


def test_graph_delta_no_folder_keeps_all():
    client = _graph_client()
    client._get = lambda url: {"value": [
        {"id": "1", "name": "a.pdf", "file": {},
         "parentReference": {"path": "/drive/root:/Anywhere"}},
    ], "@odata.deltaLink": "t"}
    try:
        files, _, _ = client.delta("")
    finally:
        client._h.close()
    assert [f.relpath for f in files] == ["Anywhere/a.pdf"]


def test_graph_iter_files_encodes_folder():
    client = _graph_client(folder="My Docs/2026")
    seen = []

    def fake_get(url):
        seen.append(url)
        return {"value": []}

    client._get = fake_get
    try:
        assert list(client.iter_files("My Docs/2026")) == []
    finally:
        client._h.close()
    assert "root:/My%20Docs/2026:/children" in seen[0]


def test_odata_path_quoting():
    assert sharepoint._odata_path("/sites/x/Shared Documents/O'Brien") == \
        "/sites/x/Shared%20Documents/O%27%27Brien"


# ------------------------------------------------------------------ pg tests

@requires_pg
def test_add_and_upsert_source(conn):
    sid = db.add_sharepoint_source(conn, "lib", "online", "https://x/sites/p",
                                   drive_id="drv", folder="Docs")
    sid2 = db.add_sharepoint_source(conn, "lib", "onprem", "https://y/sites/q",
                                    library="Shared Documents")
    assert sid == sid2  # upsert on name
    rows = db.sharepoint_sources(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["backend"] == "onprem" and row["site_url"] == "https://y/sites/q"
    assert row["library"] == "Shared Documents" and row["enabled"] is True
    assert row["last_sync"] is None and row["last_status"] is None


@requires_pg
def test_sync_full_downloads_and_enqueues(conn, settings, tmp_path):
    s = replace(settings, uploads_dir=str(tmp_path / "up"))
    db.add_sharepoint_source(conn, "sp-full", "onprem", "https://sp/sites/x",
                             library="Docs")
    cfg = sharepoint.SourceConfig(name="sp-full", backend="onprem",
                                  site_url="https://sp/sites/x", library="Docs")
    fake = FakeClient(files=[rf("a.md", "sub/a.md"), rf("b.pdf"), rf("skip.exe")])
    r = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert r["downloaded"] == 2 and r["enqueued"] == 2 and r["scanned"] == 2
    assert fake.downloads == ["sub/a.md", "b.pdf"]  # .exe filtered, relpath kept
    assert (tmp_path / "up" / "sharepoint" / "sp-full" / "sub" / "a.md").exists()
    status, last_sync = conn.execute(
        "SELECT last_status, last_sync FROM pro_sharepoint_sources WHERE name='sp-full'"
    ).fetchone()
    assert status.startswith("ok:") and last_sync is not None
    audit = conn.execute(
        "SELECT actor, detail FROM pro_audit WHERE action='sharepoint_sync'"
    ).fetchone()
    assert audit[0] == "sharepoint" and audit[1]["source"] == "sp-full"


@requires_pg
def test_sync_incremental_uses_stored_delta_token(conn, settings, tmp_path):
    s = replace(settings, uploads_dir=str(tmp_path / "up"))
    db.add_sharepoint_source(conn, "sp-delta", "online", "https://x.sharepoint.com/sites/p")
    cfg = sharepoint.SourceConfig(name="sp-delta", backend="online",
                                  site_url="https://x.sharepoint.com/sites/p",
                                  drive_id="drv")
    fake = FakeClient(delta_pages={
        "": ([rf("a.md")], [], "tok-1"),
        "tok-1": ([rf("b.md", "sub/b.md")], ["gone-1"], "tok-2"),
    })
    r1 = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert r1["enqueued"] == 1 and fake.delta_calls == [""]  # first sync: full delta
    r2 = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert fake.delta_calls == ["", "tok-1"]  # second sync: stored token
    assert r2["downloaded"] == 1 and r2["deleted"] == 1
    assert (tmp_path / "up" / "sharepoint" / "sp-delta" / "sub" / "b.md").exists()
    token = conn.execute(
        "SELECT delta_token FROM pro_sharepoint_sources WHERE name='sp-delta'"
    ).fetchone()[0]
    assert token == "tok-2"


@requires_pg
def test_sync_expired_token_falls_back(conn, settings, tmp_path):
    s = replace(settings, uploads_dir=str(tmp_path / "up"))
    db.add_sharepoint_source(conn, "sp-exp", "online", "https://x.sharepoint.com/sites/p")
    conn.execute("UPDATE pro_sharepoint_sources SET delta_token='stale' WHERE name='sp-exp'")
    conn.commit()
    cfg = sharepoint.SourceConfig(name="sp-exp", backend="online",
                                  site_url="https://x.sharepoint.com/sites/p",
                                  drive_id="drv")
    fake = FakeClient(delta_pages={"stale": _Gone(), "": ([rf("a.md")], [], "tok-fresh")})
    r = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert fake.delta_calls == ["stale", ""] and r["enqueued"] == 1
    token = conn.execute(
        "SELECT delta_token FROM pro_sharepoint_sources WHERE name='sp-exp'"
    ).fetchone()[0]
    assert token == "tok-fresh"


@requires_pg
def test_sync_skips_unchanged_files(conn, settings, tmp_path):
    s = replace(settings, uploads_dir=str(tmp_path / "up"))
    db.add_sharepoint_source(conn, "sp-skip", "onprem", "https://sp/sites/x",
                             library="Docs")
    cfg = sharepoint.SourceConfig(name="sp-skip", backend="onprem",
                                  site_url="https://sp/sites/x", library="Docs")
    files = [rf("a.md"), rf("b.pdf", "sub/b.pdf")]
    fake = FakeClient(files=files)
    r1 = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert r1["downloaded"] == 2 and r1["enqueued"] == 2
    r2 = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert r2["downloaded"] == 0 and len(fake.downloads) == 2  # nothing re-fetched
    assert r2["enqueued"] == 0 and r2["duplicates"] == 2  # sha already queued
    fake.files = [rf("a.md", modified="2026-12-02T10:00:00Z"), files[1]]
    r3 = sharepoint.sync_source(conn, s, cfg, client=fake)
    assert r3["downloaded"] == 1 and fake.downloads[-1] == "a.md"  # changed only


@requires_pg
def test_sharepoint_api(conn, settings, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from docgraph_pro import api

    s = replace(settings, uploads_dir=str(tmp_path / "up"))
    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    app = api.create_app(s)
    with TestClient(app) as client:
        r = client.post("/sharepoint/sources", json={
            "name": "api-sp", "site_url": "https://x/sites/p",
            "backend": "onprem", "library": "Docs"})
        assert r.status_code == 200 and r.json()["name"] == "api-sp"
        assert client.post("/sharepoint/sources", json={"name": "x"}).status_code == 400
        rows = client.get("/sharepoint/sources").json()
        assert any(x["name"] == "api-sp" for x in rows)
        assert client.post("/sharepoint/sync", json={"name": "nope"}).status_code == 404

        fake = FakeClient(files=[rf("a.md")])
        monkeypatch.setattr(sharepoint, "make_client", lambda cfg: fake)
        r = client.post("/sharepoint/sync", json={"name": "api-sp"})
        assert r.status_code == 200 and r.json()[0]["enqueued"] == 1

        conn.execute("UPDATE pro_sharepoint_sources SET enabled=FALSE WHERE name='api-sp'")
        conn.commit()
        assert client.post("/sharepoint/sync", json={"all": True}).status_code == 404
        page = client.get("/dashboard")
        assert "SharePoint sources" in page.text
