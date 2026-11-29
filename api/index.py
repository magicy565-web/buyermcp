"""Vercel Python entry point. All routes are rewritten here (see vercel.json)."""
from sourcing_mcp.web.app import create_app

app = create_app()
