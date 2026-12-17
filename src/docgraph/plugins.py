from importlib.metadata import entry_points


def load(app):
    """docgraph-pro registers extra commands here; core never hard-imports it."""
    for ep in entry_points(group="docgraph.plugins"):
        try:
            ep.load()(app)
        except Exception as e:
            import warnings

            warnings.warn(f"plugin {ep.name} failed: {e}")