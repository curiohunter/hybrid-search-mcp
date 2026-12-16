"""Hybrid Search MCP Server — BM25 + Vector search with cross-language support."""

# Single version source = the installed distribution metadata (which
# comes from pyproject). A hardcoded constant here once shipped "0.1.0"
# into generated files regardless of release (2026-07-27, F10 residual);
# reading metadata keeps every consumer on the real installed version.
try:
    from importlib.metadata import version as _dist_version

    __version__ = _dist_version("memory-layer-mcp")
except Exception:  # source checkout without an installed dist
    __version__ = "0.0.0+source"
