"""iotrace-api: serve the REST API and dashboard."""

from __future__ import annotations

import argparse
import logging

import uvicorn

from .main import create_app


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="iotrace-api", description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per scrape otherwise
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
