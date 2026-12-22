"""Fast unit tests — no database, no network."""

import pytest

from docgraph_pro.confidence import score_relation
from docgraph_pro.config import Settings
from docgraph_pro.embeddings import text_sha
from docgraph_pro.pipeline import collect_paths
from docgraph_pro.resolve import norm_name
from docgraph_pro.search import rrf_fuse


def test_norm_name_casefold_punct_ws():
    assert norm_name("  Human   Resources!! ") == "human resources"
    assert norm_name("HR-POL-014") == "hr pol 014"
    assert norm_name("CAFÉ") == "café"


def test_rrf_fuse_orders_by_combined_rank():
    scores = rrf_fuse([[1, 2, 3], [3, 4, 1]], k=60)
    assert scores[1] == pytest.approx(1 / 61 + 1 / 63)
    assert scores[3] == pytest.approx(1 / 63 + 1 / 61)
    assert scores[1] == scores[3]
    assert scores[2] == pytest.approx(1 / 62)
    assert scores[4] == pytest.approx(1 / 62)


def test_rrf_empty():
    assert rrf_fuse([]) == {}
    assert rrf_fuse([[], []]) == {}


def test_text_sha_stable_and_distinct():
    assert text_sha("abc") == text_sha("abc")
    assert text_sha("abc") != text_sha("abd")
    assert len(text_sha("abc")) == 64


def test_confidence_bounds_and_signals():
    base = score_relation("Staff", "entitled_to", "25 days", "short")
    assert 0.0 <= base <= 1.0
    rich = score_relation(
        "Staff", "entitled_to", "25 days annual leave",
        "All permanent staff are entitled to 25 days of annual leave per leave year.",
        known_predicates=frozenset({"entitled_to"}),
        subject_known=True,
        has_valid_from=True,
    )
    assert rich > base
    assert rich <= 1.0


def test_collect_paths_rejects_unknown_suffix(tmp_path):
    f = tmp_path / "x.exe"
    f.write_bytes(b"nope")
    with pytest.raises(SystemExit):
        collect_paths([str(f)], recursive=False)


def test_collect_paths_recursive(tmp_path):
    (tmp_path / "a.md").write_text("a", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("b", encoding="utf-8")
    (sub / "c.exe").write_bytes(b"x")
    found = collect_paths([str(tmp_path)], recursive=True)
    assert {p.name for p in found} == {"a.md", "b.txt"}


def test_collect_paths_dir_requires_recursive(tmp_path):
    with pytest.raises(SystemExit):
        collect_paths([str(tmp_path)], recursive=False)


def test_settings_env(monkeypatch):
    monkeypatch.setenv("DOCGRAPH_PRO_DSN", "postgresql://x/y")
    monkeypatch.setenv("DOCGRAPH_PRO_CONCURRENCY", "3")
    monkeypatch.setenv("DOCGRAPH_PRO_EMBED_PROVIDER", "endpoint")
    s = Settings.from_env()
    assert s.dsn == "postgresql://x/y"
    assert s.concurrency == 3
    assert s.embed_provider == "endpoint"
