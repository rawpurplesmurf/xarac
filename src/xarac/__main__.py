"""CLI entrypoint for running the XarAC FastAPI server."""

from __future__ import annotations

import argparse
import logging
import os
import tempfile

import uvicorn

from xarac.tls_config import build_uvicorn_tls_kwargs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="XarAC Linux Web Amateur Radio Console")
    parser.add_argument("--host", default=os.environ.get("WEB_HOST", "127.0.0.1"), help="Bind host")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WEB_PORT", "8080")), help="Bind port")
    parser.add_argument("--ssl-certfile", default=None, help="Path to local TLS certificate file (PEM / .crt)")
    parser.add_argument("--ssl-keyfile", default=None, help="Path to local TLS private key file (PEM / .key)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")
    default_data_dir = os.path.join(tempfile.gettempdir(), "xarac-data")
    data_dir = os.environ.get("XARAC_DATA_DIR", default_data_dir)
    tls_kwargs = build_uvicorn_tls_kwargs(
        data_dir=data_dir,
        cli_certfile=args.ssl_certfile,
        cli_keyfile=args.ssl_keyfile,
    )
    uvicorn.run("xarac.main:app", host=args.host, port=args.port, log_level="info", **tls_kwargs)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
