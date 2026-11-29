"""Thin Site and MCP adapters over the single PostgreSQL procurement core."""

from .service import BuyerAgent, Caller

__all__ = ["BuyerAgent", "Caller"]
