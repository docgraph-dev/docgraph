from datetime import date

import pytest

from docgraph import store
from docgraph.models import ChunkExtraction, DocMeta, Entity, Relation


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB", tmp_path / "graph.db")
    c = store.connect()
    yield c
    c.close()


def _ingest(con, doc_id, title, eff, days, supersedes=()):
    meta = DocMeta(
        title=title, doc_type="policy", reference="HR-POL-014",
        effective_from=eff, supersedes=list(supersedes),
    )
    xs = [ChunkExtraction(
        entities=[Entity(name="Staff", type="Concept")],
        relations=[Relation(
            subject="Staff", predicate="entitled_to",
            object=f"{days} days annual leave",
            evidence=f"All permanent staff are entitled to {days} days of annual leave per leave year.",
        )],
    )]
    store.save_document(con, doc_id, f"sha-{doc_id}", f"{doc_id}.md", meta)
    store.save_facts(con, doc_id, meta, xs)
    con.commit()


def test_fact_valid_from_comes_from_metadata(con):
    _ingest(con, "doc:v1", "Annual Leave Policy 2025", date(2025, 4, 1), 25)
    rows = store.ask(con, "annual leave", as_of="2025-06-01")
    assert [r[2] for r in rows] == ["25 days annual leave"]
    assert rows[0][5] == "2025-04-01"


def test_supersession_answers_change_by_date(con):
    _ingest(con, "doc:v1", "Annual Leave Policy 2025", date(2025, 4, 1), 25)
    _ingest(con, "doc:v2", "Annual Leave Policy 2026", date(2026, 4, 1), 27,
            supersedes=["Annual Leave Policy 2025"])
    before = store.ask(con, "annual leave", as_of="2026-03-03")
    after = store.ask(con, "annual leave", as_of="2026-06-01")
    assert [r[2] for r in before] == ["25 days annual leave"]
    assert [r[2] for r in after] == ["27 days annual leave"]
    assert before[0][6] == "2026-04-01"


def test_known_at_excludes_facts_not_yet_recorded(con):
    _ingest(con, "doc:v1", "Annual Leave Policy 2025", date(2025, 4, 1), 25)
    _ingest(con, "doc:v2", "Annual Leave Policy 2026", date(2026, 4, 1), 27,
            supersedes=["Annual Leave Policy 2025"])
    con.execute("UPDATE facts SET recorded_at='2025-04-02T09:00:00+00:00' WHERE doc_id='doc:v1'")
    con.execute("UPDATE facts SET recorded_at='2026-04-02T09:00:00+00:00' WHERE doc_id='doc:v2'")
    con.commit()
    assert store.ask(con, "annual leave", as_of="2026-06-01",
                     known_at="2026-04-01T00:00:00+00:00") == []
    assert len(store.ask(con, "annual leave", as_of="2026-06-01",
                         known_at="2026-04-03T00:00:00+00:00")) == 1


def test_rejected_facts_are_invisible(con):
    _ingest(con, "doc:v1", "Annual Leave Policy 2025", date(2025, 4, 1), 25)
    con.execute("UPDATE facts SET status='rejected'")
    con.commit()
    assert store.ask(con, "annual leave") == []


def test_export_graphml(con, tmp_path):
    _ingest(con, "doc:v1", "Annual Leave Policy 2025", date(2025, 4, 1), 25)
    out = tmp_path / "g.graphml"
    store.export_graphml(con, str(out))
    assert out.exists() and out.stat().st_size > 0