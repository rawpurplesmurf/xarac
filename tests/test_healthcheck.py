"""Unit tests for the container/CLI healthcheck probe (`xarac.healthcheck`)."""

from __future__ import annotations

import http.server
import json
import shutil
import ssl
import subprocess  # nosec B404
import threading
from pathlib import Path
from typing import Any

import pytest

from xarac.healthcheck import _build_loopback_ssl_context, _parse_port, main, run_healthcheck


def _start_test_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    ssl_ctx: ssl.SSLContext | None = None,
) -> tuple[http.server.ThreadingHTTPServer, int, threading.Thread]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    if ssl_ctx is not None:
        server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _make_handler(status: int = 200, body: dict[str, Any] | None = None) -> type[http.server.BaseHTTPRequestHandler]:
    payload = json.dumps({"status": "ok", "service": "xarac"} if body is None else body).encode("utf-8")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _Handler


def test_parse_port_validation() -> None:
    assert _parse_port("8081") == 8081
    assert _parse_port(9000) == 9000
    assert _parse_port("invalid", default=8080) == 8080
    assert _parse_port("0", default=8080) == 8080
    assert _parse_port("70000", default=8080) == 8080


def test_healthcheck_http_success_and_custom_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server, port, thread = _start_test_http_server(_make_handler())
    try:
        monkeypatch.setenv("WEB_PORT", str(port))
        monkeypatch.setenv("XARAC_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("XARAC_TLS_ENABLED", raising=False)
        ok, msg = run_healthcheck()
        assert ok is True
        assert f"http://127.0.0.1:{port}/healthz ok" in msg
        assert main() == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_healthcheck_non_200_and_bad_payload_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server503, port503, t1 = _start_test_http_server(_make_handler(status=503))
    server_bad, port_bad, t2 = _start_test_http_server(_make_handler(status=200, body={"status": "degraded"}))
    try:
        ok1, msg1 = run_healthcheck(port=port503, data_dir=str(tmp_path), scheme="http")
        assert ok1 is False
        assert "HTTP 503" in msg1

        ok2, msg2 = run_healthcheck(port=port_bad, data_dir=str(tmp_path), scheme="http")
        assert ok2 is False
        assert "unexpected payload" in msg2

        monkeypatch.setenv("WEB_PORT", str(port503))
        monkeypatch.setenv("XARAC_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("XARAC_HEALTHCHECK_SCHEME", "http")
        assert main() == 1
    finally:
        server503.shutdown()
        server503.server_close()
        t1.join(timeout=2)
        server_bad.shutdown()
        server_bad.server_close()
        t2.join(timeout=2)


def test_healthcheck_https_with_local_cert_and_sibling_ca(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    cert_file = cert_dir / "local.crt"
    key_file = cert_dir / "local.key"

    openssl = shutil.which("openssl")
    if not openssl:  # pragma: no cover
        pytest.skip("openssl binary not installed")

    subprocess.run(  # nosec B603
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    key_file.chmod(0o600)

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))

    server, port, thread = _start_test_http_server(_make_handler(), ssl_ctx=server_ctx)
    try:
        monkeypatch.setenv("XARAC_TLS_ENABLED", "true")
        monkeypatch.setenv("XARAC_TLS_CERTFILE", str(cert_file))
        monkeypatch.setenv("XARAC_TLS_KEYFILE", str(key_file))
        monkeypatch.delenv("XARAC_HEALTHCHECK_SCHEME", raising=False)

        ok, msg = run_healthcheck(port=port, data_dir=str(tmp_path))
        assert ok is True
        assert f"https://127.0.0.1:{port}/healthz ok" in msg

        # Also verify explicit scheme="https" mode
        ok_explicit, _ = run_healthcheck(port=port, data_dir=str(tmp_path), scheme="https")
        assert ok_explicit is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_build_loopback_ssl_context_ignores_invalid_ca_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_ca = tmp_path / "root_ca.crt"
    bad_ca.write_text("not a pem certificate", encoding="utf-8")
    cert_stub = tmp_path / "server.crt"
    cert_stub.write_text("also not a pem", encoding="utf-8")

    ctx = _build_loopback_ssl_context(certfile=str(cert_stub), cafile=str(tmp_path / "missing.crt"))
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert "WARNING: Failed to load CA file" in capsys.readouterr().err
