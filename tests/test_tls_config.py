"""Unit tests for local HTTPS / TLS certificate resolution, validation, API, and CLI boot."""

from __future__ import annotations

import os
import shutil
import ssl
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from xarac import __main__ as cli_main
from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.main import app, engine
from xarac.tls_config import (
    ACTIVE_TLS_STATE,
    build_uvicorn_tls_kwargs,
    is_tls_restart_required,
    load_persisted_tls_settings,
    resolve_and_validate_tls,
    set_active_tls_state,
    validate_key_permissions,
)


def _create_ephemeral_cert_pair(tmp_path: Path, stem: str = "testcert") -> tuple[Path, Path]:
    cert_path = tmp_path / f"{stem}.crt"
    key_path = tmp_path / f"{stem}.key"
    openssl = shutil.which("openssl")
    if openssl:
        subprocess.run(  # nosec B603
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=localhost",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:  # pragma: no cover
        cert_path.write_text("DUMMY CERT", encoding="utf-8")
        key_path.write_text("DUMMY KEY", encoding="utf-8")
    os.chmod(key_path, 0o600)
    return cert_path, key_path


def test_resolve_and_validate_tls_errors_and_permissions(tmp_path: Path) -> None:
    set_active_tls_state(False)

    # Empty cert path & null byte guards
    assert resolve_and_validate_tls("")["ok"] is False
    assert "null bytes" in resolve_and_validate_tls("/tmp/bad\x00.crt")["error"]
    assert "not found" in resolve_and_validate_tls(str(tmp_path / "missing.crt"))["error"]

    cert_file = tmp_path / "host.crt"
    key_file = tmp_path / "host.key"
    cert_file.write_text("CERT", encoding="utf-8")
    key_file.write_text("KEY", encoding="utf-8")

    # Missing explicit key file
    res_missing_key = resolve_and_validate_tls(str(cert_file), str(tmp_path / "nope.key"))
    assert res_missing_key["ok"] is False
    assert "private key file not found" in res_missing_key["error"]

    # Overly permissive private key rejected on POSIX
    os.chmod(key_file, 0o644)
    assert validate_key_permissions(key_file) is False
    res_perm = resolve_and_validate_tls(str(cert_file), str(key_file))
    assert res_perm["ok"] is False
    assert "overly permissive" in res_perm["error"]

    # Sibling .key auto-detection with strict 0600 permissions + mocked load_cert_chain
    os.chmod(key_file, 0o600)
    assert validate_key_permissions(key_file) is True
    with patch.object(ssl.SSLContext, "load_cert_chain", return_value=None) as mock_load:
        res_auto = resolve_and_validate_tls(str(cert_file), "")
        assert res_auto["ok"] is True
        assert res_auto["auto_key"] is True
        assert res_auto["certfile"] == str(cert_file.resolve())
        assert res_auto["keyfile"] == str(key_file.resolve())
        mock_load.assert_called_once()

    # Invalid PEM triggers clean error from load_cert_chain
    res_bad_pem = resolve_and_validate_tls(str(cert_file), str(key_file))
    assert res_bad_pem["ok"] is False
    assert "Failed to load TLS certificate/key pair" in res_bad_pem["error"]


def test_resolve_and_validate_real_ephemeral_cert_and_restart_detection(tmp_path: Path) -> None:
    if not shutil.which("openssl"):  # pragma: no cover
        pytest.skip("openssl CLI not available")

    cert_path, key_path = _create_ephemeral_cert_pair(tmp_path, "shack")
    res = resolve_and_validate_tls(str(cert_path), "")
    assert res["ok"] is True
    assert res["auto_key"] is True
    assert res["certfile"] == str(cert_path.resolve())
    assert res["keyfile"] == str(key_path.resolve())

    # Combined PEM support when no sibling .key exists
    combined = tmp_path / "combined.pem"
    combined.write_text(cert_path.read_text() + "\n" + key_path.read_text(), encoding="utf-8")
    os.chmod(combined, 0o600)
    res_combined = resolve_and_validate_tls(str(combined), "")
    assert res_combined["ok"] is True
    assert res_combined["keyfile"] == ""

    # Restart detection reflects active vs configured TLS state
    set_active_tls_state(False)
    assert is_tls_restart_required(False, "", "") is False
    assert is_tls_restart_required(True, str(cert_path), str(key_path)) is True

    set_active_tls_state(True, certfile=str(cert_path.resolve()), keyfile=str(key_path.resolve()))
    assert is_tls_restart_required(True, str(cert_path), "") is False
    assert is_tls_restart_required(True, str(combined), "") is True
    assert is_tls_restart_required(False, str(cert_path), str(key_path)) is True
    set_active_tls_state(False)


def test_load_persisted_tls_and_uvicorn_kwargs_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XARAC_TLS_ENABLED", raising=False)
    monkeypatch.delenv("XARAC_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("XARAC_TLS_KEYFILE", raising=False)

    # Defaults when no DB exists yet
    assert load_persisted_tls_settings(str(tmp_path)) == {
        "tls_enabled": False,
        "tls_certfile": "",
        "tls_keyfile": "",
    }
    assert build_uvicorn_tls_kwargs(data_dir=str(tmp_path)) == {}
    assert ACTIVE_TLS_STATE["active"] is False

    # Persist TLS config in legacy VarAC.db and verify boot resolution
    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    cert_path.write_text("CERT", encoding="utf-8")
    key_path.write_text("KEY", encoding="utf-8")
    os.chmod(key_path, 0o600)

    db = XaracDatabase(str(tmp_path / "VarAC.db"))
    db.set_parameter("tls_enabled", "True")
    db.set_parameter("tls_certfile", str(cert_path))
    db.set_parameter("tls_keyfile", "")
    db.close()

    persisted = load_persisted_tls_settings(str(tmp_path))
    assert persisted["tls_enabled"] is True
    assert persisted["tls_certfile"] == str(cert_path)

    with patch.object(ssl.SSLContext, "load_cert_chain", return_value=None):
        kwargs = build_uvicorn_tls_kwargs(data_dir=str(tmp_path))
        assert kwargs == {
            "ssl_certfile": str(cert_path.resolve()),
            "ssl_keyfile": str(key_path.resolve()),
        }
        assert ACTIVE_TLS_STATE["active"] is True

        # Combined PEM omits ssl_keyfile cleanly
        combined_pem = tmp_path / "combined_cli.pem"
        combined_pem.write_text("COMBINED", encoding="utf-8")
        os.chmod(combined_pem, 0o600)
        combined_kwargs = build_uvicorn_tls_kwargs(
            data_dir=str(tmp_path),
            cli_certfile=str(combined_pem),
        )
        assert combined_kwargs == {"ssl_certfile": str(combined_pem.resolve())}
        assert "ssl_keyfile" not in combined_kwargs

    # Invalid cert falls back cleanly to HTTP instead of crashing startup
    bad_kwargs = build_uvicorn_tls_kwargs(
        data_dir=str(tmp_path),
        cli_certfile=str(tmp_path / "missing.crt"),
    )
    assert bad_kwargs == {}
    assert ACTIVE_TLS_STATE["active"] is False
    assert "not found" in ACTIVE_TLS_STATE["error"]

    # CLI entrypoint forwards resolved TLS kwargs to uvicorn.run
    monkeypatch.setenv("XARAC_DATA_DIR", str(tmp_path))
    with (
        patch.object(ssl.SSLContext, "load_cert_chain", return_value=None),
        patch("xarac.__main__.uvicorn.run") as mock_run,
    ):
        rc = cli_main.main(["--host", "127.0.0.1", "--port", "8443"])
        assert rc == 0
        mock_run.assert_called_once()
        _, run_kwargs = mock_run.call_args
        assert run_kwargs["host"] == "127.0.0.1"
        assert run_kwargs["port"] == 8443
        assert run_kwargs["ssl_certfile"] == str(cert_path.resolve())
        assert run_kwargs["ssl_keyfile"] == str(key_path.resolve())

    set_active_tls_state(False)


def test_tls_api_validate_and_config_atomicity(tmp_path: Path) -> None:
    set_active_tls_state(False)
    orig_db = engine.db
    orig_cfg = engine.config.to_dict()
    temp_db = XaracDatabase(str(tmp_path / "xarac.db"))
    engine.db = temp_db
    engine.config.update_from_dict({"tls_enabled": False, "tls_certfile": "", "tls_keyfile": ""})

    cert_path = tmp_path / "api.crt"
    key_path = tmp_path / "api.key"
    cert_path.write_text("CERT", encoding="utf-8")
    key_path.write_text("KEY", encoding="utf-8")
    os.chmod(key_path, 0o600)

    try:
        with TestClient(app) as client:
            # Validation endpoint reports invalid path cleanly
            bad_resp = client.post(
                "/api/tls/validate",
                json={"tls_certfile": str(tmp_path / "missing.crt"), "tls_keyfile": ""},
            )
            assert bad_resp.status_code == 200
            assert bad_resp.json()["ok"] is False

            # PUT /api/config with tls_enabled=True and invalid cert fails atomically (HTTP 400)
            orig_qth = engine.config.qth
            fail_put = client.put(
                "/api/config",
                json={
                    "qth": "Should Not Mutate",
                    "tls_enabled": True,
                    "tls_certfile": str(tmp_path / "missing.crt"),
                    "tls_keyfile": "",
                },
            )
            assert fail_put.status_code == 400
            assert engine.config.qth == orig_qth
            assert engine.config.tls_enabled is False

            # Valid cert paired with an invalid port rolls back completely (zero partial mutation)
            with patch.object(ssl.SSLContext, "load_cert_chain", return_value=None):
                partial_fail = client.put(
                    "/api/config",
                    json={
                        "tls_enabled": True,
                        "tls_certfile": str(cert_path),
                        "rigctld_port": 99999,
                    },
                )
                assert partial_fail.status_code == 400
                assert engine.config.tls_enabled is False
                assert engine.config.tls_certfile == ""

            # Valid cert passes validation and persists cleanly via PUT /api/config
            with patch.object(ssl.SSLContext, "load_cert_chain", return_value=None):
                ok_val = client.post(
                    "/api/tls/validate",
                    json={"tls_certfile": str(cert_path), "tls_keyfile": ""},
                )
                assert ok_val.status_code == 200
                assert ok_val.json()["ok"] is True

                ok_put = client.put(
                    "/api/config",
                    json={
                        "tls_enabled": True,
                        "tls_certfile": str(cert_path),
                        "tls_keyfile": "",
                    },
                )
                assert ok_put.status_code == 200
                assert engine.config.tls_enabled is True
                assert engine.config.tls_certfile == str(cert_path)

                st = client.get("/api/status").json()
                assert st["tls"]["configured_enabled"] is True
                assert st["tls"]["restart_required"] is True

            # StationConfig coerces whitespace cleanly
            sc = StationConfig()
            assert sc.update_from_dict({"tls_certfile": " /tmp/a.crt ", "tls_keyfile": " /tmp/a.key "}) == []
            assert sc.tls_certfile == "/tmp/a.crt"
            assert sc.tls_keyfile == "/tmp/a.key"
    finally:
        engine.db = orig_db
        temp_db.close()
        engine.config.update_from_dict(
            {
                "tls_enabled": orig_cfg["tls_enabled"],
                "tls_certfile": orig_cfg["tls_certfile"],
                "tls_keyfile": orig_cfg["tls_keyfile"],
            }
        )
        set_active_tls_state(False)
