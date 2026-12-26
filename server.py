"""CLI entrypoint for running the Quak Search HTTP server."""

from __future__ import annotations

import argparse

import uvicorn

from quak_search.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Quak Search (agent-search/1) HTTP server.")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Port to listen on (default: 8787)")
    args = parser.parse_args()

    app = create_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
