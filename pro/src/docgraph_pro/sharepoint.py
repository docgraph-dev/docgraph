# SPDX-License-Identifier: AGPL-3.0-or-later
"""SharePoint connector: sync documents from SharePoint Online (Microsoft Graph)
or SharePoint On-Premises (REST) into the ingestion queue.

Auth is Azure AD app-only (client credentials). The OAuth token is acquired with a
direct POST (no msal dependency): Online via login.microsoftonline.com, On-Prem via
the ACS low-trust endpoint (or a supplied bearer token). Files are downloaded into
the uploads directory (preserving relative paths) and enqueued for the worker fleet.

Secrets come from the environment (DOCGRAPH_SP_*); per-source site/library/folder
config and sync state live in pro_sharepoint_sources.
"""

import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

DOC_EXT = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
           ".md", ".markdown", ".html", ".htm", ".txt", ".csv"}


@dataclass
class RemoteFile:
    name: str
    relpath: str          # path relative to the source folder
    size: int = 0
    modified: str = ""
    ref: str = ""         # download reference (Graph item id or server-relative url)
    deleted: bool = False


@dataclass
class SourceConfig:
    name: str
    backend: str = "online"        # online | onprem
    site_url: str = ""
    drive_id: str = ""             # online: drive id (blank = default drive)
    library: str = ""              # onprem: document library name
    folder: str = ""
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = ""
    token: str = ""                # optional supplied bearer (onprem)
    vocab_name: str = ""           # controlled vocabulary bound to this source
    vocab_mode: str = ""           # open | closed (blank = vocabulary default)
    vocab_version: int | None = None  # explicit version (canary); None = active
    areas: list = field(default_factory=list)  # business-area tags for cost attribution
    over_budget_policy: str = "stop"  # stop | warn when a tagged area is over budget
    extra: dict = field(default_factory=dict)


def credentials_from_env() -> dict:
    return {
        "tenant_id": os.getenv("DOCGRAPH_SP_TENANT_ID", ""),
        "client_id": os.getenv("DOCGRAPH_SP_CLIENT_ID", ""),
        "client_secret": os.getenv("DOCGRAPH_SP_CLIENT_SECRET", ""),
        "token": os.getenv("DOCGRAPH_SP_TOKEN", ""),
    }


def _http():
    import httpx

    return httpx.Client(timeout=120, follow_redirects=True)


def _parse_modified(stamp: str) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _unchanged(dest: Path, rf: RemoteFile) -> bool:
    """Same size and local mtime at/after the remote modified time (1s tolerance
    for filesystem timestamp rounding)."""
    ts = _parse_modified(rf.modified)
    if ts is None or not dest.exists():
        return False
    st = dest.stat()
    return st.st_size == rf.size and st.st_mtime >= ts - 1.0


def _stamp(dest: Path, rf: RemoteFile) -> None:
    ts = _parse_modified(rf.modified)
    if ts is not None:
        os.utime(dest, (ts, ts))


def _odata_path(server_rel: str) -> str:
    """Server-relative path inside an OData string literal: escape quotes, then URL."""
    return quote(server_rel.replace("'", "''"), safe="/")


def _stream_to_file(h, url, headers, dest: Path, refresh) -> None:
    for attempt in (1, 2):
        with h.stream("GET", url, headers=headers()) as r:
            if r.status_code == 401 and attempt == 1:
                refresh()
                continue
            r.raise_for_status()
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
            return


def acquire_graph_token(tenant_id: str, client_id: str, client_secret: str) -> str:
    with _http() as h:
        r = h.post(
            f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
            data={"grant_type": "client_credentials", "client_id": client_id,
                  "client_secret": client_secret,
                  "scope": "https://graph.microsoft.com/.default"},
        )
        r.raise_for_status()
        return r.json()["access_token"]


def acquire_acs_token(tenant_id: str, client_id: str, client_secret: str,
                      host: str) -> str:
    """On-prem app-only (ACS low-trust). The app principal must be registered at
    the site collection; resource is the SharePoint principal for the host."""
    principal = f"00000003-0000-0ff1-ce00-000000000000/{host}@{tenant_id}"
    with _http() as h:
        r = h.post(
            f"https://accounts.accesscontrol.windows.net/{tenant_id}/tokens/OAuth/2",
            data={"grant_type": "client_credentials",
                  "client_id": f"{client_id}@{tenant_id}",
                  "client_secret": client_secret, "resource": principal},
        )
        r.raise_for_status()
        return r.json()["access_token"]


class GraphClient:
    """SharePoint Online via Microsoft Graph."""

    def __init__(self, cfg: SourceConfig):
        self.cfg = cfg
        self._h = _http()
        self._base = "https://graph.microsoft.com/v1.0"
        self._token = cfg.token or self._acquire()
        self._drive = cfg.drive_id or self._default_drive()

    def _acquire(self):
        return acquire_graph_token(self.cfg.tenant_id, self.cfg.client_id,
                                   self.cfg.client_secret)

    def _refresh(self):
        if not self.cfg.token:  # a supplied bearer is the caller's to manage
            self._token = self._acquire()

    def _headers(self):
        return {"Authorization": f"Bearer {self._token}"}

    def _site_id(self):
        # site_url like https://{host}/sites/{name}
        u = urlparse(self.cfg.site_url)
        path = u.path.strip("/")
        r = self._h.get(f"{self._base}/sites/{u.hostname}:/{quote(path, safe='/')}",
                        headers=self._headers())
        r.raise_for_status()
        return r.json()["id"]

    def _default_drive(self):
        sid = self._site_id()
        r = self._h.get(f"{self._base}/sites/{sid}/drive", headers=self._headers())
        r.raise_for_status()
        return r.json()["id"]

    def _get(self, url):
        r = self._h.get(url, headers=self._headers())
        if r.status_code == 401:
            self._refresh()
            r = self._h.get(url, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def iter_files(self, folder: str = ""):
        """Recursively yield files under folder (full traversal)."""
        folder = folder.strip("/")
        root = (f"{self._base}/drives/{self._drive}/root:/{quote(folder, safe='/')}:/children"
                if folder else f"{self._base}/drives/{self._drive}/root/children")
        yield from self._walk(root, folder)

    def _walk(self, url, prefix):
        data = self._get(url)
        for it in data.get("value", []):
            name = it.get("name", "")
            rel = f"{prefix}/{name}".strip("/") if prefix else name
            if "folder" in it:
                yield from self._walk(it["@odata.id"] + "/children"
                                      if "@odata.id" in it
                                      else f"{self._base}/drives/{self._drive}/items/{it['id']}/children",
                                      rel)
            elif "file" in it:
                yield RemoteFile(name=name, relpath=rel, size=it.get("size", 0),
                                 modified=it.get("lastModifiedDateTime", ""), ref=it["id"])
        nxt = data.get("@odata.nextLink")
        if nxt:
            yield from self._walk(nxt, prefix)

    def delta(self, token: str = ""):
        """Drive delta query -> (files, deleted_refs, next_delta_token).

        Files keep their drive-relative paths and are scoped to cfg.folder."""
        url = token or f"{self._base}/drives/{self._drive}/root/delta"
        folder = self.cfg.folder.strip("/")
        files, deleted = [], []
        while url:
            data = self._get(url)
            for it in data.get("value", []):
                if it.get("deleted"):
                    deleted.append(it["id"])
                    continue
                if "file" not in it:
                    continue
                parent = it.get("parentReference", {}).get("path", "")
                rel_dir = unquote(parent.split("root:", 1)[-1]).strip("/")
                name = it.get("name", "")
                rel = f"{rel_dir}/{name}".strip("/")
                if folder and not rel.startswith(folder + "/"):
                    continue
                files.append(RemoteFile(name=name, relpath=rel, size=it.get("size", 0),
                                        modified=it.get("lastModifiedDateTime", ""),
                                        ref=it["id"]))
            url = data.get("@odata.nextLink")
            if not url:
                return files, deleted, data.get("@odata.deltaLink", "")

    def download(self, rf: RemoteFile, dest: Path):
        url = f"{self._base}/drives/{self._drive}/items/{rf.ref}/content"
        _stream_to_file(self._h, url, self._headers, dest, self._refresh)

    def subscribe(self, notification_url: str, client_state: str, expiration: str) -> dict:
        """Change notifications on the drive root -> near-real-time sync."""
        payload = {
            "changeType": "updated",
            "notificationUrl": notification_url,
            "resource": f"/drives/{self._drive}/root",
            "expirationDateTime": expiration,
            "clientState": client_state,
        }
        for attempt in (1, 2):
            r = self._h.post(
                f"{self._base}/subscriptions",
                headers={**self._headers(), "Content-Type": "application/json"},
                json=payload,
            )
            if r.status_code == 401 and attempt == 1:
                self._refresh()
                continue
            r.raise_for_status()
            return r.json()

    def renew_subscription(self, sub_id: str, expiration: str) -> dict:
        for attempt in (1, 2):
            r = self._h.patch(
                f"{self._base}/subscriptions/{sub_id}",
                headers={**self._headers(), "Content-Type": "application/json"},
                json={"expirationDateTime": expiration},
            )
            if r.status_code == 401 and attempt == 1:
                self._refresh()
                continue
            r.raise_for_status()
            return r.json()


class RestClient:
    """SharePoint On-Premises via the REST API."""

    def __init__(self, cfg: SourceConfig):
        self.cfg = cfg
        self._host = urlparse(cfg.site_url).hostname
        self._h = _http()
        self._token = cfg.token or self._acquire()
        self._site = cfg.site_url.rstrip("/")
        self._root = f"/{urlparse(cfg.site_url).path.strip('/')}/{cfg.library}".rstrip("/")
        if cfg.folder:
            self._root = f"{self._root}/{cfg.folder.strip('/')}"

    def _acquire(self):
        return acquire_acs_token(self.cfg.tenant_id, self.cfg.client_id,
                                 self.cfg.client_secret, self._host)

    def _refresh(self):
        if not self.cfg.token:
            self._token = self._acquire()

    def _headers(self):
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json;odata=verbose"}

    def _get(self, url):
        r = self._h.get(url, headers=self._headers())
        if r.status_code == 401:
            self._refresh()
            r = self._h.get(url, headers=self._headers())
        r.raise_for_status()
        return r.json()["d"]

    def iter_files(self, folder: str = ""):
        base = self._root + ("/" + folder.strip("/") if folder else "")
        yield from self._walk(base, folder)

    def _walk(self, server_rel, prefix):
        api = f"{self._site}/_api/web/GetFolderByServerRelativeUrl('{_odata_path(server_rel)}')"
        for f in self._get(api + "/Files").get("results", []):
            name = f["Name"]
            rel = f"{prefix}/{name}".strip("/") if prefix else name
            yield RemoteFile(name=name, relpath=rel, size=int(f.get("Length", 0)),
                             modified=f.get("TimeLastModified", ""),
                             ref=f["ServerRelativeUrl"])
        for sub in self._get(api + "/Folders").get("results", []):
            if sub["Name"].startswith("_") or sub["Name"] == "Forms":
                continue
            rel = f"{prefix}/{sub['Name']}".strip("/") if prefix else sub["Name"]
            yield from self._walk(sub["ServerRelativeUrl"], rel)

    def download(self, rf: RemoteFile, dest: Path):
        url = f"{self._site}/_api/web/GetFileByServerRelativeUrl('{_odata_path(rf.ref)}')/$value"
        _stream_to_file(self._h, url, self._headers, dest, self._refresh)


def make_client(cfg: SourceConfig):
    return GraphClient(cfg) if cfg.backend == "online" else RestClient(cfg)


def cfg_from_row(s: dict, creds: dict) -> SourceConfig:
    return SourceConfig(
        name=s["name"], backend=s["backend"], site_url=s["site_url"],
        drive_id=s["drive_id"], library=s["library"], folder=s["folder"],
        vocab_name=s.get("vocab_name") or "", vocab_mode=s.get("vocab_mode") or "",
        vocab_version=s.get("vocab_version"),
        areas=s.get("business_areas") or [],
        over_budget_policy=s.get("over_budget_policy") or "stop", **creds)


def ensure_subscription(conn, cfg: SourceConfig, webhook_url: str, client=None) -> str:
    """Subscribe to Graph change notifications, or renew when <24 h remain.
    Drive subscriptions expire (Graph caps them at ~3 days); the watch loop
    calls this every cycle so push never silently lapses. Returns the sub id."""
    client = client or make_client(cfg)
    row = conn.execute(
        "SELECT subscription_id, subscription_expires, client_state "
        "FROM pro_sharepoint_sources WHERE name = %s", (cfg.name,),
    ).fetchone()
    now = datetime.now(timezone.utc)
    exp = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if row and row[0]:
        sub_id, expires, _state = row
        if expires and expires > now + timedelta(hours=24):
            return sub_id  # still fresh
        client.renew_subscription(sub_id, exp)
        conn.execute(
            "UPDATE pro_sharepoint_sources SET subscription_expires = %s WHERE name = %s",
            (exp, cfg.name),
        )
        conn.commit()
        return sub_id
    state = secrets.token_urlsafe(24)
    sub = client.subscribe(webhook_url, state, exp)
    conn.execute(
        "UPDATE pro_sharepoint_sources SET subscription_id = %s, "
        "subscription_expires = %s, client_state = %s WHERE name = %s",
        (sub["id"], exp, state, cfg.name),
    )
    conn.commit()
    return sub["id"]


def sync_source(conn, settings, cfg: SourceConfig, full: bool = False,
                client=None) -> dict:
    """Download documents from a SharePoint source into the uploads dir and enqueue
    them. Incremental by default (Graph delta / stored delta token); full re-lists.
    Unchanged files (size + mtime) are not re-downloaded. Remote deletions are only
    recorded in the audit log — the fact store is append-only."""
    from . import db, queue

    client = client or make_client(cfg)
    dest_root = Path(settings.uploads_dir) / "sharepoint" / cfg.name
    delta_token = ""
    if not full:
        row = conn.execute(
            "SELECT delta_token FROM pro_sharepoint_sources WHERE name = %s", (cfg.name,)
        ).fetchone()
        delta_token = row[0] if row and row[0] else ""

    files, deleted, next_token = [], [], ""
    if cfg.backend == "online" and not full:
        try:
            files, deleted, next_token = client.delta(delta_token)
        except Exception as e:
            # an expired delta token (410 Gone) falls back to a full enumeration
            resp = getattr(e, "response", None)
            if not delta_token or getattr(resp, "status_code", None) != 410:
                raise
            files, deleted, next_token = client.delta("")
    else:
        files = list(client.iter_files(cfg.folder))
        if cfg.backend == "online":
            try:
                _, _, next_token = client.delta("")
            except Exception:
                next_token = ""

    paths, fetched = [], 0
    source_uris, source_mod = {}, {}
    for rf in files:
        if rf.deleted or Path(rf.name).suffix.lower() not in DOC_EXT:
            continue
        dest = dest_root / rf.relpath
        if not _unchanged(dest, rf):
            client.download(rf, dest)
            _stamp(dest, rf)
            fetched += 1
        sp = str(dest)
        paths.append(sp)
        # stable identity across versions: the source-relative item path, not
        # the content hash — an updated file ingests as a linked new version
        source_uris[sp] = f"sp:{cfg.name}:{rf.relpath}"
        if rf.modified:
            source_mod[sp] = rf.modified

    from . import sources

    reg = sources.get_source(conn, name=cfg.name)
    result = queue.enqueue(paths, settings, recursive=False, force=full,
                           label=f"sharepoint:{cfg.name}",
                           source_uris=source_uris, source_modified=source_mod,
                           vocab_name=cfg.vocab_name or None,
                           vocab_mode=cfg.vocab_mode or None,
                           vocab_version=cfg.vocab_version,
                           areas=(reg["business_areas"] if reg else cfg.areas) or None,
                           over_budget_policy=(reg["over_budget_policy"] if reg
                                               else cfg.over_budget_policy),
                           tags=reg["tags"] if reg else None,
                           source_id=reg["id"] if reg else None,
                           priority=(sources.REALTIME_PRIORITY
                                     if reg and reg["mode"] == "realtime" else 0)) if paths else {
        "job_id": None, "enqueued": 0, "duplicates": 0, "already_ingested": 0, "scanned": 0}

    conn.execute(
        "UPDATE pro_sharepoint_sources SET last_sync = now(), delta_token = %s, "
        "last_status = %s WHERE name = %s",
        (next_token or delta_token,
         f"ok: {fetched} downloaded, {result['enqueued']} enqueued", cfg.name),
    )
    db.audit(conn, "sharepoint_sync",
             {"source": cfg.name, "downloaded": fetched,
              "enqueued": result["enqueued"], "deleted": len(deleted)}, "sharepoint")
    conn.commit()
    return {"source": cfg.name, "downloaded": fetched, "deleted": len(deleted),
            **result}