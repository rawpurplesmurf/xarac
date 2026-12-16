"""Container and CLI healthcheck probe supporting HTTP, Local HTTPS/TLS, and custom WEB_PORT."""

from __future__ import annotations

import json
import os
import ssl
import sys
from pathlib import Path
from typing import Any

import httpx

from xarac.tls_config import load_persisted_tls_settings, resolve_and_validate_tls

_SIBLING_CA_FILENAMES = ("root_ca.crt", "ca.crt", "ca.pem", "chain.pem")


def _parse_port(raw: str | int | None, default: int = 8080) -> int:
    try:
        port = int(str(raw if raw is not None else default).strip())
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def _build_loopback_ssl_context(certfile: str = "", cafile: str = "") -> ssl.SSLContext:
    """Create a strict TLS >= 1.2 SSLContext augmented with local cert/CA files for 127.0.0.1 probes."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    candidates: list[Path] = []
    for explicit in (cafile, os.environ.get("XARAC_HEALTHCHECK_CAFILE", ""), os.environ.get("SSL_CERT_FILE", "")):
        cleaned = str(explicit or "").strip()
        if cleaned:
            candidates.append(Path(cleaned))

    cleaned_cert = str(certfile or "").strip()
    if cleaned_cert:
        cert_path = Path(cleaned_cert)
        if cert_path.parent.is_dir():
            for name in _SIBLING_CA_FILENAMES:
                candidates.append(cert_path.parent / name)
        candidates.append(cert_path)

    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            ctx.load_verify_locations(cafile=str(resolved))
        except (ssl.SSLError, OSError) as exc:
            print(f"WARNING: Failed to load CA file {resolved}: {exc}", file=sys.stderr)
            continue
    return ctx


def _probe_once(
    *,
    scheme: str,
    host: str,
    port: int,
    timeout: float,
    certfile: str = "",
    cafile: str = "",
) -> tuple[bool, str]:
    url = f"{scheme}://{host}:{port}/healthz"
    try:
        verify: bool | ssl.SSLContext = (
            _build_loopback_ssl_context(certfile=certfile, cafile=cafile) if scheme == "https" else True
        )
        with httpx.Client(verify=verify, timeout=timeout, follow_redirects=False) as client:
            resp = client.get(url, headers={"Accept": "application/json"})
        body = resp.content[:4096]
        if resp.status_code != 200:
            return False, f"{url} returned HTTP {resp.status_code}"
        payload: Any = json.loads(body.decode("utf-8"))
        if isinstance(payload, dict) and payload.get("status") == "ok":
            return True, f"{url} ok"
        return False, f"{url} unexpected payload"
    except Exception as exc:
        return False, f"{url} failed: {exc}"


def run_healthcheck(
    *,
    port: int | None = None,
    data_dir: str | None = None,
    scheme: str | None = None,
    timeout: float = 3.0,
    cafile: str = "",
) -> tuple[bool, str]:
    """Probe local XarAC `/healthz` over HTTP or Local HTTPS according to active configuration."""
    resolved_port = _parse_port(port if port is not None else os.environ.get("WEB_PORT"), default=8080)
    resolved_data_dir = str(data_dir if data_dir is not None else os.environ.get("XARAC_DATA_DIR", "/data"))
    forced_scheme = str(scheme if scheme is not None else os.environ.get("XARAC_HEALTHCHECK_SCHEME", "auto")).strip().lower()

    certfile = ""
    if forced_scheme in ("http", "https"):
        schemes = [forced_scheme]
        if forced_scheme == "https":
            persisted = load_persisted_tls_settings(resolved_data_dir)
            certfile = str(persisted.get("tls_certfile") or "")
    else:
        persisted = load_persisted_tls_settings(resolved_data_dir)
        tls_active = False
        if persisted.get("tls_enabled"):
            validation = resolve_and_validate_tls(
                str(persisted.get("tls_certfile") or ""),
                str(persisted.get("tls_keyfile") or ""),
            )
            if validation["ok"]:
                tls_active = True
                certfile = validation["certfile"]
        schemes = ["https", "http"] if tls_active else ["http", "https"]

    last_msg = "healthcheck not executed"
    for candidate_scheme in schemes:
        ok, msg = _probe_once(
            scheme=candidate_scheme,
            host="127.0.0.1",
            port=resolved_port,
            timeout=timeout,
            certfile=certfile,
            cafile=cafile,
        )
        if ok:
            return True, msg
        last_msg = msg
    return False, last_msg


def main() -> int:
    ok, msg = run_healthcheck()
    if not ok:
        print(msg, file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
