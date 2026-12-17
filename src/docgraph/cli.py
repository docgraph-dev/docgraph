from typing import Optional

import typer
from rich import print

from . import extract, parse, plugins, store

app = typer.Typer(
    help="Any document in. Evidence-backed, version-aware knowledge graph out.",
    no_args_is_help=True,
)


@app.command()
def init():
    """Create a workspace with an ontology scaffold."""
    from pathlib import Path

    Path(".docgraph").mkdir(exist_ok=True)
    onto = Path(".docgraph/ontology.yaml")
    if not onto.exists():
        onto.write_text(
            "entity_types: [Person, Organisation, Policy, Requirement, Location]\n"
            "predicates: [requires, applies_to, issued_by, supersedes, references]\n",
            encoding="utf-8",
        )
    print("[green]Workspace ready.[/] Set DOCGRAPH_BASE_URL / DOCGRAPH_MODEL / DOCGRAPH_API_KEY.")


@app.command()
def ingest(path: str):
    """Parse a document, extract metadata + evidenced facts, load the graph."""
    md, sha = parse.parse(path)
    meta = extract.extract_meta(md)
    xs = extract.extract_facts(md, meta)
    con = store.connect()
    doc_id = f"doc:{sha[:12]}"
    store.save_document(con, doc_id, sha, path, meta)
    n = store.save_facts(con, doc_id, meta, xs)
    con.commit()
    print(f"[bold]{doc_id}[/] ({meta.doc_type}) {meta.title or path}: {n} facts")


@app.command()
def ask(
    term: str,
    as_of: Optional[str] = typer.Option(None, "--as-of", help="Valid-time date YYYY-MM-DD"),
    known_at: Optional[str] = typer.Option(None, "--known-at", help="Transaction-time cutoff"),
):
    """Query facts valid at a date, as known at a date."""
    rows = store.ask(store.connect(), term, as_of, known_at)
    for s, p, o, ev, doc, vf, vt in rows:
        print(f"{s} â€”{p}â†’ {o}  [{doc}, valid {vf or 'â€¦'}â†’{vt or 'â€¦'}]")
        print(f"    evidence: {ev[:120]}")
    print(f"{len(rows)} fact(s)")


@app.command()
def export(out: str = "graph.graphml"):
    """Export to GraphML (open in Gephi/yEd)."""
    store.export_graphml(store.connect(), out)
    print(f"Wrote {out}")


@app.command()
def serve(db: Optional[str] = typer.Option(None, "--db", help="Path to graph.db")):
    """Serve the graph to AI agents over MCP (stdio)."""
    try:
        from .serve import build_server
    except ImportError:
        raise SystemExit("MCP needs the serve extra: uv add 'docgraph-kg[serve]'")
    build_server(db).run()


plugins.load(app)