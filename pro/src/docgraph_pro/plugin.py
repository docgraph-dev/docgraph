# SPDX-License-Identifier: AGPL-3.0-or-later
"""Core plugin entry point: mounts the Pro CLI as `docgraph pro`.

Core never hard-imports this package; it discovers it through the
`docgraph.plugins` entry-point group (see docgraph.plugins.load).
"""


def register(app):
    from .cli import app as pro_app

    app.add_typer(
        pro_app,
        name="pro",
        help="Pro: Postgres + pgvector, hybrid search, governance, analytics, API.",
    )
