"""Local listener: terminate public HTTPS at an operator-managed reverse proxy."""

import os

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "sourcing_mvp.merchant_adapter:configured_app", factory=True,
        access_log=False,
        host=os.environ.get("MERCHANT_BIND_HOST", "127.0.0.1"),
        port=int(os.environ.get("MERCHANT_BIND_PORT", "8081")),
    )
