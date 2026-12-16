"""Safe, verified bidirectional SQLite <-> MySQL/MariaDB data migration and MySQL target inspection."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
import shutil
from typing import Any, Callable
import uuid

from xarac.db import MySQLBackend, SQLiteBackend, XaracDatabase
from xarac.db_config import (
    DatabaseConfig,
    normalize_table_prefix,
    resolve_sqlite_db_path,
    save_database_config,
)
from xarac.db_schema import (
    AUTOINCREMENT_TABLES,
    CANONICAL_COLUMNS,
    CANONICAL_TABLES,
    quote_identifier,
    resolve_table_name,
)

logger = logging.getLogger(__name__)

# Lookup/seed tables populated automatically by init_schema()
_LOOKUP_TABLES: frozenset[str] = frozenset(
    {
        "schema_version",
        "datastream_entry_type",
        "cqframe_type",
        "vmail_folder",
        "alert_source",
        "cluster_message_type",
        "cluster_message_status",
        "band_data",
    }
)

# Secret keys never copied into the SQL `parameter` table
_EXCLUDED_PARAMETER_KEYS: tuple[str, ...] = ("mysql_password",)

MySQLBackendFactory = Callable[[DatabaseConfig], Any]


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def inspect_mysql_target(
    db_config: DatabaseConfig,
    *,
    mysql_backend_factory: MySQLBackendFactory | None = None,
) -> dict[str, Any]:
    """Tests MySQL/MariaDB connectivity, DDL/DML privileges, and inspects existing prefixed tables."""
    try:
        valid = db_config.validated(require_mysql_fields=True)
    except ValueError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "normalized_prefix": "",
            "privileges_ok": False,
            "existing_tables": [],
            "existing_row_counts": {},
            "existing_total_rows": 0,
            "has_existing_data": False,
            "sample_tables": [],
        }

    prefix = normalize_table_prefix(valid.mysql_prefix)
    sample_tables = [f"{prefix}{t}" for t in ("qso", "station_stream", "vmail", "cqframe", "parameter")]
    backend: Any = None
    try:
        backend = mysql_backend_factory(valid) if mysql_backend_factory else MySQLBackend(valid, connect_attempts=1)
        server_version = backend.get_server_version()

        # Verify DDL + DML privileges on a tiny ephemeral probe table (always dropped in finally)
        probe_name = f"{prefix}xarac_probe_{uuid.uuid4().hex[:8]}"
        probe_ident = quote_identifier(probe_name, "mysql")
        privileges_ok = False
        priv_error = ""
        try:
            with backend.conn.cursor() as cur:
                create_sql = " ".join(("CREATE TABLE", probe_ident, "(id INT PRIMARY KEY)"))
                drop_sql = " ".join(("DROP TABLE IF EXISTS", probe_ident))
                cur.execute(create_sql)
                cur.execute(drop_sql)
            backend.conn.commit()
            privileges_ok = True
        except Exception as exc:
            with suppress(Exception):
                backend.conn.rollback()
            priv_error = str(exc)
        finally:
            with suppress(Exception):
                with backend.conn.cursor() as cur:
                    drop_sql = " ".join(("DROP TABLE IF EXISTS", probe_ident))
                    cur.execute(drop_sql)
                backend.conn.commit()

        existing_tables: list[str] = []
        existing_counts: dict[str, int] = {}
        shared_tables = getattr(backend, "shared_tables", frozenset())
        for tbl in CANONICAL_TABLES:
            if backend.table_exists(tbl):
                physical = resolve_table_name(tbl, prefix, shared_tables=shared_tables)
                existing_tables.append(physical)
                ident = quote_identifier(physical, "mysql")
                row = backend.query_one(" ".join(("SELECT COUNT(*) AS c FROM", ident)))
                existing_counts[tbl] = int(row["c"] or 0) if row else 0

        existing_total = sum(existing_counts.values())
        data_rows = sum(cnt for tbl, cnt in existing_counts.items() if tbl not in _LOOKUP_TABLES)
        has_existing_data = data_rows > 0

        result: dict[str, Any] = {
            "ok": privileges_ok,
            "host": valid.mysql_host,
            "port": valid.mysql_port,
            "database": valid.mysql_database,
            "user": valid.mysql_user,
            "normalized_prefix": prefix,
            "server_version": server_version,
            "privileges_ok": privileges_ok,
            "existing_tables": existing_tables,
            "existing_row_counts": existing_counts,
            "existing_total_rows": existing_total,
            "existing_data_rows": data_rows,
            "has_existing_data": has_existing_data,
            "sample_tables": sample_tables,
            "error": "" if privileges_ok else f"Connected to {server_version}, but DDL privilege check failed: {priv_error}",
        }
        return result
    except Exception as exc:
        return {
            "ok": False,
            "host": valid.mysql_host,
            "port": valid.mysql_port,
            "database": valid.mysql_database,
            "user": valid.mysql_user,
            "normalized_prefix": prefix,
            "server_version": "",
            "privileges_ok": False,
            "existing_tables": [],
            "existing_row_counts": {},
            "existing_total_rows": 0,
            "existing_data_rows": 0,
            "has_existing_data": False,
            "sample_tables": sample_tables,
            "error": str(exc),
        }
    finally:
        if backend is not None:
            with suppress(Exception):
                backend.close()


def _expected_source_count(source_db: XaracDatabase, table: str) -> int:
    if not source_db.table_exists(table):
        return 0
    if table == "parameter" and _EXCLUDED_PARAMETER_KEYS:
        ph = ", ".join("?" for _ in _EXCLUDED_PARAMETER_KEYS)
        sql = " ".join(("SELECT COUNT(*) AS c FROM parameter WHERE name NOT IN (", ph, ")"))
        row = source_db.query_one(sql, _EXCLUDED_PARAMETER_KEYS)
    else:
        physical = resolve_table_name(table, source_db.table_prefix, shared_tables=source_db.shared_tables)
        ident = quote_identifier(physical, source_db.dialect)
        row = source_db.query_one(" ".join(("SELECT COUNT(*) AS c FROM", ident)))
    return int(row["c"] or 0) if row else 0


def copy_all_tables(
    source_db: XaracDatabase,
    target_db: XaracDatabase,
    *,
    batch_size: int = 500,
) -> tuple[dict[str, int], dict[str, int]]:
    """Losslessly copies all canonical tables inside a single target transaction, rolling back on any parity mismatch."""
    copied_counts: dict[str, int] = {}
    expected_counts: dict[str, int] = {}
    target_shared = target_db.shared_tables

    with source_db._lock, target_db.transaction():
        # Clear non-shared target tables first so copied rows preserve exact IDs and UNIQUE keys cleanly.
        # Shared mailbox tables merge non-destructively via INSERT IGNORE so sibling radios' VMails are preserved.
        for tbl in reversed(CANONICAL_TABLES):
            if tbl in target_shared:
                continue
            physical = resolve_table_name(tbl, target_db.table_prefix, shared_tables=target_shared)
            ident = quote_identifier(physical, target_db.dialect)
            target_db._execute_unlocked(" ".join(("DELETE FROM", ident)), autocommit=False)

        for tbl in CANONICAL_TABLES:
            if not source_db.table_exists(tbl):
                copied_counts[tbl] = 0
                expected_counts[tbl] = 0
                continue

            is_shared = tbl in target_shared
            src_cols = set(source_db.get_table_columns(tbl))
            copy_cols = [
                c
                for c in CANONICAL_COLUMNS[tbl]
                if c in src_cols and not (is_shared and tbl in AUTOINCREMENT_TABLES and c == "id")
            ]
            if not copy_cols:
                copied_counts[tbl] = 0
                expected_counts[tbl] = 0
                continue

            expected_counts[tbl] = _expected_source_count(source_db, tbl)
            target_physical = resolve_table_name(tbl, target_db.table_prefix, shared_tables=target_shared)
            target_ident = quote_identifier(target_physical, target_db.dialect)
            quoted_cols = ", ".join(quote_identifier(c, target_db.dialect) for c in copy_cols)
            placeholders = ", ".join("?" for _ in copy_cols)
            insert_kw = "INSERT OR IGNORE INTO" if is_shared else "INSERT INTO"
            insert_sql = " ".join(
                (
                    insert_kw,
                    target_ident,
                    "(",
                    quoted_cols,
                    ") VALUES (",
                    placeholders,
                    ")",
                )
            )

            total_copied = 0
            for batch in source_db.iter_table_batches(
                tbl,
                copy_cols,
                batch_size=batch_size,
                exclude_parameter_names=_EXCLUDED_PARAMETER_KEYS if tbl == "parameter" else (),
            ):
                target_db._backend.executemany(insert_sql, batch, autocommit=False)
                total_copied += len(batch)
            copied_counts[tbl] = total_copied

        # Verify exact row-count parity INSIDE the transaction so any mismatch triggers full ROLLBACK
        verified_counts = target_db.get_table_row_counts()
        mismatches: list[str] = []
        for tbl in CANONICAL_TABLES:
            exp = expected_counts.get(tbl, 0)
            got = verified_counts.get(tbl, 0)
            if tbl in target_shared:
                if got < exp:
                    mismatches.append(f"{tbl} (expected>={exp}, got={got})")
            elif exp != got:
                mismatches.append(f"{tbl} (expected={exp}, got={got})")
        if mismatches:
            raise RuntimeError("Row count verification failed after migration: " + ", ".join(mismatches))

    # Align MySQL AUTO_INCREMENT counters to MAX(id) + 1 after atomic commit
    if target_db.dialect == "mysql" and hasattr(target_db._backend, "reset_auto_increment"):
        for tbl in AUTOINCREMENT_TABLES:
            physical = resolve_table_name(tbl, target_db.table_prefix, shared_tables=target_shared)
            ident = quote_identifier(physical, "mysql")
            row = target_db.query_one(" ".join(("SELECT COALESCE(MAX(id), 0) AS max_id FROM", ident)))
            max_id = int(row["max_id"] or 0) if row else 0
            target_db._backend.reset_auto_increment(tbl, max_id + 1)

    return copied_counts, verified_counts


def _is_same_target(active_cfg: DatabaseConfig, target_cfg: DatabaseConfig) -> bool:
    if active_cfg.backend != target_cfg.backend:
        return False
    if target_cfg.backend == "sqlite":
        return True
    return (
        active_cfg.mysql_host == target_cfg.mysql_host
        and int(active_cfg.mysql_port) == int(target_cfg.mysql_port)
        and active_cfg.mysql_database == target_cfg.mysql_database
        and normalize_table_prefix(active_cfg.mysql_prefix) == normalize_table_prefix(target_cfg.mysql_prefix)
        and bool(active_cfg.mysql_shared_vmail) == bool(target_cfg.mysql_shared_vmail)
    )


def migrate_storage(
    db: XaracDatabase,
    target_cfg: DatabaseConfig,
    *,
    data_dir: str,
    mode: str = "migrate",
    batch_size: int = 500,
    mysql_backend_factory: MySQLBackendFactory | None = None,
) -> dict[str, Any]:
    """Executes safe bidirectional SQLite <-> MySQL migration (or attach) and hot-swaps `db`."""
    clean_mode = str(mode or "migrate").strip().lower()
    if clean_mode not in ("migrate", "attach"):
        raise ValueError("Migration mode must be 'migrate' or 'attach'.")

    valid_target = target_cfg.validated(require_mysql_fields=(target_cfg.backend == "mysql"))
    source_cfg = db.db_config
    source_backend_name = db.dialect

    if _is_same_target(source_cfg, valid_target):
        raise ValueError(
            f"Target storage ({valid_target.backend}"
            + (f" prefix='{valid_target.mysql_prefix}'" if valid_target.backend == "mysql" else "")
            + ") is already the active database."
        )

    os.makedirs(data_dir, exist_ok=True)
    ts = _utc_stamp()
    backup_path = ""
    direction = f"{source_backend_name}_to_{valid_target.backend}"

    # Hold db._lock across backup, copy, verification, config persistence, and swap so no concurrent
    # reads/writes execute against the old backend during cutover and zero in-flight requests race.
    with db._lock:
        if valid_target.backend == "mysql":
            # Back up local SQLite database before migrating to MySQL
            if isinstance(db._backend, SQLiteBackend) and db.db_path and os.path.isfile(db.db_path):
                backup_path = f"{db.db_path}.bak-pre-mysql-{ts}"
                db._backend.backup_to(backup_path)
                logger.info("Created pre-MySQL SQLite backup at '%s'", backup_path)

            target_backend: Any = (
                mysql_backend_factory(valid_target)
                if mysql_backend_factory is not None
                else MySQLBackend(valid_target, connect_attempts=1)
            )
            try:
                target_db = XaracDatabase(backend=target_backend, db_config=valid_target, init_schema_now=True)
                if clean_mode == "migrate":
                    copied_counts, verified_counts = copy_all_tables(db, target_db, batch_size=batch_size)
                    target_db.run_pending_migrations()
                else:
                    copied_counts = {}
                    verified_counts = target_db.get_table_row_counts()

                config_file = save_database_config(data_dir, valid_target)
                db.swap_backend(target_backend, valid_target)
            except Exception:
                with suppress(Exception):
                    target_backend.close()
                raise

            logger.info(
                "Database switched (%s, mode=%s) to MySQL %s:%s/%s prefix=%r (rows=%d)",
                direction,
                clean_mode,
                valid_target.mysql_host,
                valid_target.mysql_port,
                valid_target.mysql_database,
                valid_target.mysql_prefix,
                sum(verified_counts.values()),
            )
            return {
                "ok": True,
                "direction": direction,
                "mode": clean_mode,
                "backup_path": backup_path,
                "config_file": config_file,
                "copied_counts": copied_counts,
                "verified_counts": verified_counts,
                "total_rows": sum(verified_counts.values()),
                "diagnostics": db.get_storage_diagnostics(),
            }

        # Target is SQLite: preserve non-secret MySQL coordinates for easy UI round-tripping, clear password on disk
        persisted_sqlite_cfg = DatabaseConfig(
            backend="sqlite",
            mysql_host=source_cfg.mysql_host or valid_target.mysql_host,
            mysql_port=source_cfg.mysql_port or valid_target.mysql_port,
            mysql_database=source_cfg.mysql_database or valid_target.mysql_database,
            mysql_prefix=source_cfg.mysql_prefix or valid_target.mysql_prefix,
            mysql_user=source_cfg.mysql_user or valid_target.mysql_user,
            mysql_password="",
            mysql_ssl=source_cfg.mysql_ssl,
        ).validated()

        final_sqlite_path = os.path.join(data_dir, "xarac.db")
        if clean_mode == "attach":
            target_sqlite_path = resolve_sqlite_db_path(data_dir)
            live_backend = SQLiteBackend(target_sqlite_path)
            try:
                target_db = XaracDatabase(backend=live_backend, db_config=persisted_sqlite_cfg, init_schema_now=True)
                verified_counts = target_db.get_table_row_counts()
                config_file = save_database_config(data_dir, persisted_sqlite_cfg)
                db.swap_backend(live_backend, persisted_sqlite_cfg)
            except Exception:
                with suppress(Exception):
                    live_backend.close()
                raise
            return {
                "ok": True,
                "direction": direction,
                "mode": clean_mode,
                "backup_path": "",
                "sqlite_path": target_sqlite_path,
                "config_file": config_file,
                "copied_counts": {},
                "verified_counts": verified_counts,
                "total_rows": sum(verified_counts.values()),
                "diagnostics": db.get_storage_diagnostics(),
            }

        staging_path = os.path.join(data_dir, f".xarac.db.migrating.{os.getpid()}.{uuid.uuid4().hex[:6]}")
        staging_backend: SQLiteBackend | None = None
        live_backend_new: SQLiteBackend | None = None
        try:
            staging_backend = SQLiteBackend(staging_path)
            staging_db = XaracDatabase(backend=staging_backend, db_config=persisted_sqlite_cfg, init_schema_now=True)
            copied_counts, verified_counts = copy_all_tables(db, staging_db, batch_size=batch_size)
            staging_db.run_pending_migrations()
            staging_backend.close()
            staging_backend = None

            if os.path.isfile(final_sqlite_path):
                backup_path = f"{final_sqlite_path}.bak-pre-sqlite-{ts}"
                shutil.copy2(final_sqlite_path, backup_path)
                logger.info("Backed up previous local SQLite database to '%s'", backup_path)

            os.replace(staging_path, final_sqlite_path)
            live_backend_new = SQLiteBackend(final_sqlite_path)
            config_file = save_database_config(data_dir, persisted_sqlite_cfg)
            db.swap_backend(live_backend_new, persisted_sqlite_cfg)
            live_backend_new = None
        except Exception:
            if staging_backend is not None:
                with suppress(Exception):
                    staging_backend.close()
            if live_backend_new is not None:
                with suppress(Exception):
                    live_backend_new.close()
            with suppress(OSError):
                if os.path.exists(staging_path):
                    os.unlink(staging_path)
            raise

        logger.info(
            "Database migrated (%s, mode=%s) back to local SQLite '%s' (rows=%d)",
            direction,
            clean_mode,
            final_sqlite_path,
            sum(verified_counts.values()),
        )
        return {
            "ok": True,
            "direction": direction,
            "mode": clean_mode,
            "backup_path": backup_path,
            "sqlite_path": final_sqlite_path,
            "config_file": config_file,
            "copied_counts": copied_counts,
            "verified_counts": verified_counts,
            "total_rows": sum(verified_counts.values()),
            "diagnostics": db.get_storage_diagnostics(),
        }
