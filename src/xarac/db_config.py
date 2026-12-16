"""Database storage backend configuration, prefix normalization, and secure local bootstrap persistence."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DB_CONFIG_FILENAME = "db_config.json"
SUPPORTED_BACKENDS = ("sqlite", "mysql")
MAX_PREFIX_LENGTH = 24
DEFAULT_DB_SECRET_DIRS: tuple[str, ...] = ("/run/secrets/db", "/run/secrets")

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SAFE_PREFIX_RE = re.compile(r"^[a-z0-9_]{0,24}$")
_SAFE_DATABASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,255}$")


def normalize_table_prefix(raw: str | None) -> str:
    """Normalizes a user-supplied table prefix (e.g. 'IC-705' -> 'ic_705_') safely for SQL identifiers.

    Returns ``""`` for blank prefixes, or a strictly validated lowercase ``[a-z0-9_]`` prefix
    ending with a single trailing underscore and length <= ``MAX_PREFIX_LENGTH`` (24).
    """
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    cleaned = _NON_ALNUM_RE.sub("_", text).strip("_")
    if not cleaned:
        return ""
    normalized = f"{cleaned}_"
    if len(normalized) > MAX_PREFIX_LENGTH:
        raise ValueError(
            f"Table prefix '{normalized}' exceeds maximum length of {MAX_PREFIX_LENGTH} characters "
            f"(so prefixed table and index names stay within MySQL's 64-character identifier limit)."
        )
    if not _SAFE_PREFIX_RE.fullmatch(normalized):
        raise ValueError(f"Invalid table prefix: {raw!r}")
    return normalized


def validate_database_name(raw: str | None) -> str:
    """Validates a MySQL/MariaDB database name against safe identifier characters."""
    name = str(raw or "").strip()
    if not name or not _SAFE_DATABASE_RE.fullmatch(name):
        raise ValueError(
            "MySQL database name must be 1-64 characters using letters, digits, underscores, or hyphens."
        )
    return name


def validate_mysql_host(raw: str | None) -> str:
    """Validates a MySQL hostname or IP address."""
    host = str(raw or "").strip()
    if not host or not _SAFE_HOST_RE.fullmatch(host):
        raise ValueError("MySQL hostname must be a valid hostname or IP address (no spaces or control characters).")
    return host


def validate_mysql_port(raw: int | str | None) -> int:
    """Validates a TCP port number (1-65535)."""
    try:
        port = int(str(raw if raw is not None and str(raw).strip() else "3306").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid MySQL port: {raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"MySQL port {port} must be between 1 and 65535.")
    return port


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def resolve_sqlite_db_path(data_dir: str) -> str:
    """Resolves the SQLite database path, falling back safely to an existing legacy `VarAC.db`."""
    data_root = Path(data_dir)
    primary_db = data_root / "xarac.db"
    legacy_db = data_root / "VarAC.db"

    if primary_db.exists():
        return str(primary_db)

    if legacy_db.exists():
        try:
            if not os.access(legacy_db, os.R_OK | os.W_OK):
                raise PermissionError(f"Insufficient read/write permissions on {legacy_db}")
            with closing(sqlite3.connect(str(legacy_db), timeout=2.0)) as conn:
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            logger.warning(
                "Primary database '%s' not found; using existing legacy '%s'.",
                primary_db,
                legacy_db,
            )
            return str(legacy_db)
        except PermissionError as exc:
            logger.error(
                "Permission denied accessing legacy database '%s' (%s); falling back to fresh '%s'.",
                legacy_db,
                exc,
                primary_db,
            )
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.error(
                "Legacy database '%s' is inaccessible or corrupted (%s); falling back to fresh '%s'.",
                legacy_db,
                exc,
                primary_db,
            )

    return str(primary_db)


def read_mysql_password_from_env_or_files(
    *,
    secret_dirs: tuple[str, ...] = DEFAULT_DB_SECRET_DIRS,
) -> str:
    """Loads `XARAC_MYSQL_PASSWORD` from env, explicit `*_FILE`, or mounted Kubernetes secret files."""
    env_pw = os.environ.get("XARAC_MYSQL_PASSWORD", "")
    if env_pw:
        return env_pw
    explicit_file = os.environ.get("XARAC_MYSQL_PASSWORD_FILE", "").strip()
    if explicit_file:
        try:
            candidate = Path(explicit_file)
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            logger.warning("Failed reading configured MySQL file '%s': %s", explicit_file, exc)
    for directory in secret_dirs:
        candidate = Path(directory) / "XARAC_MYSQL_PASSWORD"
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError:
            continue
    return ""


@dataclass
class DatabaseConfig:
    """Active database backend configuration persisted in `<data_dir>/db_config.json`."""

    backend: str = "sqlite"
    mysql_host: str = ""
    mysql_port: int = 3306
    mysql_database: str = ""
    mysql_prefix: str = ""
    mysql_user: str = ""
    mysql_password: str = ""
    mysql_ssl: bool = False
    mysql_shared_vmail: bool = False

    def validated(self, *, require_mysql_fields: bool = False) -> DatabaseConfig:
        """Returns a normalized and validated copy of this configuration."""
        backend = str(self.backend or "sqlite").strip().lower()
        if backend not in SUPPORTED_BACKENDS:
            raise ValueError(f"Unsupported database backend '{backend}'. Must be 'sqlite' or 'mysql'.")

        port = validate_mysql_port(self.mysql_port)
        prefix = normalize_table_prefix(self.mysql_prefix)
        host = str(self.mysql_host or "").strip()
        database = str(self.mysql_database or "").strip()
        user = str(self.mysql_user or "").strip()
        password = str(self.mysql_password or "")
        use_ssl = _parse_bool(self.mysql_ssl, default=False)
        shared_vmail = _parse_bool(self.mysql_shared_vmail, default=False)

        if backend == "mysql" or require_mysql_fields:
            host = validate_mysql_host(host)
            database = validate_database_name(database)
            if not user:
                raise ValueError("MySQL username is required.")
            if any(ord(ch) < 0x20 for ch in user):
                raise ValueError("MySQL username contains invalid control characters.")

        return DatabaseConfig(
            backend=backend,
            mysql_host=host,
            mysql_port=port,
            mysql_database=database,
            mysql_prefix=prefix,
            mysql_user=user,
            mysql_password=password,
            mysql_ssl=use_ssl,
            mysql_shared_vmail=shared_vmail,
        )

    def public_dict(self) -> dict[str, Any]:
        """Returns an API-safe dictionary that never exposes plaintext credentials."""
        try:
            prefix = normalize_table_prefix(self.mysql_prefix)
        except ValueError:
            prefix = ""
        return {
            "backend": self.backend,
            "mysql_host": self.mysql_host,
            "mysql_port": int(self.mysql_port or 3306),
            "mysql_database": self.mysql_database,
            "mysql_prefix": prefix,
            "mysql_user": self.mysql_user,
            "mysql_password_set": bool(self.mysql_password),
            "mysql_ssl": bool(self.mysql_ssl),
            "mysql_shared_vmail": bool(self.mysql_shared_vmail),
        }

    def to_storage_dict(self) -> dict[str, Any]:
        """Serializes full config for owner-only (`0600`) bootstrap persistence."""
        return {
            "backend": self.backend,
            "mysql_host": self.mysql_host,
            "mysql_port": int(self.mysql_port or 3306),
            "mysql_database": self.mysql_database,
            "mysql_prefix": normalize_table_prefix(self.mysql_prefix),
            "mysql_user": self.mysql_user,
            "mysql_password": self.mysql_password,
            "mysql_ssl": bool(self.mysql_ssl),
            "mysql_shared_vmail": bool(self.mysql_shared_vmail),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DatabaseConfig:
        return cls(
            backend=str(data.get("backend", "sqlite")).strip().lower() or "sqlite",
            mysql_host=str(data.get("mysql_host", "") or "").strip(),
            mysql_port=validate_mysql_port(data.get("mysql_port", 3306)),
            mysql_database=str(data.get("mysql_database", "") or "").strip(),
            mysql_prefix=str(data.get("mysql_prefix", "") or "").strip(),
            mysql_user=str(data.get("mysql_user", "") or "").strip(),
            mysql_password=str(data.get("mysql_password", "") or ""),
            mysql_ssl=_parse_bool(data.get("mysql_ssl", False), default=False),
            mysql_shared_vmail=_parse_bool(data.get("mysql_shared_vmail", False), default=False),
        )

    @classmethod
    def from_env(cls, *, secret_dirs: tuple[str, ...] = DEFAULT_DB_SECRET_DIRS) -> DatabaseConfig:
        return cls(
            backend=os.environ.get("XARAC_DB_BACKEND", "sqlite").strip().lower() or "sqlite",
            mysql_host=os.environ.get("XARAC_MYSQL_HOST", "").strip(),
            mysql_port=validate_mysql_port(os.environ.get("XARAC_MYSQL_PORT", "3306")),
            mysql_database=os.environ.get("XARAC_MYSQL_DATABASE", "").strip(),
            mysql_prefix=os.environ.get("XARAC_MYSQL_PREFIX", "").strip(),
            mysql_user=os.environ.get("XARAC_MYSQL_USER", "").strip(),
            mysql_password=read_mysql_password_from_env_or_files(secret_dirs=secret_dirs),
            mysql_ssl=_parse_bool(os.environ.get("XARAC_MYSQL_SSL", "false"), default=False),
            mysql_shared_vmail=_parse_bool(os.environ.get("XARAC_MYSQL_SHARED_VMAIL", "true"), default=True),
        )


def get_db_config_path(data_dir: str) -> Path:
    return Path(data_dir) / DB_CONFIG_FILENAME


def load_database_config(data_dir: str) -> DatabaseConfig:
    """Loads database bootstrap config (`db_config.json` overrides env defaults unless override flag is set)."""
    force_env = _parse_bool(os.environ.get("XARAC_DB_CONFIG_OVERRIDE", "false"), default=False)
    cfg_path = get_db_config_path(data_dir)
    if not force_env and cfg_path.is_file():
        try:
            raw_text = cfg_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                return DatabaseConfig.from_dict(parsed).validated()
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.error("Failed to read '%s' (%s); falling back to environment defaults.", cfg_path, exc)

    env_cfg = DatabaseConfig.from_env()
    try:
        return env_cfg.validated()
    except ValueError as exc:
        logger.error("Invalid XARAC_DB_* environment settings (%s); falling back to SQLite.", exc)
        return DatabaseConfig(backend="sqlite")


def save_database_config(data_dir: str, cfg: DatabaseConfig) -> str:
    """Atomically writes `<data_dir>/db_config.json` with restrictive owner-only `0600` permissions."""
    valid = cfg.validated()
    data_root = Path(data_dir)
    data_root.mkdir(parents=True, exist_ok=True)
    target = data_root / DB_CONFIG_FILENAME
    tmp_path = data_root / f".{DB_CONFIG_FILENAME}.tmp.{os.getpid()}"
    payload = json.dumps(valid.to_storage_dict(), indent=2, sort_keys=True) + "\n"

    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return str(target)
