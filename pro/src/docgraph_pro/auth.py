# SPDX-License-Identifier: AGPL-3.0-or-later
"""Role-based access control: users, sessions, permissions.

Roles: admin (everything incl. user management), ontologist (knowledge
decisions: fact reviews/corrections, aliases, vocabulary governance,
reference graphs, relink/re-ingest orchestration), data_engineer (pipeline
runs: ingest/enqueue/upload, queue retries, SharePoint sync, refine),
management (read-only + reports). All authenticated roles read; writes are
gated by permission. Passwords: PBKDF2-HMAC-SHA256 (stdlib, no native deps).
Sessions: server-side revocable tokens (pro_sessions) in an HttpOnly cookie.
Open dev mode (no users, no env password) is unchanged.
"""

import hashlib
import hmac
import secrets

ROLES = ("admin", "ontologist", "data_engineer", "management")
ROLE_PERMS = {
    "admin": {"admin", "knowledge", "pipeline"},
    "ontologist": {"knowledge"},
    "data_engineer": {"pipeline"},
    "management": set(),
}
SESSION_DAYS = 7
_PBKDF2_ROUNDS = 200_000


def can(role: str, perm: str) -> bool:
    return perm in ROLE_PERMS.get(role, set())


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _PBKDF2_ROUNDS)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hexdk = stored.split("$", 1)
    except (ValueError, AttributeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _PBKDF2_ROUNDS)
    return hmac.compare_digest(dk.hex(), hexdk)


def has_users(conn) -> bool:
    return conn.execute("SELECT 1 FROM pro_users LIMIT 1").fetchone() is not None


def bootstrap_admin(conn, password: str) -> bool:
    """First run with DOCGRAPH_PRO_DASHBOARD_PASSWORD set: create the admin
    account from it so the single-password setup migrates to RBAC seamlessly."""
    if not password or has_users(conn):
        return False
    create_user(conn, "admin", password, "admin", actor="bootstrap")
    return True


def create_user(conn, username: str, password: str, role: str, actor: str = "system") -> dict:
    from . import db

    if role not in ROLES:
        raise SystemExit(f"unknown role '{role}' (choose from {', '.join(ROLES)})")
    if not username or not password:
        raise SystemExit("username and password required")
    row = conn.execute(
        "INSERT INTO pro_users(username, password_hash, role) VALUES (%s,%s,%s) RETURNING id",
        (username, hash_password(password), role),
    ).fetchone()
    db.audit(conn, "user_create", {"username": username, "role": role}, actor)
    conn.commit()
    return {"id": row[0], "username": username, "role": role}


def authenticate(conn, username: str, password: str) -> dict | None:
    row = conn.execute(
        "SELECT username, password_hash, role, disabled FROM pro_users WHERE username = %s",
        (username,),
    ).fetchone()
    if not row or row[3] or not verify_password(password, row[1]):
        return None
    conn.execute("UPDATE pro_users SET last_login = now() WHERE username = %s", (username,))
    conn.commit()
    return {"username": row[0], "role": row[2]}


def create_session(conn, username: str) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO pro_sessions(token, username, expires_at) "
        "VALUES (%s,%s,now() + (%s || ' days')::interval)",
        (token, username, SESSION_DAYS),
    )
    conn.commit()
    return token


def session_user(conn, token: str | None) -> dict | None:
    if not token:
        return None
    row = conn.execute(
        "SELECT s.username, u.role, u.disabled FROM pro_sessions s "
        "JOIN pro_users u ON u.username = s.username "
        "WHERE s.token = %s AND s.expires_at > now()",
        (token,),
    ).fetchone()
    if not row or row[2]:
        return None
    return {"username": row[0], "role": row[1]}


def revoke_session(conn, token: str) -> None:
    conn.execute("DELETE FROM pro_sessions WHERE token = %s", (token,))
    conn.commit()


def revoke_user_sessions(conn, username: str) -> None:
    conn.execute("DELETE FROM pro_sessions WHERE username = %s", (username,))
    conn.commit()


def list_users(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT username, role, disabled, created_at, last_login FROM pro_users ORDER BY username"
    ).fetchall()
    return [{"username": u, "role": r, "disabled": d, "created_at": c.isoformat(),
             "last_login": ll.isoformat() if ll else None} for u, r, d, c, ll in rows]


def set_role(conn, username: str, role: str, actor: str = "admin") -> dict:
    from . import db

    if role not in ROLES:
        raise SystemExit(f"unknown role '{role}'")
    conn.execute("UPDATE pro_users SET role = %s WHERE username = %s", (role, username))
    revoke_user_sessions(conn, username)  # role change takes effect immediately
    db.audit(conn, "user_role", {"username": username, "role": role}, actor)
    conn.commit()
    return {"username": username, "role": role}


def set_disabled(conn, username: str, disabled: bool, actor: str = "admin") -> dict:
    from . import db

    conn.execute("UPDATE pro_users SET disabled = %s WHERE username = %s", (disabled, username))
    revoke_user_sessions(conn, username)
    db.audit(conn, "user_disable" if disabled else "user_enable", {"username": username}, actor)
    conn.commit()
    return {"username": username, "disabled": disabled}


def reset_password(conn, username: str, password: str, actor: str = "admin") -> dict:
    from . import db

    conn.execute("UPDATE pro_users SET password_hash = %s WHERE username = %s",
                 (hash_password(password), username))
    revoke_user_sessions(conn, username)
    db.audit(conn, "user_password_reset", {"username": username}, actor)
    conn.commit()
    return {"username": username, "password_reset": True}
