# SPDX-License-Identifier: AGPL-3.0-or-later
"""Controlled vocabularies + reference graphs: loaders, versioning, linking,
closed mode, ontology merge, and the separate reference layer.

Integration tests use the isolated test store (DOCGRAPH_PRO_TEST_DSN ->
docgraph_test, never the live fleet database).
"""

import pytest

from docgraph_pro import reference, vocab
from docgraph_pro.ontology import Ontology
from docgraph_pro.pipeline import ingest_paths

from conftest import requires_pg

try:
    import rdflib  # noqa: F401
    RDFLIB = True
except ImportError:
    RDFLIB = False
try:
    import openpyxl  # noqa: F401
    OPENPYXL = True
except ImportError:
    OPENPYXL = False

pytestmark = requires_pg

POLICY = ("Title: Leave Policy\nEffective from: 2025-04-01\n"
          "All permanent staff are entitled to 25 days of annual leave per leave year.\n")


@pytest.fixture
def policy(tmp_path):
    p = tmp_path / "policy.md"
    p.write_text(POLICY, encoding="utf-8")
    return p


@pytest.fixture
def csv_vocab(tmp_path):
    p = tmp_path / "hr.csv"
    p.write_text(
        "term,aliases,type,broader,definition\n"
        "Employees,staff|permanent staff|workers,Person,,All company employees\n"
        "Annual Leave,annual leave|holiday,Concept,,Paid time off\n",
        encoding="utf-8",
    )
    return p


def test_csv_load_and_versioning(conn, csv_vocab):
    r1 = vocab.load_vocabulary(conn, csv_vocab, name="hr")
    assert r1["version"] == 1 and r1["terms"] == 2
    r2 = vocab.load_vocabulary(conn, csv_vocab, name="hr")
    assert r2["version"] == 2
    rows = conn.execute(
        "SELECT version, status, superseded_by FROM pro_vocabularies ORDER BY version"
    ).fetchall()
    assert rows[0][1] == "superseded" and rows[0][2] == r2["id"]
    assert rows[1][1] == "active"
    # old version's terms remain queryable (append-only)
    assert conn.execute(
        "SELECT count(*) FROM pro_vocab_terms WHERE vocab_id = %s", (r1["id"],)
    ).fetchone()[0] == 2
    active = vocab.active_by_name(conn, "hr")
    assert active["version"] == 2


@pytest.mark.skipif(not RDFLIB, reason="rdflib not installed ([vocab] extra)")
def test_skos_load(conn, tmp_path):
    ttl = tmp_path / "taxonomy.ttl"
    ttl.write_text(
        "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .\n"
        "@prefix ex: <http://example.org/> .\n"
        "ex:animals a skos:Concept ; skos:prefLabel \"Animals\" .\n"
        "ex:dogs a skos:Concept ; skos:prefLabel \"Dogs\" ;\n"
        "  skos:altLabel \"Canines\" ; skos:broader ex:animals ;\n"
        "  skos:definition \"Domestic canines\" .\n",
        encoding="utf-8",
    )
    r = vocab.load_vocabulary(conn, ttl, name="animals")
    assert r["terms"] == 2
    rows = vocab.search_terms(conn, "animals", "Dogs")
    assert rows[0]["broader"] == "Animals"
    assert "Canines" in rows[0]["aliases"]
    assert rows[0]["definition"] == "Domestic canines"


@pytest.mark.skipif(not OPENPYXL, reason="openpyxl not installed ([vocab] extra)")
def test_xlsx_load(conn, tmp_path):
    from openpyxl import Workbook

    p = tmp_path / "terms.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["term", "aliases", "type"])
    ws.append(["Aspirin", "ASA|acetylsalicylic acid", "Drug"])
    wb.save(p)
    r = vocab.load_vocabulary(conn, p, name="drugs")
    assert r["terms"] == 1
    canonical, ty, matched, via = vocab.link_term(conn, r["id"], "ASA")
    assert matched and canonical == "Aspirin" and ty == "Drug" and via == "exact"


def test_predicate_sheet_merges_ontology(conn, tmp_path):
    p = tmp_path / "preds.csv"
    p.write_text(
        "name,aliases,subject_type,object_type,transitive,symmetric,inverse\n"
        "contraindicated_for,contraindicated for,Drug,Disease,false,false,\n"
        "broader_than,,Concept,Concept,true,false,narrower_than\n",
        encoding="utf-8",
    )
    vocab.load_vocabulary(conn, p, name="medpreds")
    ont = vocab.merge_ontology(conn, Ontology.load())
    assert "contraindicated_for" in ont.predicates
    assert ont.pred_types["contraindicated_for"] == ("Drug", "Disease")
    assert ont.normalize_predicate("contraindicated for") == "contraindicated_for"
    assert "broader_than" in ont.transitive
    assert ont.inverse["broader_than"] == "narrower_than"
    schema = ont.chunk_schema()
    rel_model = schema.model_fields["relations"].annotation.__args__[0]
    assert "contraindicated_for" in str(rel_model.model_fields["predicate"].annotation)


def test_linking_canonicalizes_and_types(conn, settings, policy, embedder, fake_llm, csv_vocab):
    vocab.load_vocabulary(conn, csv_vocab, name="hr")
    reports = ingest_paths([str(policy)], settings, embedder=embedder, vocab_name="hr")
    assert reports[0].status == "ingested" and reports[0].facts == 1
    row = conn.execute(
        "SELECT subject, object FROM pro_facts WHERE doc_id = %s", (reports[0].doc_id,)
    ).fetchone()
    # fake_llm extracts subject 'Staff' -> vocabulary alias -> preferred 'Employees'
    assert row[0] == "Employees"
    etype = conn.execute(
        "SELECT type FROM pro_entities WHERE canonical = 'Employees'"
    ).fetchone()[0]
    assert etype == "Person"
    doc = conn.execute(
        "SELECT vocab_name, vocab_mode FROM pro_documents WHERE id = %s",
        (reports[0].doc_id,),
    ).fetchone()
    assert doc[0] == "hr"


def test_closed_mode_drops_out_of_vocab(conn, settings, policy, embedder, fake_llm, tmp_path):
    p = tmp_path / "窄.csv"
    p.write_text("term,aliases,type\nAnnual Leave,annual leave,Concept\n", encoding="utf-8")
    vocab.load_vocabulary(conn, p, name="narrow")
    reports = ingest_paths([str(policy)], settings, embedder=embedder,
                           vocab_name="narrow", vocab_mode="closed")
    # subject 'Staff' is out-of-vocabulary -> relation dropped in closed mode
    assert reports[0].status == "ingested" and reports[0].facts == 0


def test_reference_graph_formats_and_isolation(conn, settings, policy, embedder, fake_llm, tmp_path):
    csv_g = tmp_path / "ref.csv"
    csv_g.write_text(
        "subject,predicate,object,subject_type,object_type\n"
        "Employees,entitled_to,Annual Leave,Person,Concept\n"
        "Annual Leave,part_of,Leave Policy,Concept,Policy\n",
        encoding="utf-8",
    )
    r = reference.load_reference_graph(conn, csv_g, name="hrgraph")
    assert r["triples"] == 2
    # GraphML round-trip
    gml = tmp_path / "ref.graphml"
    gml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">\n'
        '<key id="d0" for="edge" attr.name="predicate" attr.type="string"/>\n'
        '<graph edgedefault="directed">\n'
        '<node id="A"/><node id="B"/>\n'
        '<edge source="A" target="B"><data key="d0">related_to</data></edge>\n'
        '</graph></graphml>\n',
        encoding="utf-8",
    )
    r2 = reference.load_reference_graph(conn, gml, name="gmlgraph")
    assert r2["triples"] == 1
    # JSON nodes/edges
    js = tmp_path / "ref.json"
    js.write_text('{"nodes":[{"id":"X","type":"Concept"},{"id":"Y"}],'
                  '"edges":[{"source":"X","target":"Y","predicate":"links"}]}',
                  encoding="utf-8")
    r3 = reference.load_reference_graph(conn, js, name="jsgraph")
    assert r3["triples"] == 1
    # Turtle (requires the [vocab] extra's rdflib)
    if RDFLIB:
        ttl = tmp_path / "ref.ttl"
        ttl.write_text(
            "@prefix ex: <http://example.org/> .\n"
            "ex:A ex:related ex:B .\n", encoding="utf-8")
        r4 = reference.load_reference_graph(conn, ttl, name="ttlgraph")
        assert r4["triples"] == 1

    # isolation: reference triples never appear in extracted-fact search
    ingest_paths([str(policy)], settings, embedder=embedder)
    from docgraph_pro import search
    hits = search.search(conn, "Annual Leave", settings, embedder, mode="text")
    assert all(h.doc_id != "reference" for h in hits)
    assert conn.execute("SELECT count(*) FROM pro_facts").fetchone()[0] >= 1
    # neighborhood query works on the reference layer
    nb = reference.entity_neighborhood(conn, "hrgraph", "Annual Leave")
    assert len(nb) == 2
    # versioning
    r5 = reference.load_reference_graph(conn, csv_g, name="hrgraph")
    assert r5["version"] == 2
    assert reference.search_triples(conn, "hrgraph", "Employees")


def test_vocab_api(conn, settings, csv_vocab, monkeypatch):
    from fastapi.testclient import TestClient

    from conftest import FakeEmbedder
    from docgraph_pro import api

    monkeypatch.setattr(api, "get_embedder", lambda s, c=None: FakeEmbedder())
    with TestClient(api.create_app(settings)) as client:
        with open(csv_vocab, "rb") as f:
            r = client.post("/vocabularies", files={"file": ("hr.csv", f, "text/csv")},
                            data={"name": "hr", "mode": "open"})
        assert r.status_code == 200 and r.json()["terms"] == 2
        assert client.get("/vocabularies").json()[0]["name"] == "hr"
        terms = client.get("/vocabularies/hr/terms?q=aspirin").json()
        assert terms == []
        terms = client.get("/vocabularies/hr/terms?q=Employees").json()
        assert terms[0]["term"] == "Employees"
        assert client.get("/vocabularies/nope/terms").status_code == 404
