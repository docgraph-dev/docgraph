# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runtime configuration: model registry + live settings.

Models are registered (manually or discovered from an OpenAI-compatible
/v1/models endpoint) and selected per purpose (extraction, judge, big,
embedding). Settings live in pro_settings; workers and the dashboard resolve
them per batch/request through a short-TTL cache, so changes apply live
without restarts. Env vars remain the fallback when nothing is configured.
API keys are write-only: stored, never returned by the API (masked).
"""

import json
import os
import threading
import time
from dataclasses import replace

PURPOSES = ("extraction", "judge", "big", "embedding")

# settings keys manageable from the admin console (None = fall back to env)
CONFIG_KEYS = {
    "model.extraction": "model", "model.judge": "model",
    "model.big": "model", "model.embedding": "model",
    "pipeline.concurrency": "int", "pipeline.batch": "int",
    "pipeline.cascade_threshold": "float", "pipeline.big_threshold": "float",
    "verify.enabled": "bool", "verify.sample": "int",
    "verify.guard": "float", "verify.consensus": "bool",
    "flags.cascade": "bool", "flags.ml": "bool",
    "profiles.auto_apply": "bool", "profiles.min_sample": "int",
    "profiles.explore_enabled": "bool", "profiles.explore_budget": "int",
}

_CACHE = {"cfg": None, "at": 0.0}
_LOCK = threading.Lock()
TTL = 30.0


def _mask(key: str) -> str:
    if not key:
        return ""
    return "••••" + key[-4:] if len(key) > 4 else "••••"


# ---- model registry ----

def register_model(conn, label: str, base_url: str, model_id: str,
                   api_key: str = "", discovered: bool = False) -> dict:
    from . import db

    if not base_url or not model_id:
        raise SystemExit("base_url and model_id required")
    row = conn.execute(
        "INSERT INTO pro_models(label, base_url, api_key, model_id, discovered) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING id",
        (label or model_id, base_url.rstrip("/"), api_key, model_id, discovered),
    ).fetchone()
    db.audit(conn, "model_register", {"id": row[0], "model_id": model_id,
                                      "base_url": base_url, "discovered": discovered}, "admin")
    conn.commit()
    invalidate()
    return {"id": row[0], "label": label or model_id, "model_id": model_id}


def list_models(conn, include_disabled: bool = False) -> list[dict]:
    sql = ("SELECT id, label, base_url, api_key, model_id, discovered, enabled, created_at "
           "FROM pro_models ")
    if not include_disabled:
        sql += "WHERE enabled "
    sql += "ORDER BY label"
    return [{"id": i, "label": lb, "base_url": bu, "api_key_masked": _mask(k),
             "has_key": bool(k), "model_id": mi, "discovered": d, "enabled": en,
             "created_at": at.isoformat()}
            for i, lb, bu, k, mi, d, en, at in conn.execute(sql).fetchall()]


def set_model_enabled(conn, row_id: int, enabled: bool, actor: str = "admin") -> dict:
    from . import db

    conn.execute("UPDATE pro_models SET enabled = %s WHERE id = %s", (enabled, row_id))
    db.audit(conn, "model_enabled" if enabled else "model_disabled", {"id": row_id}, actor)
    conn.commit()
    invalidate()
    return {"id": row_id, "enabled": enabled}


def delete_model(conn, row_id: int, actor: str = "admin") -> dict:
    from . import db

    conn.execute("DELETE FROM pro_models WHERE id = %s", (row_id,))
    # clear any purpose selections pointing at it
    for key in ("model.extraction", "model.judge", "model.big", "model.embedding"):
        val = _get_setting(conn, key)
        if val is not None and str(val) == str(row_id):
            _set_setting(conn, key, None)
    db.audit(conn, "model_delete", {"id": row_id}, actor)
    conn.commit()
    invalidate()
    return {"id": row_id, "deleted": True}


def discover_models(conn, base_url: str, api_key: str = "") -> list[dict]:
    """List models served by an OpenAI-compatible endpoint and register them."""
    import httpx

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    r = httpx.get(base_url.rstrip("/") + "/models", headers=headers, timeout=20)
    r.raise_for_status()
    existing = {(m["base_url"], m["model_id"]) for m in list_models(conn, include_disabled=True)}
    registered = []
    for m in r.json().get("data", []):
        mid = m.get("id")
        if not mid or (base_url.rstrip("/"), mid) in existing:
            continue
        registered.append(register_model(conn, mid, base_url, mid, api_key, discovered=True))
    return registered


def _model_row(conn, selector) -> dict | None:
    """selector: registry row id (int/str) or a model_id string."""
    if selector is None:
        return None
    row = conn.execute(
        "SELECT id, base_url, api_key, model_id FROM pro_models WHERE id = %s AND enabled",
        (int(selector),),
    ).fetchone() if str(selector).isdigit() else None
    if row is None:
        row = conn.execute(
            "SELECT id, base_url, api_key, model_id FROM pro_models "
            "WHERE model_id = %s AND enabled ORDER BY id LIMIT 1", (str(selector),),
        ).fetchone()
    if row is None:
        return None
    return {"id": row[0], "base_url": row[1], "api_key": row[2], "model_id": row[3]}


# ---- settings ----

def _get_setting(conn, key: str):
    row = conn.execute(
        "SELECT value FROM pro_settings WHERE key = %s", ("rc:" + key,)
    ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        return row[0]


def _set_setting(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO pro_settings(key, value) VALUES (%s,%s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        ("rc:" + key, json.dumps(value)),
    )


def invalidate() -> None:
    with _LOCK:
        _CACHE["cfg"] = None
        _CACHE["at"] = 0.0


def get_config(conn, force: bool = False) -> dict:
    with _LOCK:
        if not force and _CACHE["cfg"] is not None and time.monotonic() - _CACHE["at"] < TTL:
            return _CACHE["cfg"]
    cfg = {k: _get_setting(conn, k) for k in CONFIG_KEYS}
    with _LOCK:
        _CACHE["cfg"] = cfg
        _CACHE["at"] = time.monotonic()
    return cfg


def _validate(key: str, value):
    kind = CONFIG_KEYS[key]
    if value is None:
        return None
    if kind == "model":
        return int(value)
    if kind == "int":
        v = int(value)
        if key == "pipeline.concurrency" and not 1 <= v <= 64:
            raise SystemExit("concurrency must be 1..64")
        if key == "pipeline.batch" and not 1 <= v <= 128:
            raise SystemExit("batch must be 1..128")
        if key == "verify.sample" and not 1 <= v <= 64:
            raise SystemExit("verify sample must be 1..64")
        if key == "profiles.min_sample" and not 2 <= v <= 1000:
            raise SystemExit("profiles min sample must be 2..1000")
        if key == "profiles.explore_budget" and not 0 <= v <= 10_000_000:
            raise SystemExit("explore budget must be 0..10000000 tokens/day")
        return v
    if kind == "float":
        v = float(value)
        if not 0.0 <= v <= 1.0:
            raise SystemExit(f"{key} must be 0..1")
        return v
    if kind == "bool":
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes", "on")
        return bool(value)
    return value


def set_config(conn, updates: dict, actor: str = "admin") -> dict:
    from . import db

    clean = {}
    for key, value in updates.items():
        if key not in CONFIG_KEYS:
            raise SystemExit(f"unknown config key '{key}'")
        clean[key] = _validate(key, value)
    for key, value in clean.items():
        if CONFIG_KEYS[key] == "model" and value is not None:
            if _model_row(conn, value) is None:
                raise SystemExit(f"model '{value}' not in registry (or disabled)")
        _set_setting(conn, key, value)
    db.audit(conn, "config_set", {"keys": clean}, actor)
    conn.commit()
    invalidate()
    return get_config(conn, force=True)


def effective_settings(settings, cfg: dict):
    """Overlay admin-console values onto the env/CLI-derived Settings."""
    overrides = {}
    if cfg.get("pipeline.concurrency") is not None:
        overrides["concurrency"] = cfg["pipeline.concurrency"]
    if cfg.get("pipeline.cascade_threshold") is not None:
        overrides["cascade_threshold"] = cfg["pipeline.cascade_threshold"]
    if cfg.get("pipeline.big_threshold") is not None:
        overrides["big_threshold"] = cfg["pipeline.big_threshold"]
    if cfg.get("verify.enabled") is not None:
        overrides["verify_on_ingest"] = cfg["verify.enabled"]
    if cfg.get("verify.sample") is not None:
        overrides["verify_sample"] = cfg["verify.sample"]
    if cfg.get("verify.guard") is not None:
        overrides["verify_guard"] = cfg["verify.guard"]
    if cfg.get("verify.consensus") is not None:
        overrides["verify_consensus"] = cfg["verify.consensus"]
    if cfg.get("flags.cascade") is not None:
        overrides["cascade"] = cfg["flags.cascade"]
    if cfg.get("flags.ml") is not None:
        overrides["cascade_ml"] = cfg["flags.ml"]
    return replace(settings, **overrides) if overrides else settings


def resolve_llm(conn, settings, purpose: str = "extraction", override=None):
    """(base_url, api_key, model_id) — precedence: per-run override > purpose
    selection > extraction selection (judge/big) > env fallback."""
    cfg = get_config(conn)
    sel = override
    if sel is None:
        sel = cfg.get("model." + purpose)
    if sel is None and purpose in ("judge", "big"):
        sel = cfg.get("model.extraction")
    if sel is not None:
        row = _model_row(conn, sel)
        if row:
            return row["base_url"], row["api_key"] or "EMPTY", row["model_id"]
    base = os.getenv("DOCGRAPH_BASE_URL", "http://localhost:11434/v1")
    key = os.getenv("DOCGRAPH_API_KEY", "EMPTY")
    if purpose == "big":
        model = settings.big_model or os.getenv("DOCGRAPH_MODEL", "qwen3:14b")
    elif purpose == "embedding":
        model = os.getenv("DOCGRAPH_PRO_EMBED_MODEL", "nomic-embed-text")
    else:
        model = os.getenv("DOCGRAPH_MODEL", "qwen3:14b")
    return base, key, model
