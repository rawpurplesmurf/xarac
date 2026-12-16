"""Local HTTPS / TLS certificate resolution, validation, and runtime state tracking."""

from __future__ import annotations

import logging
import os
import sqlite3
import ssl
import stat
from contextlib import closing
from pathlib import Path
from typing import Any

from xarac.db_config import DatabaseConfig, load_database_config, normalize_table_prefix

logger = logging.getLogger(__name__)

_CERT_SUFFIXES_FOR_SIBLING_KEY = {".crt", ".cer", ".pem"}

ACTIVE_TLS_STATE: dict[str, Any] = {
    "active": False,
    "certfile": "",
    "keyfile": "",
    "error": "",
}


def set_active_tls_state(
    active: bool,
    certfile: str = "",
    keyfile: str = "",
    error: str = "",
) -> None:
    """Record the active transport TLS state for status reporting."""
    ACTIVE_TLS_STATE["active"] = bool(active)
    ACTIVE_TLS_STATE["certfile"] = str(certfile or "")
    ACTIVE_TLS_STATE["keyfile"] = str(keyfile or "")
    ACTIVE_TLS_STATE["error"] = str(error or "")


def validate_key_permissions(key_path: Path) -> bool:
    """Ensure a private key is not accessible by group or others on POSIX (0600 or 0400)."""
    if os.name != "posix":  # pragma: no cover
        return True
    try:
        mode = key_path.stat().st_mode
        return (mode & (stat.S_IRWXG | stat.S_IRWXO)) == 0
    except OSError:
        return False


def _normalize_existing_path(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or "\x00" in cleaned:
        return ""
    try:
        return str(Path(cleaned).expanduser().resolve())
    except OSError:
        return cleaned


def resolve_and_validate_tls(certfile: str, keyfile: str = "") -> dict[str, Any]:
    """Resolve and validate a local PEM certificate and private key pair without starting TLS."""
    raw_cert = str(certfile or "").strip()
    raw_key = str(keyfile or "").strip()

    if "\x00" in raw_cert or "\x00" in raw_key:
        return {
            "ok": False,
            "certfile": "",
            "keyfile": "",
            "auto_key": False,
            "error": "Certificate or key path contains invalid null bytes.",
        }

    if not raw_cert:
        return {
            "ok": False,
            "certfile": "",
            "keyfile": raw_key,
            "auto_key": False,
            "error": "TLS certificate file path is required when Local HTTPS is enabled.",
        }

    try:
        cert_path = Path(raw_cert).expanduser().resolve()
    except OSError as exc:
        return {
            "ok": False,
            "certfile": raw_cert,
            "keyfile": raw_key,
            "auto_key": False,
            "error": f"Invalid certificate path: {exc}",
        }

    if not cert_path.is_file():
        return {
            "ok": False,
            "certfile": str(cert_path),
            "keyfile": raw_key,
            "auto_key": False,
            "error": f"TLS certificate file not found: {cert_path}",
        }

    if not os.access(cert_path, os.R_OK):
        return {
            "ok": False,
            "certfile": str(cert_path),
            "keyfile": raw_key,
            "auto_key": False,
            "error": f"TLS certificate file is not readable: {cert_path}",
        }

    key_path: Path | None = None
    auto_key = False
    if raw_key:
        try:
            key_path = Path(raw_key).expanduser().resolve()
        except OSError as exc:
            return {
                "ok": False,
                "certfile": str(cert_path),
                "keyfile": raw_key,
                "auto_key": False,
                "error": f"Invalid private key path: {exc}",
            }
        if not key_path.is_file():
            return {
                "ok": False,
                "certfile": str(cert_path),
                "keyfile": str(key_path),
                "auto_key": False,
                "error": f"TLS private key file not found: {key_path}",
            }
        if not os.access(key_path, os.R_OK):
            return {
                "ok": False,
                "certfile": str(cert_path),
                "keyfile": str(key_path),
                "auto_key": False,
                "error": f"TLS private key file is not readable: {key_path}",
            }
    elif cert_path.suffix.lower() in _CERT_SUFFIXES_FOR_SIBLING_KEY:
        sibling_key = cert_path.with_suffix(".key")
        if sibling_key.is_file():
            key_path = sibling_key
            auto_key = True
            if not os.access(key_path, os.R_OK):
                return {
                    "ok": False,
                    "certfile": str(cert_path),
                    "keyfile": str(key_path),
                    "auto_key": True,
                    "error": f"Auto-detected TLS private key is not readable: {key_path}",
                }

    perm_target = key_path if key_path is not None else cert_path
    if not validate_key_permissions(perm_target):
        return {
            "ok": False,
            "certfile": str(cert_path),
            "keyfile": str(key_path) if key_path is not None else "",
            "auto_key": auto_key,
            "error": (
                f"Private key '{perm_target}' has overly permissive file mode "
                "(must be restricted to owner, e.g. chmod 600)."
            ),
        }

    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(
            certfile=str(cert_path),
            keyfile=str(key_path) if key_path is not None else None,
        )
    except (ssl.SSLError, OSError) as exc:
        return {
            "ok": False,
            "certfile": str(cert_path),
            "keyfile": str(key_path) if key_path is not None else "",
            "auto_key": auto_key,
            "error": f"Failed to load TLS certificate/key pair: {exc}",
        }

    return {
        "ok": True,
        "certfile": str(cert_path),
        "keyfile": str(key_path) if key_path is not None else "",
        "auto_key": auto_key,
        "error": "",
    }


def is_tls_restart_required(
    configured_enabled: bool,
    configured_certfile: str,
    configured_keyfile: str,
) -> bool:
    """Return True when saved TLS settings differ from the active server transport."""
    active = bool(ACTIVE_TLS_STATE["active"])
    if bool(configured_enabled) != active:
        return True
    if not active:
        return False

    resolved = resolve_and_validate_tls(configured_certfile, configured_keyfile)
    if resolved["ok"]:
        want_cert = resolved["certfile"]
        want_key = resolved["keyfile"]
    else:
        want_cert = _normalize_existing_path(configured_certfile)
        want_key = _normalize_existing_path(configured_keyfile)

    active_cert = _normalize_existing_path(ACTIVE_TLS_STATE["certfile"])
    active_key = _normalize_existing_path(ACTIVE_TLS_STATE["keyfile"])
    return want_cert != active_cert or want_key != active_key


def _find_existing_db_path(data_dir: str) -> Path | None:
    data_root = Path(data_dir)
    for name in ("xarac.db", "VarAC.db"):
        candidate = data_root / name
        if candidate.is_file() and os.access(candidate, os.R_OK):
            return candidate
    return None


def _load_tls_rows_from_mysql(db_cfg: DatabaseConfig) -> list[tuple[str, str]] | None:
    """Reads TLS parameters from MySQL/MariaDB with tight timeouts, returning None on error."""
    try:
        import pymysql
    except ImportError:  # pragma: no cover
        return None

    prefix = normalize_table_prefix(db_cfg.mysql_prefix)
    table_ident = f"`{prefix}parameter`"
    connect_kwargs: dict[str, Any] = {
        "host": db_cfg.mysql_host,
        "port": int(db_cfg.mysql_port or 3306),
        "user": db_cfg.mysql_user,
        "password": db_cfg.mysql_password,
        "database": db_cfg.mysql_database,
        "charset": "utf8mb4",
        "connect_timeout": 2,
        "read_timeout": 2,
        "write_timeout": 2,
    }
    if db_cfg.mysql_ssl:
        connect_kwargs["ssl"] = {"ssl_mode": "PREFERRED"}

    sql = " ".join(
        (
            "SELECT name, value FROM",
            table_ident,
            "WHERE name IN ('tls_enabled', 'tls_certfile', 'tls_keyfile')",
        )
    )
    try:
        with closing(pymysql.connect(**connect_kwargs)) as conn:
            with closing(conn.cursor()) as cur:
                cur.execute(sql)
                return [(str(r[0]), str(r[1])) for r in cur.fetchall()]
    except Exception as exc:
        logger.warning(
            "Could not read persisted TLS parameters from MySQL (%s:%s/%s): %s",
            db_cfg.mysql_host,
            db_cfg.mysql_port,
            db_cfg.mysql_database,
            exc,
        )
        return None


def load_persisted_tls_settings(data_dir: str) -> dict[str, Any]:
    """Read TLS config from env defaults overlaid with persisted DB parameters (MySQL or SQLite, read-only)."""
    settings: dict[str, Any] = {
        "tls_enabled": os.environ.get("XARAC_TLS_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
        "tls_certfile": os.environ.get("XARAC_TLS_CERTFILE", "").strip(),
        "tls_keyfile": os.environ.get("XARAC_TLS_KEYFILE", "").strip(),
    }
    force_env_tls = (
        os.environ.get("XARAC_RUNTIME_ENV_OVERRIDE", "false").strip().lower() in ("true", "1", "yes", "on")
        or os.environ.get("XARAC_TLS_OVERRIDE", "false").strip().lower() in ("true", "1", "yes", "on")
    )
    if force_env_tls and "XARAC_TLS_ENABLED" in os.environ:
        return settings

    rows: list[tuple[Any, Any]] | None = None
    db_cfg = load_database_config(data_dir)
    if db_cfg.backend == "mysql" and db_cfg.mysql_host and db_cfg.mysql_database and db_cfg.mysql_user:
        rows = _load_tls_rows_from_mysql(db_cfg)
        if rows is None:
            return settings
    else:
        db_path = _find_existing_db_path(data_dir)
        if db_path is None:
            return settings
        try:
            with closing(sqlite3.connect(str(db_path), timeout=2.0)) as conn:
                rows = conn.execute(
                    "SELECT name, value FROM parameter WHERE name IN ('tls_enabled', 'tls_certfile', 'tls_keyfile')"
                ).fetchall()
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.warning("Could not read persisted TLS parameters from '%s': %s", db_path, exc)
            return settings

    for key, value in rows:
        if key == "tls_enabled":
            settings["tls_enabled"] = str(value).strip().lower() in ("true", "1", "yes", "on")
        elif key in ("tls_certfile", "tls_keyfile"):
            settings[key] = str(value or "").strip()

    return settings


def build_uvicorn_tls_kwargs(
    *,
    data_dir: str,
    cli_certfile: str | None = None,
    cli_keyfile: str | None = None,
) -> dict[str, Any]:
    """Resolve TLS settings (CLI > SQLite > Env) and build Uvicorn SSL keyword arguments."""
    if cli_certfile:
        enabled = True
        certfile = cli_certfile.strip()
        keyfile = (cli_keyfile or "").strip()
    else:
        persisted = load_persisted_tls_settings(data_dir)
        enabled = bool(persisted["tls_enabled"])
        certfile = persisted["tls_certfile"]
        keyfile = (cli_keyfile or "").strip() or persisted["tls_keyfile"]

    if not enabled:
        set_active_tls_state(False, certfile="", keyfile="", error="")
        return {}

    result = resolve_and_validate_tls(certfile, keyfile)
    if not result["ok"]:
        logger.error(
            "Local HTTPS/TLS enabled but certificate validation failed (%s) — falling back to HTTP so the UI remains reachable.",
            result["error"],
        )
        set_active_tls_state(False, certfile=result["certfile"], keyfile=result["keyfile"], error=result["error"])
        return {}

    set_active_tls_state(True, certfile=result["certfile"], keyfile=result["keyfile"], error="")
    logger.info(
        "Enabling local HTTPS/TLS with cert=%s%s",
        result["certfile"],
        f", key={result['keyfile']}" if result["keyfile"] else " (combined PEM)",
    )
    kwargs: dict[str, Any] = {
        "ssl_certfile": result["certfile"],
    }
    if result["keyfile"]:
        kwargs["ssl_keyfile"] = result["keyfile"]
    return kwargs
