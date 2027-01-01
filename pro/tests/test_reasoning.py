# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reasoning (link prediction + validation), graph cache, graph-aware retrieval,
semantic resolution, and evidence provenance."""

from docgraph_pro import reasoning, resolve, search

from conftest import requires_pg

pytestmark = requires_pg


def _fact(conn, doc_id, s, p, o, conf=0.7, status="candidate"):
    conn.execute(
        "INSERT INTO pro_documents(id, sha256, title) VALUES (%s,%s,'T') "
        "ON CONFLICT (id) DO NOTHING", (doc_id, "sha-" + doc_id)
    )
    return conn.execute(
        "INSERT INTO pro_facts(doc_id, subject, predicate, object, evidence, status, confidence) "
        "VALUES (%s,%s,%s,%s,'ev',%s,%s) RETURNING id",
        (doc_id, s, p, o, status, conf),
    ).fetchone()[0]


def test_infer_transitive_symmetric_inverse(conn):
    _fact(conn, "d1", "A", "part_of", "B")
    _fact(conn, "d1", "B", "part_of", "C")
    _fact(conn, "d1", "X", "associated_with", "Y")
    conn.commit()
    new = reasoning.infer_relations(conn)
    triples = {(r["subject"], r["predicate"], r["object"]) for r in new}
    assert ("A", "part_of", "C") in triples          # transitive
    assert ("Y", "associated_with", "X") in triples  # symmetric
    assert ("B", "has_part", "A") in triples         # inverse
    rules = {r["predicate"]: r["rule"] for r in new}
    assert rules["has_part"] == "inverse"
    # idempotent: re-running derives nothing new
    assert reasoning.infer_relations(conn) == []
    listed = reasoning.inferred_list(conn)
    assert listed and all(r["support_facts"] for r in listed)


def test_inferred_not_duplicated_as_extracted(conn):
    _fact(conn, "d1", "A", "part_of", "B")
    _fact(conn, "d1", "B", "part_of", "C")
    _fact(conn, "d1", "A", "part_of", "C")  # already extracted
    conn.commit()
    new = reasoning.infer_relations(conn)
    assert ("A", "part_of", "C") not in {(r["subject"], r["predicate"], r["object"]) for r in new}


def test_validate_flags_ill_typed(conn):
    conn.execute("INSERT INTO pro_entities(canonical, type) VALUES ('Aspirin','Treatment')")
    conn.execute("INSERT INTO pro_entities(canonical, type) VALUES ('Paris','Location')")
    fid = _fact(conn, "d1", "Aspirin", "treats", "Paris")
    conn.commit()
    suspects = reasoning.validate_triples(conn)
    hit = next(s for s in suspects if s["fact_id"] == fid)
    assert any("object type Location" in i for i in hit["issues"])


def test_graph_cache_reuses_and_invalidates(conn):
    from docgraph_pro import analytics

    _fact(conn, "d1", "Staff", "references", "Leave Policy")
    conn.commit()
    g1 = analytics.build_graph(conn)
    g2 = analytics.build_graph(conn)
    assert g1 is g2  # cached, same signature
    _fact(conn, "d2", "Staff", "references", "Other Policy")
    conn.commit()
    g3 = analytics.build_graph(conn)
    assert g3 is not g1  # signature changed -> rebuilt
    assert "Other Policy" in g3.nodes


def test_search_facets(conn, settings, embedder):
    _fact(conn, "d1", "Staff", "entitled_to", "25 days", conf=0.9)
    _fact(conn, "d1", "Staff", "references", "Leave Policy", conf=0.4)
    conn.commit()
    hits = search.text_search(conn, "Staff", None, None, 10, predicate="entitled_to")
    assert hits and all(h.predicate == "entitled_to" for h in hits)
    hi = search.text_search(conn, "Staff", None, None, 10, min_confidence=0.8)
    assert hi and all(h.confidence >= 0.8 for h in hi)


def test_search_graph_returns_subgraph(conn, settings, embedder):
    _fact(conn, "d1", "Staff", "entitled_to", "Leave Entitlement")
    _fact(conn, "d1", "Leave Entitlement", "approved_by", "Manager")
    conn.commit()
    res = search.search_graph(conn, "Staff leave", settings, embedder, limit=5, hops=1)
    assert res["seeds"]
    assert "Manager" in res["entities"]  # expanded one hop from the seed
    assert res["related"]


class _SameEmbedder:
    model = "same-test"
    dim = 8

    def embed(self, texts):
        return [[1.0] * 8 for _ in texts]


def test_semantic_aliases_proposes_review(conn, settings):
    conn.execute("INSERT INTO pro_entities(canonical, type) VALUES ('Heart Attack','Disease')")
    conn.execute("INSERT INTO pro_entities(canonical, type) VALUES ('Myocardial Infarction','Disease')")
    conn.commit()
    proposed = resolve.semantic_aliases(conn, _SameEmbedder(), settings, threshold=0.9)
    assert proposed  # identical vectors -> cosine 1.0
    pending = resolve.pending_aliases(conn)
    assert pending  # review alias created, not auto-merged


def test_graph_view_ego_and_global(conn):
    from docgraph_pro import analytics

    _fact(conn, "d1", "Staff", "references", "Leave Policy")
    _fact(conn, "d1", "Leave Policy", "issued_by", "HR")
    conn.commit()
    gv = analytics.graph_view(conn, entity="Staff", hops=2)
    ids = {n["id"] for n in gv["nodes"]}
    assert {"Staff", "Leave Policy", "HR"} <= ids
    assert gv["center"] == "Staff" and gv["edges"]
    assert all("type" in n and "degree" in n for n in gv["nodes"])
    glob = analytics.graph_view(conn, limit=10)
    assert glob["nodes"] and glob["center"] is None


def test_provenance_stored_on_ingest(conn, settings, embedder, fake_llm, tmp_path):
    from docgraph_pro.pipeline import ingest_paths

    p = tmp_path / "policy.md"
    p.write_text(
        "# Annual Leave\n\nAll permanent staff are entitled to 25 days of annual leave per leave year.\n",
        encoding="utf-8",
    )
    reports = ingest_paths([str(p)], settings, embedder=embedder, llm=fake_llm)
    doc_id = reports[0].doc_id
    row = conn.execute(
        "SELECT evidence_offset, section FROM pro_facts WHERE doc_id=%s LIMIT 1", (doc_id,)
    ).fetchone()
    assert row[0] is not None and row[0] > 0
    assert row[1] == "Annual Leave"
