import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

DB = Path(".docgraph/graph.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, sha256 TEXT, path TEXT, title TEXT,
    doc_type TEXT, meta_json TEXT, ingested_at TEXT
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    doc_id TEXT REFERENCES documents(id),
    subject TEXT, predicate TEXT, object TEXT, evidence TEXT,
    valid_from TEXT, valid_to TEXT,
    recorded_at TEXT NOT NULL,
    status TEXT DEFAULT 'candidate',
    supersedes INTEGER REFERENCES facts(id)
);
CREATE INDEX IF NOT EXISTS idx_facts_lookup ON facts(subject, predicate, object);
"""


def connect() -> sqlite3.Connection:
    DB.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    return con


def save_document(con, doc_id, sha, path, meta):
    con.execute(
        "INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?,?)",
        (doc_id, sha, str(path), meta.title, meta.doc_type,
         meta.model_dump_json(), datetime.now(timezone.utc).isoformat()),
    )


def save_facts(con, doc_id, meta, extractions) -> int:
    now = datetime.now(timezone.utc).isoformat()
    vf = meta.effective_from.isoformat() if meta.effective_from else None
    n = 0
    for x in extractions:
        for r in x.relations:
            con.execute(
                "INSERT INTO facts(doc_id,subject,predicate,object,evidence,"
                "valid_from,recorded_at) VALUES (?,?,?,?,?,?,?)",
                (doc_id, r.subject, r.predicate, r.object, r.evidence, vf, now),
            )
            n += 1
    # v0 supersession: close open facts on documents this one replaces
    close = vf or date.today().isoformat()
    for ref in meta.supersedes:
        for (old_id,) in con.execute(
            "SELECT id FROM documents WHERE id != ? AND (title LIKE ? OR meta_json LIKE ?)",
            (doc_id, f"%{ref}%", f"%{ref}%"),
        ).fetchall():
            con.execute(
                "UPDATE facts SET valid_to=?, status='superseded' "
                "WHERE doc_id=? AND valid_to IS NULL",
                (close, old_id),
            )
    return n


def ask(con, term, as_of=None, known_at=None):
    as_of = as_of or date.today().isoformat()
    known_at = known_at or datetime.now(timezone.utc).isoformat()
    like = f"%{term}%"
    return con.execute(
        """
        SELECT subject, predicate, object, evidence, doc_id, valid_from, valid_to
        FROM facts
        WHERE (subject LIKE ? OR object LIKE ?)
          AND status != 'rejected'
          AND (valid_from IS NULL OR valid_from <= ?)
          AND (valid_to   IS NULL OR valid_to   >  ?)
          AND recorded_at <= ?
        ORDER BY subject, predicate""",
        (like, like, as_of, as_of, known_at),
    ).fetchall()


def export_graphml(con, out="graph.graphml"):
    import networkx as nx

    g = nx.MultiDiGraph()
    for doc_id, title, doc_type in con.execute("SELECT id, title, doc_type FROM documents"):
        g.add_node(doc_id, kind="Document", title=title or "", doc_type=doc_type or "")
    for s, p, o, ev, doc_id in con.execute(
        "SELECT subject,predicate,object,evidence,doc_id FROM facts WHERE status != 'rejected'"
    ):
        g.add_edge(s, o, predicate=p, evidence=ev or "", source=doc_id)
    nx.write_graphml(g, out)