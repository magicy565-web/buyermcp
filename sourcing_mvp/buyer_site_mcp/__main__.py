"""python -m sourcing_mvp.buyer_site_mcp [--transport stdio|http]."""

import argparse
import asyncio
import logging


def main() -> None:
    parser = argparse.ArgumentParser(description="Dedicated Buyer Site MCP and authenticated JSON bridge")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address; default is loopback")
    parser.add_argument("--port", type=int, default=8020)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.transport == "stdio":
        from .server import run_stdio
        asyncio.run(run_stdio())
    else:
        import uvicorn
        uvicorn.run("sourcing_mvp.buyer_site_mcp.api:create_app", host=args.host, port=args.port, factory=True, access_log=False)


if __name__ == "__main__":
    main()
