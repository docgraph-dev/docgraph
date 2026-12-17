import hashlib
from pathlib import Path


def parse(path: str) -> tuple[str, str]:
    """Any file -> (markdown text, content hash)."""
    p = Path(path)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    if p.suffix.lower() in {".md", ".txt"}:
        return p.read_text(encoding="utf-8", errors="replace"), sha
    try:
        from docling.document_converter import DocumentConverter
    except ImportError as e:
        raise SystemExit("This format needs the pdf extra: uv add 'docgraph-kg[pdf]'") from e
    return DocumentConverter().convert(str(p)).document.export_to_markdown(), sha