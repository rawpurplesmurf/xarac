"""Dual-dialect (SQLite & MySQL/MariaDB) 25-table database engine and versioned schema manager for XarAC."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import os
import sqlite3
import threading
from typing import Any, Callable, Iterator, Protocol, Sequence
import uuid

from xarac.config import DEFAULT_BAND_CALLING_FREQS
from xarac.db_config import (
    DatabaseConfig,
    normalize_table_prefix,
    resolve_sqlite_db_path,
)
from xarac.db_schema import (
    CANONICAL_COLUMNS,
    CANONICAL_TABLES,
    INTERNAL_GENERATED_COLUMNS,
    LATEST_SCHEMA_VERSION,
    SHARED_STATION_PARAMETERS,
    SHARED_STATION_PARAMETER_TABLE,
    SHARED_VMAIL_TABLES,
    quote_identifier,
    render_mysql_ddl_statements,
    render_sqlite_ddl,
    render_sqlite_ddl_statements,
    resolve_table_name,
    rewrite_sql,
)

logger = logging.getLogger(__name__)


def _is_prefixed_canonical_table(table_name: str, canonical: str) -> bool:
    """Returns True if `table_name` is a valid `<prefix>_<canonical>` table (linear, zero-regex)."""
    suffix = f"_{canonical}"
    if not table_name.endswith(suffix) or len(table_name) > 64:
        return False
    prefix = table_name[: -len(canonical)]  # includes trailing '_'
    if len(prefix) < 2 or len(prefix) > 25 or not prefix.rstrip("_"):
        return False
    return all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "_" for ch in prefix)


def _is_legacy_vmail_table(table_name: str) -> bool:
    """Returns True if `table_name` is a valid legacy `<prefix>_vmail` table (linear, zero-regex)."""
    return _is_prefixed_canonical_table(table_name, "vmail")


def _is_legacy_parameter_table(table_name: str) -> bool:
    """Returns True if `table_name` is a valid per-radio `<prefix>_parameter` table (linear, zero-regex)."""
    if table_name == SHARED_STATION_PARAMETER_TABLE:
        return False
    return _is_prefixed_canonical_table(table_name, "parameter")

# Backward-compatible export for callers inspecting unprefixed SQLite DDL
SCHEMA_DDL = render_sqlite_ddl("")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    """Strips internal generated columns and coerces Decimal aggregates to int/float."""
    out: dict[str, Any] = {}
    for key, val in row.items():
        if key in INTERNAL_GENERATED_COLUMNS:
            continue
        if isinstance(val, Decimal):
            out[key] = int(val) if val == val.to_integral_value() else float(val)
        else:
            out[key] = val
    return out


@dataclass
class CursorResult:
    """Uniform cursor metadata returned across SQLite and MySQL backends."""

    rowcount: int = 0
    lastrowid: int | None = None


class DatabaseBackend(Protocol):
    dialect: str
    prefix: str
    shared_tables: frozenset[str]
    db_path: str
    conn: Any

    def init_ddl(self) -> None: ...
    def begin_transaction(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def execute(self, sql: str, params: Sequence[Any] = (), *, autocommit: bool = True) -> CursorResult: ...
    def executemany(self, sql: str, param_rows: Sequence[Sequence[Any]], *, autocommit: bool = True) -> int: ...
    def query_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...
    def query_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None: ...
    def table_exists(self, table: str) -> bool: ...
    def column_exists(self, table: str, column: str) -> bool: ...
    def index_exists(self, table: str, index_name: str) -> bool: ...
    def get_table_columns(self, table: str) -> list[str]: ...
    def get_table_row_counts(self) -> dict[str, int]: ...
    def get_server_version(self) -> str: ...
    def close(self) -> None: ...


class SQLiteBackend:
    """Local SQLite storage backend."""

    dialect = "sqlite"

    def __init__(self, db_path: str, prefix: str = "") -> None:
        self.db_path = str(db_path)
        self.prefix = normalize_table_prefix(prefix)
        self.shared_tables: frozenset[str] = frozenset()
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def init_ddl(self) -> None:
        for stmt in render_sqlite_ddl_statements(self.prefix):
            self.conn.execute(stmt)
        self.conn.commit()

    def begin_transaction(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def execute(self, sql: str, params: Sequence[Any] = (), *, autocommit: bool = True) -> CursorResult:
        prepared = rewrite_sql(sql, dialect="sqlite", prefix=self.prefix, has_params=bool(params))
        cur = self.conn.execute(prepared, tuple(params))
        if autocommit:
            self.conn.commit()
        return CursorResult(rowcount=int(cur.rowcount or 0), lastrowid=cur.lastrowid)

    def executemany(self, sql: str, param_rows: Sequence[Sequence[Any]], *, autocommit: bool = True) -> int:
        if not param_rows:
            return 0
        prepared = rewrite_sql(sql, dialect="sqlite", prefix=self.prefix, has_params=True)
        cur = self.conn.executemany(prepared, [tuple(r) for r in param_rows])
        if autocommit:
            self.conn.commit()
        return int(cur.rowcount or 0)

    def query_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        prepared = rewrite_sql(sql, dialect="sqlite", prefix=self.prefix, has_params=bool(params))
        cur = self.conn.execute(prepared, tuple(params))
        return [_normalize_row(dict(row)) for row in cur.fetchall()]

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        prepared = rewrite_sql(sql, dialect="sqlite", prefix=self.prefix, has_params=bool(params))
        cur = self.conn.execute(prepared, tuple(params))
        row = cur.fetchone()
        return _normalize_row(dict(row)) if row else None

    def table_exists(self, table: str) -> bool:
        physical = resolve_table_name(table, self.prefix)
        cur = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (physical,),
        )
        return cur.fetchone() is not None

    def get_table_columns(self, table: str) -> list[str]:
        physical = resolve_table_name(table, self.prefix)
        ident = quote_identifier(physical, "sqlite")
        pragma_sql = "".join(("PRAGMA table_info(", ident, ")"))
        cur = self.conn.execute(pragma_sql)
        return [str(r["name"]) for r in cur.fetchall()]

    def column_exists(self, table: str, column: str) -> bool:
        target = str(column or "").strip().lower()
        return any(col.lower() == target for col in self.get_table_columns(table))

    def index_exists(self, table: str, index_name: str) -> bool:
        physical = resolve_table_name(table, self.prefix)
        cur = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND name = ? LIMIT 1",
            (physical, index_name),
        )
        return cur.fetchone() is not None

    def get_table_row_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for tbl in CANONICAL_TABLES:
            if not self.table_exists(tbl):
                counts[tbl] = 0
                continue
            physical = resolve_table_name(tbl, self.prefix)
            ident = quote_identifier(physical, "sqlite")
            count_sql = " ".join(("SELECT COUNT(*) AS c FROM", ident))
            row = self.conn.execute(count_sql).fetchone()
            counts[tbl] = int(row["c"] or 0) if row else 0
        return counts

    def get_server_version(self) -> str:
        return f"SQLite {sqlite3.sqlite_version}"

    def backup_to(self, dest_path: str) -> str:
        """Creates a consistent online backup of the active SQLite database file."""
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        dest_conn = sqlite3.connect(dest_path)
        try:
            self.conn.backup(dest_conn)
            dest_conn.commit()
        finally:
            dest_conn.close()
        return dest_path

    def close(self) -> None:
        self.conn.close()


class MySQLBackend:
    """MySQL / MariaDB storage backend powered by PyMySQL with transparent reconnect."""

    dialect = "mysql"
    _RECONNECT_ERROR_CODES = frozenset({2006, 2013, 2055, 4031})

    def __init__(self, db_config: DatabaseConfig, *, connect_attempts: int = 1) -> None:
        self.db_config = db_config.validated(require_mysql_fields=True)
        self.prefix = self.db_config.mysql_prefix
        self.shared_tables: frozenset[str] = (
            SHARED_VMAIL_TABLES if (self.db_config.mysql_shared_vmail and self.prefix) else frozenset()
        )
        self.db_path = ""
        self._in_tx = False
        self.conn = self._connect_with_retry(attempts=max(1, int(connect_attempts)))

    def _connect_once(self) -> Any:
        import pymysql
        import pymysql.cursors

        kwargs: dict[str, Any] = {
            "host": self.db_config.mysql_host,
            "port": int(self.db_config.mysql_port or 3306),
            "user": self.db_config.mysql_user,
            "password": self.db_config.mysql_password,
            "database": self.db_config.mysql_database,
            "charset": "utf8mb4",
            "autocommit": False,
            "connect_timeout": 10,
            "read_timeout": 30,
            "write_timeout": 30,
            "cursorclass": pymysql.cursors.DictCursor,
        }
        if self.db_config.mysql_ssl:
            kwargs["ssl"] = {"ssl_mode": "PREFERRED"}
        return pymysql.connect(**kwargs)

    def _connect_with_retry(self, attempts: int = 1) -> Any:
        """Connects to MySQL/MariaDB without blocking `time.sleep` calls (relying on TCP connect_timeout)."""
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._connect_once()
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    logger.warning(
                        "MySQL connection attempt %d/%d to %s:%s/%s failed (%s); retrying immediately...",
                        attempt,
                        attempts,
                        self.db_config.mysql_host,
                        self.db_config.mysql_port,
                        self.db_config.mysql_database,
                        exc,
                    )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Failed to connect to MySQL server.")

    def _ensure_connection(self) -> None:
        if self._in_tx:
            return
        try:
            self.conn.ping(reconnect=True)
        except Exception:
            with suppress(Exception):
                self.conn.close()
            self.conn = self._connect_once()

    def _is_lost_connection(self, exc: Exception) -> bool:
        args = getattr(exc, "args", ())
        if args and isinstance(args[0], int) and args[0] in self._RECONNECT_ERROR_CODES:
            return True
        return False

    def init_ddl(self) -> None:
        self._ensure_connection()
        with self.conn.cursor() as cur:
            for stmt in render_mysql_ddl_statements(self.prefix, shared_tables=self.shared_tables):
                cur.execute(stmt)
        self.conn.commit()

    def begin_transaction(self) -> None:
        self._ensure_connection()
        self.conn.begin()
        self._in_tx = True

    def commit(self) -> None:
        self.conn.commit()
        self._in_tx = False

    def rollback(self) -> None:
        try:
            self.conn.rollback()
        finally:
            self._in_tx = False

    def execute(self, sql: str, params: Sequence[Any] = (), *, autocommit: bool = True) -> CursorResult:
        has_params = bool(params)
        prepared = rewrite_sql(
            sql,
            dialect="mysql",
            prefix=self.prefix,
            has_params=has_params,
            shared_tables=self.shared_tables,
        )
        bind = tuple(params) if has_params else None

        for attempt in range(2):
            self._ensure_connection()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(prepared, bind)
                    result = CursorResult(rowcount=int(cur.rowcount or 0), lastrowid=cur.lastrowid)
                if autocommit and not self._in_tx:
                    self.conn.commit()
                return result
            except Exception as exc:
                if not self._in_tx and attempt == 0 and self._is_lost_connection(exc):
                    self.conn = self._connect_once()
                    continue
                raise
        return CursorResult()  # pragma: no cover

    def executemany(self, sql: str, param_rows: Sequence[Sequence[Any]], *, autocommit: bool = True) -> int:
        if not param_rows:
            return 0
        prepared = rewrite_sql(
            sql,
            dialect="mysql",
            prefix=self.prefix,
            has_params=True,
            shared_tables=self.shared_tables,
        )
        rows = [tuple(r) for r in param_rows]
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.executemany(prepared, rows)
            affected = int(cur.rowcount or 0)
        if autocommit and not self._in_tx:
            self.conn.commit()
        return affected

    def query_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        has_params = bool(params)
        prepared = rewrite_sql(
            sql,
            dialect="mysql",
            prefix=self.prefix,
            has_params=has_params,
            shared_tables=self.shared_tables,
        )
        bind = tuple(params) if has_params else None
        for attempt in range(2):
            self._ensure_connection()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(prepared, bind)
                    rows = cur.fetchall() or []
                return [_normalize_row(dict(r)) for r in rows]
            except Exception as exc:
                if not self._in_tx and attempt == 0 and self._is_lost_connection(exc):
                    self.conn = self._connect_once()
                    continue
                raise
        return []  # pragma: no cover

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        has_params = bool(params)
        prepared = rewrite_sql(
            sql,
            dialect="mysql",
            prefix=self.prefix,
            has_params=has_params,
            shared_tables=self.shared_tables,
        )
        bind = tuple(params) if has_params else None
        for attempt in range(2):
            self._ensure_connection()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(prepared, bind)
                    row = cur.fetchone()
                return _normalize_row(dict(row)) if row else None
            except Exception as exc:
                if not self._in_tx and attempt == 0 and self._is_lost_connection(exc):
                    self.conn = self._connect_once()
                    continue
                raise
        return None  # pragma: no cover

    def table_exists(self, table: str) -> bool:
        physical = resolve_table_name(table, self.prefix, shared_tables=self.shared_tables)
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 AS ok FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name = %s LIMIT 1",
                (self.db_config.mysql_database, physical),
            )
            return cur.fetchone() is not None

    def get_table_columns(self, table: str) -> list[str]:
        physical = resolve_table_name(table, self.prefix, shared_tables=self.shared_tables)
        return self._get_physical_table_columns(physical)

    def _get_physical_table_columns(self, physical: str) -> list[str]:
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME AS col_name FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ORDINAL_POSITION ASC",
                (self.db_config.mysql_database, physical),
            )
            rows = cur.fetchall() or []
        return [
            str(r["col_name"])
            for r in rows
            if str(r["col_name"]) not in INTERNAL_GENERATED_COLUMNS
        ]

    def column_exists(self, table: str, column: str) -> bool:
        target = str(column or "").strip().lower()
        return any(col.lower() == target for col in self.get_table_columns(table))

    def index_exists(self, table: str, index_name: str) -> bool:
        physical = resolve_table_name(table, self.prefix, shared_tables=self.shared_tables)
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 AS ok FROM information_schema.statistics "
                "WHERE table_schema = %s AND table_name = %s AND index_name = %s LIMIT 1",
                (self.db_config.mysql_database, physical, index_name),
            )
            return cur.fetchone() is not None

    def get_table_row_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        self._ensure_connection()
        with self.conn.cursor() as cur:
            for tbl in CANONICAL_TABLES:
                if not self.table_exists(tbl):
                    counts[tbl] = 0
                    continue
                physical = resolve_table_name(tbl, self.prefix, shared_tables=self.shared_tables)
                ident = quote_identifier(physical, "mysql")
                count_sql = " ".join(("SELECT COUNT(*) AS c FROM", ident))
                cur.execute(count_sql)
                row = cur.fetchone()
                counts[tbl] = int(row["c"] or 0) if row else 0
        return counts

    def get_server_version(self) -> str:
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute("SELECT VERSION() AS ver")
            row = cur.fetchone()
        return str(row["ver"]) if row and row.get("ver") else "MySQL"

    def reset_auto_increment(self, table: str, next_id: int) -> None:
        physical = resolve_table_name(table, self.prefix, shared_tables=self.shared_tables)
        ident = quote_identifier(physical, "mysql")
        safe_next = max(1, int(next_id))
        alter_sql = " ".join(("ALTER TABLE", ident, "AUTO_INCREMENT =", str(safe_next)))
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(alter_sql)
        self.conn.commit()

    def consolidate_legacy_prefixed_vmails(self) -> dict[str, int]:
        """Atomically moves rows from legacy `<prefix>_vmail*` tables into shared unprefixed `vmail*` tables.

        Runs idempotently on startup when `mysql_shared_vmail=True`. Each legacy radio prefix is
        copied via `INSERT IGNORE` (deduplicated by `guid` / `vmail_guid`), verified for 100% key
        parity inside the same transaction, and then cleared from the legacy table so subsequently
        deleted VMails cannot resurrect on future restarts.
        """
        if "vmail" not in self.shared_tables:
            return {}
        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT table_name AS tbl_name FROM information_schema.tables WHERE table_schema = %s",
                (self.db_config.mysql_database,),
            )
            all_tables = {str(r["tbl_name"]) for r in (cur.fetchall() or [])}

        legacy_vmail_tables = sorted(t for t in all_tables if _is_legacy_vmail_table(t))
        consolidated: dict[str, int] = {}

        for legacy_vmail_tbl in legacy_vmail_tables:
            legacy_prefix = legacy_vmail_tbl[: -len("vmail")]
            legacy_att_tbl = f"{legacy_prefix}vmail_attachment" if f"{legacy_prefix}vmail_attachment" in all_tables else ""
            legacy_job_tbl = f"{legacy_prefix}vmail_delivery_job" if f"{legacy_prefix}vmail_delivery_job" in all_tables else ""

            specs: list[tuple[str, str, str]] = [(legacy_vmail_tbl, "vmail", "guid")]
            if legacy_att_tbl:
                specs.append((legacy_att_tbl, "vmail_attachment", "guid"))
            if legacy_job_tbl:
                specs.append((legacy_job_tbl, "vmail_delivery_job", "vmail_guid"))

            # Pre-check row counts and column lists before opening the write transaction
            table_counts: dict[str, int] = {}
            src_cols_map: dict[str, set[str]] = {}
            with self.conn.cursor() as cur:
                for src_tbl, _dst_tbl, _key_col in specs:
                    src_ident = quote_identifier(src_tbl, "mysql")
                    cur.execute(" ".join(("SELECT COUNT(*) AS c FROM", src_ident)))
                    row = cur.fetchone()
                    table_counts[src_tbl] = int(row["c"] or 0) if row else 0
            if not any(table_counts.values()):
                continue
            for src_tbl, _dst_tbl, _key_col in specs:
                if table_counts.get(src_tbl, 0) > 0:
                    src_cols_map[src_tbl] = set(self._get_physical_table_columns(src_tbl))

            self.begin_transaction()
            try:
                with self.conn.cursor() as cur:
                    for src_tbl, dst_tbl, key_col in specs:
                        if table_counts.get(src_tbl, 0) <= 0:
                            continue
                        src_cols = src_cols_map.get(src_tbl, set())
                        copy_cols = [c for c in CANONICAL_COLUMNS[dst_tbl] if c != "id" and c in src_cols]
                        if not copy_cols or key_col not in copy_cols:
                            continue
                        src_ident = quote_identifier(src_tbl, "mysql")
                        dst_ident = quote_identifier(dst_tbl, "mysql")
                        key_ident = quote_identifier(key_col, "mysql")
                        cols_sql = ", ".join(quote_identifier(c, "mysql") for c in copy_cols)
                        order_clause = "ORDER BY `id` ASC" if "id" in src_cols else ""
                        insert_sql = " ".join(
                            (
                                "INSERT IGNORE INTO",
                                dst_ident,
                                "(",
                                cols_sql,
                                ") SELECT",
                                cols_sql,
                                "FROM",
                                src_ident,
                                order_clause,
                            )
                        )
                        cur.execute(insert_sql)
                        verify_sql = " ".join(
                            (
                                "SELECT COUNT(*) AS missing FROM",
                                src_ident,
                                "AS src LEFT JOIN",
                                dst_ident,
                                "AS dst ON",
                                "".join(("dst.", key_ident)),
                                "=",
                                "".join(("src.", key_ident)),
                                "WHERE",
                                "".join(("dst.", key_ident)),
                                "IS NULL",
                            )
                        )
                        cur.execute(verify_sql)
                        vrow = cur.fetchone()
                        missing = int(vrow["missing"] or 0) if vrow else 0
                        if missing > 0:
                            raise RuntimeError(
                                f"Shared VMail consolidation parity check failed for {src_tbl}: {missing} missing rows"
                            )

                    # Delete migrated rows only after ALL parity checks succeed inside the same transaction
                    for src_tbl, _dst_tbl, _key_col in reversed(specs):
                        if table_counts.get(src_tbl, 0) <= 0:
                            continue
                        src_ident = quote_identifier(src_tbl, "mysql")
                        cur.execute(" ".join(("DELETE FROM", src_ident)))

                self.commit()
                moved_vmails = table_counts.get(legacy_vmail_tbl, 0)
                consolidated[legacy_vmail_tbl] = moved_vmails
                logger.info(
                    "[DB] Consolidated %d VMail(s) from legacy table '%s' into shared 'vmail' mailbox",
                    moved_vmails,
                    legacy_vmail_tbl,
                )
            except Exception:
                self.rollback()
                raise

        return consolidated

    def ensure_shared_station_parameters(self) -> dict[str, str]:
        """Creates unprefixed `station_parameter` in prefixed MySQL deployments and backfills missing shared keys.

        For each key in `SHARED_STATION_PARAMETERS` (e.g. `carto_api_key`) that does not yet have a row
        in `station_parameter`, scans existing `<prefix>_parameter` tables for the most recently updated
        non-empty value and seeds `station_parameter` via `INSERT IGNORE` so every radio pod shares it.
        """
        if not self.prefix:
            return {}
        shared_ident = quote_identifier(SHARED_STATION_PARAMETER_TABLE, "mysql")
        create_sql = " ".join(
            (
                "CREATE TABLE IF NOT EXISTS",
                shared_ident,
                "(`name` VARCHAR(128) NOT NULL PRIMARY KEY, `value` MEDIUMTEXT, `update_time` VARCHAR(64) NOT NULL DEFAULT '')",
                "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci",
            )
        )
        select_existing_sql = " ".join(("SELECT `name` FROM", shared_ident))
        insert_seed_sql = " ".join(
            (
                "INSERT IGNORE INTO",
                shared_ident,
                "(`name`, `value`, `update_time`) VALUES (%s, %s, %s)",
            )
        )

        self._ensure_connection()
        with self.conn.cursor() as cur:
            cur.execute(create_sql)
            cur.execute(select_existing_sql)
            existing_names = {str(r["name"]) for r in (cur.fetchall() or []) if r.get("name")}
        self.conn.commit()

        missing_keys = sorted(k for k in SHARED_STATION_PARAMETERS if k not in existing_names)
        if not missing_keys:
            return {}

        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT table_name AS tbl_name FROM information_schema.tables WHERE table_schema = %s",
                (self.db_config.mysql_database,),
            )
            all_tables = {str(r["tbl_name"]) for r in (cur.fetchall() or [])}

        param_tables = sorted(t for t in all_tables if _is_legacy_parameter_table(t))
        if not param_tables:
            return {}

        seeded: dict[str, str] = {}
        for param_name in missing_keys:
            best_update_time = ""
            best_value = ""
            best_source = ""
            with self.conn.cursor() as cur:
                for tbl in param_tables:
                    src_ident = quote_identifier(tbl, "mysql")
                    sel_sql = " ".join(("SELECT `value`, `update_time` FROM", src_ident, "WHERE `name` = %s"))
                    try:
                        cur.execute(sel_sql, (param_name,))
                        row = cur.fetchone()
                    except Exception as exc:
                        logger.debug("Skipping legacy parameter table '%s' during shared backfill: %s", tbl, exc)
                        continue
                    if not row:
                        continue
                    val = str(row.get("value") or "").strip()
                    if not val:
                        continue
                    upd = str(row.get("update_time") or "").strip()
                    if not best_value or (upd, tbl) > (best_update_time, best_source):
                        best_value = val
                        best_update_time = upd
                        best_source = tbl
            if best_value:
                with self.conn.cursor() as cur:
                    cur.execute(insert_seed_sql, (param_name, best_value, best_update_time or utc_now_iso()))
                self.conn.commit()
                seeded[param_name] = best_source
                logger.info(
                    "[DB] Seeded shared station parameter '%s' in '%s' from '%s'",
                    param_name,
                    SHARED_STATION_PARAMETER_TABLE,
                    best_source,
                )
        return seeded

    def get_shared_station_parameter(self, name: str) -> tuple[bool, str]:
        """Reads a station-wide parameter from unprefixed `station_parameter` in prefixed MySQL mode."""
        if not self.prefix or name not in SHARED_STATION_PARAMETERS:
            return False, ""
        shared_ident = quote_identifier(SHARED_STATION_PARAMETER_TABLE, "mysql")
        sel_sql = " ".join(("SELECT `value` FROM", shared_ident, "WHERE `name` = %s"))
        for attempt in range(2):
            self._ensure_connection()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(sel_sql, (name,))
                    row = cur.fetchone()
                if row is None:
                    return False, ""
                return True, str(row.get("value") or "")
            except Exception as exc:
                if not self._in_tx and attempt == 0 and self._is_lost_connection(exc):
                    self.conn = self._connect_once()
                    continue
                raise
        return False, ""  # pragma: no cover

    def set_shared_station_parameter(
        self,
        name: str,
        value: str,
        update_time: str,
        *,
        autocommit: bool = True,
    ) -> None:
        """Persists a station-wide parameter into unprefixed `station_parameter` in prefixed MySQL mode."""
        if not self.prefix or name not in SHARED_STATION_PARAMETERS:
            return
        shared_ident = quote_identifier(SHARED_STATION_PARAMETER_TABLE, "mysql")
        upsert_sql = " ".join(
            (
                "REPLACE INTO",
                shared_ident,
                "(`name`, `value`, `update_time`) VALUES (%s, %s, %s)",
            )
        )
        for attempt in range(2):
            self._ensure_connection()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(upsert_sql, (name, value, update_time))
                if autocommit and not self._in_tx:
                    self.conn.commit()
                return
            except Exception as exc:
                if not self._in_tx and attempt == 0 and self._is_lost_connection(exc):
                    self.conn = self._connect_once()
                    continue
                raise

    def close(self) -> None:
        with suppress(Exception):
            self.conn.close()


# Type alias for versioned migration step callbacks: (db, now_iso) -> None
MigrationFunc = Callable[["XaracDatabase", str], None]


def _migrate_to_1620_body(db: XaracDatabase, now_iso: str) -> None:
    """Separates permanent `station_stream` from TTL-retained `datastream` and backfills VMails."""
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    legacy_rows = db._query_all_unlocked(
        """
        SELECT d.*, q.callsign AS qso_callsign, q.frequency AS qso_freq, q.band AS qso_band
        FROM datastream d
        LEFT JOIN qso q ON d.qso_guid != '' AND d.qso_guid = q.guid
        WHERE d.datastream_entry_type_id IN (1, 2, 4, 5, 6, 7)
        ORDER BY d.id ASC
        """
    )

    type_map: dict[int, tuple[str, str]] = {
        1: ("tx", "chat"),
        2: ("rx", "chat"),
        4: ("tx", "file"),
        5: ("rx", "file"),
        6: ("tx", "image"),
        7: ("rx", "image"),
    }
    for legacy in legacy_rows:
        etype = int(legacy["datastream_entry_type_id"])
        direction, category = type_map[etype]
        sender = str(legacy["callsign"] or "UNKNOWN").strip().upper() or "UNKNOWN"
        qso_call = str(legacy["qso_callsign"] or "").strip().upper()
        partner = sender if direction == "rx" else (qso_call or sender)
        cid = str(legacy["chat_id"] or legacy["guid"][:8]) if category == "chat" else ""
        created = str(legacy["creation_time"] or now_iso)
        read_status = 0 if (direction == "rx" and category == "chat" and created >= recent_cutoff) else 1
        db._execute_unlocked(
            """
            INSERT OR IGNORE INTO station_stream(
                guid, qso_guid, partner_callsign, sender_callsign, direction, category,
                subject, body, ref_guid, file_path, chat_id, reply_on_chat_id,
                reaction_id, reaction_time, read_status, frequency_hz, band, snr, creation_time
            )
            VALUES (?, ?, ?, ?, ?, ?, '', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                str(legacy["guid"]),
                str(legacy["qso_guid"] or ""),
                partner,
                sender,
                direction,
                category,
                str(legacy["entry"] or ""),
                str(legacy["file_path"] or ""),
                cid,
                str(legacy["reply_on_chat_id"] or ""),
                str(legacy["reaction_id"] or ""),
                str(legacy["reaction_time"] or ""),
                read_status,
                int(legacy["qso_freq"] or 0),
                str(legacy["qso_band"] or ""),
                created,
            ),
            autocommit=False,
        )

    # Remove migrated station rows so chats/files are never duplicated across tables
    db._execute_unlocked(
        "DELETE FROM datastream WHERE datastream_entry_type_id IN (1, 2, 4, 5, 6, 7)",
        autocommit=False,
    )

    # Purge legacy duplicate RF beacon/CQ/broadcast rows (canonically stored in cqframe / broadcast)
    db._execute_unlocked(
        """
        DELETE FROM datastream
        WHERE entry LIKE ?
           OR entry LIKE ?
           OR entry LIKE ?
        """,
        ("[RF BEACON]%", "[RF CQFRAME]%", "[RF BROADCAST%"),
        autocommit=False,
    )
    db._execute_unlocked(
        "UPDATE datastream SET chat_id = '' WHERE datastream_entry_type_id = 3 AND chat_id != ''",
        autocommit=False,
    )

    # Backfill non-draft VMails into station_stream as lightweight reference entries (zero payload duplication)
    folder_labels = {1: "Received", 2: "Sent", 3: "Queued in Outbox", 4: "Parked"}
    vmail_rows = db._query_all_unlocked("SELECT * FROM vmail WHERE folder_id IN (1, 2, 3, 4) ORDER BY id ASC")
    for vm in vmail_rows:
        fid = int(vm["folder_id"])
        recip_email = str(vm["recipient_email"] or "").strip()
        category = "email_gw" if recip_email else "vmail"
        direction = "rx" if fid in (1, 4) else "tx"
        sender = str(vm["from_callsign"] or "UNKNOWN").strip().upper() or "UNKNOWN"
        to_call = str(vm["to_callsign"] or "").strip().upper()
        via_call = str(vm["via_callsign"] or "").strip().upper()
        partner = sender if direction == "rx" else (via_call or to_call or recip_email.upper() or "EMAIL-GW")
        subj = str(vm["subject"] or "(No Subject)").strip() or "(No Subject)"
        raw_msg = str(vm["msg"] or "").strip().replace("\r\n", " ").replace("\n", " ")
        snippet = (raw_msg[:157] + "...") if len(raw_msg) > 160 else raw_msg
        status_lbl = folder_labels.get(fid, "VMail")
        dest_note = f" -> {recip_email}" if recip_email else (f" -> {to_call}" if to_call else "")
        body_text = f"[{status_lbl}{dest_note}] {snippet}" if snippet else f"[{status_lbl}{dest_note}]"
        read_status = int(vm["read_status"] or 0) if fid == 1 else 1
        created = str(vm["sent_received_time"] or vm["creation_time"] or now_iso)
        db._execute_unlocked(
            """
            INSERT OR IGNORE INTO station_stream(
                guid, qso_guid, partner_callsign, sender_callsign, direction, category,
                subject, body, ref_guid, file_path, chat_id, reply_on_chat_id,
                reaction_id, reaction_time, read_status, frequency_hz, band, snr, creation_time
            )
            VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, '', '', '', '', '', ?, 0, '', ?, ?)
            """,
            (
                str(uuid.uuid4()),
                partner,
                sender,
                direction,
                category,
                subj,
                body_text,
                str(vm["guid"]),
                read_status,
                str(vm["snr"] or ""),
                created,
            ),
            autocommit=False,
        )


def _migrate_to_1630_body(db: XaracDatabase, now_iso: str) -> None:
    """Idempotent v1630 migration: ensures `pathfinder_report` and `vmail_delivery_job` exist."""
    _ = now_iso
    if not (db._backend.table_exists("pathfinder_report") and db._backend.table_exists("vmail_delivery_job")):
        db._backend.init_ddl()


# Ordered registry of all post-1610 cross-dialect schema migrations.
# Future upgrades (1630+) append here and automatically run on both SQLite and prefixed MySQL tables.
SCHEMA_MIGRATIONS: tuple[tuple[int, str, MigrationFunc], ...] = (
    (1620, "Separate permanent station_stream from TTL datastream", _migrate_to_1620_body),
    (1630, "Add pathfinder_report and vmail_delivery_job tables", _migrate_to_1630_body),
)


class XaracDatabase:
    """Thread-safe dual-dialect (SQLite & MySQL/MariaDB) facade implementing all 25 XarAC tables."""

    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        *,
        db_config: DatabaseConfig | None = None,
        backend: DatabaseBackend | None = None,
        init_schema_now: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._tx_depth = 0

        if backend is not None:
            self._backend: DatabaseBackend = backend
            self._db_config = db_config or DatabaseConfig(
                backend=backend.dialect,
                mysql_prefix=backend.prefix if backend.dialect == "mysql" else "",
            )
        elif db_config is not None and db_config.backend == "mysql":
            valid_cfg = db_config.validated(require_mysql_fields=True)
            self._db_config = valid_cfg
            self._backend = MySQLBackend(valid_cfg)
        else:
            if db_path is None:
                raise ValueError("db_path is required when initializing SQLite XaracDatabase.")
            self._db_config = (db_config or DatabaseConfig(backend="sqlite")).validated()
            self._backend = SQLiteBackend(str(db_path))

        if init_schema_now:
            self.init_schema()

    @classmethod
    def from_config(
        cls,
        db_config: DatabaseConfig,
        *,
        data_dir: str,
        init_schema_now: bool = True,
    ) -> XaracDatabase:
        """Creates a `XaracDatabase` backed by MySQL or local SQLite (with legacy `VarAC.db` fallback)."""
        valid = db_config.validated()
        if valid.backend == "mysql":
            return cls(db_config=valid, init_schema_now=init_schema_now)

        resolved_path = resolve_sqlite_db_path(data_dir)
        primary_path = os.path.join(data_dir, "xarac.db")
        try:
            return cls(resolved_path, db_config=valid, init_schema_now=init_schema_now)
        except (sqlite3.DatabaseError, OSError) as exc:
            if resolved_path != primary_path:
                logger.error(
                    "Failed to initialize legacy database '%s' (%s); falling back to fresh '%s'.",
                    resolved_path,
                    exc,
                    primary_path,
                )
                return cls(primary_path, db_config=valid, init_schema_now=init_schema_now)
            raise

    @property
    def dialect(self) -> str:
        with self._lock:
            return self._backend.dialect

    @property
    def backend_type(self) -> str:
        return self.dialect

    @property
    def table_prefix(self) -> str:
        with self._lock:
            return self._backend.prefix

    @property
    def shared_tables(self) -> frozenset[str]:
        with self._lock:
            return getattr(self._backend, "shared_tables", frozenset())

    @property
    def db_path(self) -> str:
        with self._lock:
            return self._backend.db_path

    @property
    def db_config(self) -> DatabaseConfig:
        with self._lock:
            return self._db_config

    @property
    def _conn(self) -> Any:
        return self._backend.conn

    def swap_backend(self, new_backend: DatabaseBackend, new_config: DatabaseConfig) -> None:
        """Atomically swaps the active storage backend under `self._lock` and closes the old backend before releasing."""
        validated_cfg = new_config.validated()
        with self._lock:
            old_backend = self._backend
            self._backend = new_backend
            self._db_config = validated_cfg
            self._tx_depth = 0
            if old_backend is not new_backend:
                try:
                    old_backend.close()
                except Exception as exc:
                    logger.warning("Failed to close previous database backend cleanly: %s", exc)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Executes statements atomically across both SQLite (`BEGIN IMMEDIATE`) and MySQL (`START TRANSACTION`)."""
        with self._lock:
            is_outer = self._tx_depth == 0
            if is_outer:
                self._backend.begin_transaction()
            self._tx_depth += 1
            try:
                yield
                if is_outer:
                    self._backend.commit()
            except Exception:
                if is_outer:
                    self._backend.rollback()
                raise
            finally:
                self._tx_depth -= 1

    def _execute_unlocked(self, sql: str, params: Sequence[Any] = (), *, autocommit: bool | None = None) -> CursorResult:
        do_commit = (self._tx_depth == 0) if autocommit is None else autocommit
        return self._backend.execute(sql, params, autocommit=do_commit)

    def _query_all_unlocked(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self._backend.query_all(sql, params)

    def _query_one_unlocked(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return self._backend.query_one(sql, params)

    def init_schema(self) -> None:
        """Creates all 23 prefixed tables/indexes, seeds lookup tables, and runs pending schema migrations."""
        with self._lock:
            self._backend.init_ddl()
            now = utc_now_iso()
            with self.transaction():
                self._execute_unlocked(
                    "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (1610, ?)",
                    (now,),
                    autocommit=False,
                )
                for eid, name in [
                    (1, "Chat TX"),
                    (2, "Chat RX"),
                    (3, "System"),
                    (4, "File TX"),
                    (5, "File RX"),
                    (6, "Image TX"),
                    (7, "Image RX"),
                    (8, "Alert"),
                ]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO datastream_entry_type(id, name) VALUES (?, ?)",
                        (eid, name),
                        autocommit=False,
                    )
                for cid, name in [(1, "Beacon"), (2, "CQ"), (3, "Ping")]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO cqframe_type(id, name) VALUES (?, ?)",
                        (cid, name),
                        autocommit=False,
                    )
                for fid, name in [(1, "Inbox"), (2, "Sent"), (3, "Outbox"), (4, "Parking"), (5, "Drafts")]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO vmail_folder(id, name) VALUES (?, ?)",
                        (fid, name),
                        autocommit=False,
                    )
                for aid, name in [(1, "Beacon"), (2, "CQ"), (3, "Broadcast"), (4, "Datastream")]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO alert_source(id, name) VALUES (?, ?)",
                        (aid, name),
                        autocommit=False,
                    )
                for mid, name in [(1, "VMailRoute"), (2, "StatusSync")]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO cluster_message_type(id, name) VALUES (?, ?)",
                        (mid, name),
                        autocommit=False,
                    )
                for sid, name in [(1, "Pending"), (2, "Processed")]:
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO cluster_message_status(id, name) VALUES (?, ?)",
                        (sid, name),
                        autocommit=False,
                    )
                for b in DEFAULT_BAND_CALLING_FREQS:
                    self._execute_unlocked(
                        """
                        INSERT OR IGNORE INTO band_data(band, calling_freq_hz, lower_limit_hz, upper_limit_hz, default_mode)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            b["band"],
                            b["calling_freq_hz"],
                            b["lower_limit_hz"],
                            b["upper_limit_hz"],
                            b["default_mode"],
                        ),
                        autocommit=False,
                    )
            self.run_pending_migrations(now)
            if (
                self._backend.dialect == "mysql"
                and "vmail" in self.shared_tables
                and hasattr(self._backend, "consolidate_legacy_prefixed_vmails")
            ):
                self._backend.consolidate_legacy_prefixed_vmails()
            if (
                self._backend.dialect == "mysql"
                and self._backend.prefix
                and hasattr(self._backend, "ensure_shared_station_parameters")
            ):
                self._backend.ensure_shared_station_parameters()

    def get_schema_version(self) -> int:
        row = self.query_one("SELECT COALESCE(MAX(version), 0) AS ver FROM schema_version")
        return int(row["ver"] or 0) if row else 0

    def run_pending_migrations(self, now_iso: str | None = None) -> list[int]:
        """Applies all registered cross-dialect schema migrations newer than the DB's `schema_version`."""
        ts = now_iso or utc_now_iso()
        applied: list[int] = []
        with self._lock:
            current = self.get_schema_version()
            for version, desc, migration_fn in SCHEMA_MIGRATIONS:
                if current >= version:
                    continue
                with self.transaction():
                    locked_row = self._query_one_unlocked("SELECT COALESCE(MAX(version), 0) AS ver FROM schema_version")
                    locked_ver = int(locked_row["ver"] or 0) if locked_row else 0
                    if locked_ver >= version:
                        current = locked_ver
                        continue
                    logger.info(
                        "Applying XarAC schema migration v%d (%s) on %s (prefix=%r)...",
                        version,
                        desc,
                        self._backend.dialect,
                        self._backend.prefix,
                    )
                    migration_fn(self, ts)
                    self._execute_unlocked(
                        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?, ?)",
                        (version, ts),
                        autocommit=False,
                    )
                    current = version
                    applied.append(version)
        return applied

    def table_exists(self, table: str) -> bool:
        with self._lock:
            return self._backend.table_exists(table)

    def column_exists(self, table: str, column: str) -> bool:
        with self._lock:
            return self._backend.column_exists(table, column)

    def index_exists(self, table: str, index_name: str) -> bool:
        with self._lock:
            return self._backend.index_exists(table, index_name)

    def get_table_columns(self, table: str) -> list[str]:
        with self._lock:
            return self._backend.get_table_columns(table)

    def iter_table_batches(
        self,
        table: str,
        columns: Sequence[str],
        *,
        batch_size: int = 500,
        exclude_parameter_names: Sequence[str] = (),
    ) -> Iterator[list[tuple[Any, ...]]]:
        """Yields batches of row tuples from `table` ordered deterministically for lossless migration."""
        from xarac.db_schema import CANONICAL_COLUMNS

        allowed_cols = set(CANONICAL_COLUMNS[table])
        safe_cols = [c for c in columns if c in allowed_cols]
        if not safe_cols:
            return
        safe_batch = max(1, min(int(batch_size or 500), 5000))

        with self._lock:
            dialect = self._backend.dialect
            physical = resolve_table_name(table, self._backend.prefix, shared_tables=self.shared_tables)
            tbl_ident = quote_identifier(physical, dialect)
            col_list = ", ".join(quote_identifier(c, dialect) for c in safe_cols)
            order_col = "id" if "id" in safe_cols else safe_cols[0]
            order_ident = quote_identifier(order_col, dialect)

            params: list[Any] = []
            where_parts: list[str] = []
            if table == "parameter" and exclude_parameter_names:
                ph = ", ".join("?" for _ in exclude_parameter_names)
                where_parts.append(" ".join((quote_identifier("name", dialect), "NOT IN (", ph, ")")))
                params.extend(exclude_parameter_names)

            where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
            offset = 0
            while True:
                sql_parts = [
                    "SELECT",
                    col_list,
                    "FROM",
                    tbl_ident,
                    where_clause,
                    "ORDER BY",
                    order_ident,
                    "ASC LIMIT ? OFFSET ?",
                ]
                page_sql = " ".join(p for p in sql_parts if p)
                page_params = (*params, safe_batch, offset)
                rows = self._query_all_unlocked(page_sql, page_params)
                if not rows:
                    break
                yield [tuple(r.get(c) for c in safe_cols) for r in rows]
                if len(rows) < safe_batch:
                    break
                offset += len(rows)

    def get_table_row_counts(self) -> dict[str, int]:
        with self._lock:
            return self._backend.get_table_row_counts()

    def get_storage_diagnostics(self) -> dict[str, Any]:
        """Returns comprehensive non-secret status & row-count diagnostics for the active backend."""
        with self._lock:
            counts = self._backend.get_table_row_counts()
            schema_ver = self.get_schema_version()
            server_ver = self._backend.get_server_version()
            public_cfg = self._db_config.public_dict()
            return {
                **public_cfg,
                "active_backend": self._backend.dialect,
                "active_prefix": self._backend.prefix,
                "shared_tables": sorted(self.shared_tables),
                "sqlite_path": self._backend.db_path,
                "schema_version": schema_ver,
                "latest_schema_version": LATEST_SCHEMA_VERSION,
                "server_version": server_ver,
                "table_counts": counts,
                "total_rows": sum(counts.values()),
                "tables_total": len(CANONICAL_TABLES),
            }

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> CursorResult:
        with self._lock:
            return self._execute_unlocked(sql, params)

    def executemany(self, sql: str, param_rows: Sequence[Sequence[Any]]) -> int:
        with self._lock:
            return self._backend.executemany(sql, param_rows, autocommit=(self._tx_depth == 0))

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return self._query_all_unlocked(sql, params)

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            return self._query_one_unlocked(sql, params)

    def get_shared_station_parameter(self, name: str) -> tuple[bool, str]:
        """Reads a station-wide shared parameter when backed by prefixed MySQL; returns `(found, value)`."""
        if name not in SHARED_STATION_PARAMETERS:
            return False, ""
        with self._lock:
            if (
                self._backend.dialect == "mysql"
                and self._backend.prefix
                and hasattr(self._backend, "get_shared_station_parameter")
            ):
                return self._backend.get_shared_station_parameter(name)
        return False, ""

    def set_parameter(self, name: str, value: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._execute_unlocked(
                "INSERT OR REPLACE INTO parameter(name, value, update_time) VALUES (?, ?, ?)",
                (name, value, now),
            )
            if (
                name in SHARED_STATION_PARAMETERS
                and self._backend.dialect == "mysql"
                and self._backend.prefix
                and hasattr(self._backend, "set_shared_station_parameter")
            ):
                self._backend.set_shared_station_parameter(
                    name,
                    value,
                    now,
                    autocommit=(self._tx_depth == 0),
                )

    def get_parameter(self, name: str, default: str = "") -> str:
        found, shared_val = self.get_shared_station_parameter(name)
        if found:
            return shared_val
        row = self.query_one("SELECT value FROM parameter WHERE name = ?", (name,))
        return str(row["value"]) if row else default

    def upsert_contact(self, callsign: str, **fields: Any) -> dict[str, Any]:
        call = callsign.upper().strip()
        existing = self.query_one("SELECT * FROM contact WHERE callsign = ?", (call,))
        now = utc_now_iso()
        if not existing:
            guid = str(uuid.uuid4())
            self.execute(
                """
                INSERT INTO contact(guid, callsign, name, qth, locator, rig, power, antenna, email,
                                    age, profession, hobbies, callsign_tag, notes, favorite, is_blocked, time_added)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guid,
                    call,
                    fields.get("name", ""),
                    fields.get("qth", ""),
                    fields.get("locator", ""),
                    fields.get("rig", ""),
                    fields.get("power", ""),
                    fields.get("antenna", ""),
                    fields.get("email", ""),
                    fields.get("age", ""),
                    fields.get("profession", ""),
                    fields.get("hobbies", ""),
                    fields.get("callsign_tag", ""),
                    fields.get("notes", ""),
                    int(fields.get("favorite", 0)),
                    int(fields.get("is_blocked", 0)),
                    now,
                ),
            )
        else:
            allowed_cols = {
                "name",
                "qth",
                "locator",
                "rig",
                "power",
                "antenna",
                "email",
                "age",
                "profession",
                "hobbies",
                "callsign_tag",
                "notes",
                "favorite",
                "is_blocked",
            }
            for col, val in fields.items():
                if col in allowed_cols and val not in (None, ""):
                    if col == "name":
                        self.execute("UPDATE contact SET name = ? WHERE callsign = ?", (val, call))
                    elif col == "qth":
                        self.execute("UPDATE contact SET qth = ? WHERE callsign = ?", (val, call))
                    elif col == "locator":
                        self.execute("UPDATE contact SET locator = ? WHERE callsign = ?", (val, call))
                    elif col == "rig":
                        self.execute("UPDATE contact SET rig = ? WHERE callsign = ?", (val, call))
                    elif col == "power":
                        self.execute("UPDATE contact SET power = ? WHERE callsign = ?", (val, call))
                    elif col == "antenna":
                        self.execute("UPDATE contact SET antenna = ? WHERE callsign = ?", (val, call))
                    elif col == "email":
                        self.execute("UPDATE contact SET email = ? WHERE callsign = ?", (val, call))
                    elif col == "age":
                        self.execute("UPDATE contact SET age = ? WHERE callsign = ?", (val, call))
                    elif col == "profession":
                        self.execute("UPDATE contact SET profession = ? WHERE callsign = ?", (val, call))
                    elif col == "hobbies":
                        self.execute("UPDATE contact SET hobbies = ? WHERE callsign = ?", (val, call))
                    elif col == "callsign_tag":
                        self.execute("UPDATE contact SET callsign_tag = ? WHERE callsign = ?", (val, call))
                    elif col == "notes":
                        self.execute("UPDATE contact SET notes = ? WHERE callsign = ?", (val, call))
                    elif col == "favorite":
                        self.execute("UPDATE contact SET favorite = ? WHERE callsign = ?", (int(bool(val)), call))
                    elif col == "is_blocked":
                        self.execute("UPDATE contact SET is_blocked = ? WHERE callsign = ?", (int(bool(val)), call))
        return self.query_one("SELECT * FROM contact WHERE callsign = ?", (call,)) or {}

    def add_datastream_entry(
        self,
        entry_type_id: int,
        callsign: str,
        entry: str,
        qso_guid: str = "",
        file_path: str = "",
        chat_id: str = "",
        reply_on_chat_id: str = "",
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        cid = (chat_id or guid[:8]) if entry_type_id in (1, 2) else ""
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO datastream(guid, datastream_entry_type_id, qso_guid, callsign, entry,
                                   file_path, chat_id, reply_on_chat_id, creation_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guid, entry_type_id, qso_guid, callsign.upper(), entry, file_path, cid, reply_on_chat_id or "", now),
        )
        return self.query_one("SELECT * FROM datastream WHERE guid = ?", (guid,)) or {}

    def query_datastream(
        self,
        limit: int = 200,
        search: str = "",
        entry_type: int | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 200), 1000))
        clean_q = (search or "").strip()
        like = f"%{clean_q}%"
        if entry_type is not None and clean_q:
            rows = self.query_all(
                "SELECT * FROM datastream WHERE datastream_entry_type_id = ? AND (callsign LIKE ? OR entry LIKE ?) ORDER BY id DESC LIMIT ?",
                (int(entry_type), like, like, safe_limit),
            )
        elif entry_type is not None:
            rows = self.query_all(
                "SELECT * FROM datastream WHERE datastream_entry_type_id = ? ORDER BY id DESC LIMIT ?",
                (int(entry_type), safe_limit),
            )
        elif clean_q:
            rows = self.query_all(
                "SELECT * FROM datastream WHERE callsign LIKE ? OR entry LIKE ? ORDER BY id DESC LIMIT ?",
                (like, like, safe_limit),
            )
        else:
            rows = self.query_all(
                "SELECT * FROM datastream ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            )
        return list(reversed(rows))

    def add_station_entry(
        self,
        partner_callsign: str,
        sender_callsign: str,
        direction: str,
        category: str,
        body: str,
        *,
        qso_guid: str = "",
        subject: str = "",
        ref_guid: str = "",
        file_path: str = "",
        chat_id: str = "",
        reply_on_chat_id: str = "",
        read_status: int | None = None,
        frequency_hz: int = 0,
        band: str = "",
        snr: str = "",
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        clean_partner = (partner_callsign or "UNKNOWN").strip().upper() or "UNKNOWN"
        clean_sender = (sender_callsign or clean_partner).strip().upper() or clean_partner
        clean_dir = direction.strip().lower()
        clean_cat = category.strip().lower()
        cid = (chat_id or guid[:8]) if clean_cat == "chat" else ""
        if read_status is None:
            resolved_read = 0 if (clean_dir == "rx" and clean_cat in ("chat", "file", "image")) else 1
        else:
            resolved_read = 1 if read_status else 0
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO station_stream(
                guid, qso_guid, partner_callsign, sender_callsign, direction, category,
                subject, body, ref_guid, file_path, chat_id, reply_on_chat_id,
                reaction_id, reaction_time, read_status, frequency_hz, band, snr, creation_time
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?)
            """,
            (
                guid,
                qso_guid or "",
                clean_partner,
                clean_sender,
                clean_dir,
                clean_cat,
                subject or "",
                body,
                ref_guid or "",
                file_path or "",
                cid,
                reply_on_chat_id or "",
                resolved_read,
                int(frequency_hz or 0),
                band or "",
                snr or "",
                now,
            ),
        )
        row = self.query_one("SELECT * FROM station_stream WHERE guid = ?", (guid,)) or {}
        return self._decorate_station_row(row)

    def upsert_station_vmail_event(
        self,
        *,
        vmail_guid: str,
        partner_callsign: str,
        sender_callsign: str,
        direction: str,
        is_email_gw: bool,
        subject: str,
        body: str,
        read_status: int = 1,
        qso_guid: str = "",
        frequency_hz: int = 0,
        band: str = "",
        snr: str = "",
    ) -> dict[str, Any]:
        """Inserts or updates a single canonical station_stream reference row for a VMail/Email-GW guid."""
        clean_ref = (vmail_guid or "").strip()
        category = "email_gw" if is_email_gw else "vmail"
        clean_partner = (partner_callsign or "UNKNOWN").strip().upper() or "UNKNOWN"
        clean_sender = (sender_callsign or clean_partner).strip().upper() or clean_partner
        clean_dir = direction.strip().lower()
        clean_subj = (subject or "(No Subject)").strip() or "(No Subject)"
        now = utc_now_iso()
        with self.transaction():
            existing = self._query_one_unlocked(
                "SELECT guid FROM station_stream WHERE ref_guid = ? AND category IN ('vmail', 'email_gw')",
                (clean_ref,),
            )
            if existing:
                self._execute_unlocked(
                    """
                    UPDATE station_stream
                    SET partner_callsign = ?, sender_callsign = ?, direction = ?, category = ?,
                        subject = ?, body = ?, read_status = ?,
                        qso_guid = COALESCE(NULLIF(?, ''), qso_guid),
                        frequency_hz = CASE WHEN ? > 0 THEN ? ELSE frequency_hz END,
                        band = COALESCE(NULLIF(?, ''), band),
                        snr = COALESCE(NULLIF(?, ''), snr),
                        creation_time = ?
                    WHERE guid = ?
                    """,
                    (
                        clean_partner,
                        clean_sender,
                        clean_dir,
                        category,
                        clean_subj,
                        body,
                        1 if read_status else 0,
                        qso_guid or "",
                        int(frequency_hz or 0),
                        int(frequency_hz or 0),
                        band or "",
                        snr or "",
                        now,
                        str(existing["guid"]),
                    ),
                    autocommit=False,
                )
                target_guid = str(existing["guid"])
            else:
                target_guid = str(uuid.uuid4())
                self._execute_unlocked(
                    """
                    INSERT INTO station_stream(
                        guid, qso_guid, partner_callsign, sender_callsign, direction, category,
                        subject, body, ref_guid, file_path, chat_id, reply_on_chat_id,
                        reaction_id, reaction_time, read_status, frequency_hz, band, snr, creation_time
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', '', '', ?, ?, ?, ?, ?)
                    """,
                    (
                        target_guid,
                        qso_guid or "",
                        clean_partner,
                        clean_sender,
                        clean_dir,
                        category,
                        clean_subj,
                        body,
                        clean_ref,
                        1 if read_status else 0,
                        int(frequency_hz or 0),
                        band or "",
                        snr or "",
                        now,
                    ),
                    autocommit=False,
                )
        row = self.query_one("SELECT * FROM station_stream WHERE guid = ?", (target_guid,)) or {}
        return self._decorate_station_row(row)

    def delete_station_vmail_event(self, vmail_guid: str) -> None:
        clean_ref = (vmail_guid or "").strip()
        if clean_ref:
            self.execute(
                "DELETE FROM station_stream WHERE ref_guid = ? AND category IN ('vmail', 'email_gw')",
                (clean_ref,),
            )

    def mark_station_vmail_read(self, vmail_guid: str, is_read: bool = True) -> None:
        clean_ref = (vmail_guid or "").strip()
        if clean_ref:
            self.execute(
                "UPDATE station_stream SET read_status = ? WHERE ref_guid = ? AND category IN ('vmail', 'email_gw')",
                (1 if is_read else 0, clean_ref),
            )

    @staticmethod
    def _decorate_station_row(row: dict[str, Any]) -> dict[str, Any]:
        if not row:
            return row
        decorated = dict(row)
        decorated.setdefault("callsign", decorated.get("sender_callsign", ""))
        decorated.setdefault("entry", decorated.get("body", ""))
        return decorated

    def get_station_conversations(self, connected_callsign: str = "") -> list[dict[str, Any]]:
        """Returns grouped station conversations in a single JOIN query (zero N+1 queries)."""
        conn_up = (connected_callsign or "").strip().upper()
        rows = self.query_all(
            """
            SELECT
                agg.partner_callsign,
                agg.message_count,
                agg.unread_count,
                agg.last_time,
                last_row.category AS last_category,
                last_row.direction AS last_direction,
                last_row.subject AS last_subject,
                last_row.body AS last_body,
                last_row.creation_time AS last_row_time,
                COALESCE(c.name, '') AS contact_name,
                COALESCE(c.qth, '') AS contact_qth,
                COALESCE(c.locator, '') AS contact_locator
            FROM (
                SELECT
                    partner_callsign,
                    COUNT(*) AS message_count,
                    SUM(CASE WHEN direction = 'rx' AND category IN ('chat', 'file', 'image') AND COALESCE(read_status, 1) = 0 THEN 1 ELSE 0 END) AS unread_count,
                    MAX(id) AS last_id,
                    MAX(creation_time) AS last_time
                FROM station_stream
                GROUP BY partner_callsign
            ) AS agg
            JOIN station_stream AS last_row ON last_row.id = agg.last_id
            LEFT JOIN contact AS c ON c.callsign = agg.partner_callsign
            ORDER BY agg.last_id DESC
            """
        )
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            partner = str(row["partner_callsign"] or "").upper()
            if not partner:
                continue
            seen.add(partner)
            result.append(
                {
                    "partner_callsign": partner,
                    "name": str(row["contact_name"] or ""),
                    "qth": str(row["contact_qth"] or ""),
                    "locator": str(row["contact_locator"] or ""),
                    "message_count": int(row["message_count"] or 0),
                    "unread_count": int(row["unread_count"] or 0),
                    "last_category": str(row["last_category"] or "chat"),
                    "last_direction": str(row["last_direction"] or "rx"),
                    "last_subject": str(row["last_subject"] or ""),
                    "last_body": str(row["last_body"] or ""),
                    "last_time": str(row["last_row_time"] or row["last_time"] or ""),
                    "is_connected": bool(conn_up and partner == conn_up),
                }
            )
        if conn_up and conn_up not in seen:
            contact = self.query_one("SELECT name, qth, locator FROM contact WHERE callsign = ?", (conn_up,)) or {}
            result.insert(
                0,
                {
                    "partner_callsign": conn_up,
                    "name": contact.get("name", ""),
                    "qth": contact.get("qth", ""),
                    "locator": contact.get("locator", ""),
                    "message_count": 0,
                    "unread_count": 0,
                    "last_category": "session",
                    "last_direction": "sys",
                    "last_subject": "",
                    "last_body": "Connected — ready for P2P chat",
                    "last_time": utc_now_iso(),
                    "is_connected": True,
                },
            )
        elif conn_up:
            result.sort(key=lambda item: (0 if item["is_connected"] else 1))
        return result

    def get_station_messages(
        self,
        partner_callsign: str = "",
        category: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 100), 500))
        clean_partner = (partner_callsign or "").strip().upper()
        clean_cat = (category or "").strip().lower()
        if clean_partner and clean_cat:
            rows = self.query_all(
                "SELECT * FROM station_stream WHERE partner_callsign = ? AND category = ? ORDER BY id DESC LIMIT ?",
                (clean_partner, clean_cat, safe_limit),
            )
        elif clean_partner:
            rows = self.query_all(
                "SELECT * FROM station_stream WHERE partner_callsign = ? ORDER BY id DESC LIMIT ?",
                (clean_partner, safe_limit),
            )
        elif clean_cat:
            rows = self.query_all(
                "SELECT * FROM station_stream WHERE category = ? ORDER BY id DESC LIMIT ?",
                (clean_cat, safe_limit),
            )
        else:
            rows = self.query_all(
                "SELECT * FROM station_stream ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            )
        return [self._decorate_station_row(r) for r in reversed(rows)]

    def mark_conversation_read(self, partner_callsign: str) -> int:
        clean_partner = (partner_callsign or "").strip().upper()
        if not clean_partner:
            return 0
        cur = self.execute(
            """
            UPDATE station_stream
            SET read_status = 1
            WHERE partner_callsign = ?
              AND direction = 'rx'
              AND category IN ('chat', 'file', 'image')
              AND COALESCE(read_status, 1) = 0
            """,
            (clean_partner,),
        )
        return int(cur.rowcount or 0)

    def mark_all_conversations_read(self) -> int:
        cur = self.execute(
            """
            UPDATE station_stream
            SET read_status = 1
            WHERE direction = 'rx'
              AND category IN ('chat', 'file', 'image')
              AND COALESCE(read_status, 1) = 0
            """
        )
        return int(cur.rowcount or 0)

    def delete_station_conversation(self, partner_callsign: str) -> int:
        """Deletes all `station_stream` entries for a partner thread without touching `qso`, `contact`, or `vmail`."""
        clean_partner = (partner_callsign or "").strip().upper()
        if not clean_partner:
            return 0
        with self.transaction():
            cur = self._execute_unlocked(
                "DELETE FROM station_stream WHERE UPPER(TRIM(partner_callsign)) = ?",
                (clean_partner,),
                autocommit=False,
            )
            deleted = int(cur.rowcount or 0)
        return deleted

    def get_unread_chat_summary(self) -> dict[str, Any]:
        rows = self.query_all(
            """
            SELECT partner_callsign, COUNT(*) AS cnt
            FROM station_stream
            WHERE direction = 'rx'
              AND category IN ('chat', 'file', 'image')
              AND COALESCE(read_status, 1) = 0
            GROUP BY partner_callsign
            ORDER BY MAX(id) DESC
            """
        )
        partners = [{"callsign": str(r["partner_callsign"]), "count": int(r["cnt"] or 0)} for r in rows]
        total = sum(p["count"] for p in partners)
        return {"unread": total, "unread_partners": partners}

    def prune_expired_records(
        self,
        datastream_ttl_days: int = 14,
        cqframe_ttl_days: int = 30,
        vmail_job_ttl_days: int = 30,
    ) -> dict[str, int]:
        """Atomically prunes expired raw `datastream`, `cqframe`, `pathfinder_report`, and terminal `vmail_delivery_job` rows."""
        now = datetime.now(timezone.utc)
        ds_deleted = 0
        cq_deleted = 0
        pf_deleted = 0
        jobs_deleted = 0
        with self.transaction():
            if int(datastream_ttl_days or 0) > 0:
                ds_cutoff = (now - timedelta(days=int(datastream_ttl_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur = self._execute_unlocked(
                    "DELETE FROM datastream WHERE creation_time < ?",
                    (ds_cutoff,),
                    autocommit=False,
                )
                ds_deleted = int(cur.rowcount or 0)
            if int(vmail_job_ttl_days or 0) > 0:
                job_cutoff = (now - timedelta(days=int(vmail_job_ttl_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur_jobs = self._execute_unlocked(
                    """
                    DELETE FROM vmail_delivery_job
                    WHERE state IN ('delivered', 'parked', 'cancelled', 'failed')
                      AND updated_at < ?
                    """,
                    (job_cutoff,),
                    autocommit=False,
                )
                jobs_deleted = int(cur_jobs.rowcount or 0)
            if int(cqframe_ttl_days or 0) > 0:
                cq_cutoff = (now - timedelta(days=int(cqframe_ttl_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur = self._execute_unlocked(
                    "DELETE FROM cqframe WHERE creation_time < ?",
                    (cq_cutoff,),
                    autocommit=False,
                )
                cq_deleted = int(cur.rowcount or 0)
                cur_pf = self._execute_unlocked(
                    "DELETE FROM pathfinder_report WHERE creation_time < ?",
                    (cq_cutoff,),
                    autocommit=False,
                )
                pf_deleted = int(cur_pf.rowcount or 0)
        return {
            "datastream_deleted": ds_deleted,
            "cqframe_deleted": cq_deleted,
            "pathfinder_deleted": pf_deleted,
            "vmail_jobs_deleted": jobs_deleted,
        }

    def apply_reaction(self, chat_id: str, reaction_id: str) -> None:
        now = utc_now_iso()
        self.execute(
            "UPDATE station_stream SET reaction_id = ?, reaction_time = ? WHERE chat_id = ?",
            (reaction_id, now, chat_id),
        )
        self.execute(
            "UPDATE datastream SET reaction_id = ?, reaction_time = ? WHERE chat_id = ?",
            (reaction_id, now, chat_id),
        )

    def get_previous_chats(self, callsign: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.query_all(
            """
            SELECT * FROM station_stream
            WHERE partner_callsign = ? AND category = 'chat'
            ORDER BY id DESC LIMIT ?
            """,
            (callsign.upper(), limit),
        )
        return [self._decorate_station_row(r) for r in reversed(rows)]

    def create_qso(
        self,
        callsign: str,
        my_callsign: str,
        frequency: int,
        band: str,
        bandwidth: int,
        is_ping: bool = False,
        digipeater: str = "",
        me_away: bool = False,
        my_power: str = "",
        my_rig: str = "",
        my_antenna: str = "",
    ) -> str:
        qso_guid = str(uuid.uuid4())
        now = utc_now_iso()
        clean_call = callsign.split("/")[0].split("-")[0].upper()
        self.execute(
            """
            INSERT INTO qso(guid, starttime, frequency, band, bandwidth, callsign, my_callsign,
                            digipeater, my_power, my_rig, my_antenna, comments, created_at, is_ping,
                            clean_callsign, me_away_during_qso)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
            """,
            (
                qso_guid,
                now,
                frequency,
                band,
                bandwidth,
                callsign.upper(),
                my_callsign.upper(),
                digipeater,
                my_power or "50W",
                my_rig or "IC-7300",
                my_antenna or "Dipole",
                now,
                1 if is_ping else 0,
                clean_call,
                1 if me_away else 0,
            ),
        )
        return qso_guid

    def finalize_qso(
        self,
        qso_guid: str,
        snr_sent: str = "+00",
        snr_received: str = "+00",
        name: str = "",
        qth: str = "",
        locator: str = "",
        comments: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        self.execute(
            """
            UPDATE qso
            SET endtime = ?, snr_sent = ?, snr_received = ?, name = COALESCE(NULLIF(?, ''), name),
                qth = COALESCE(NULLIF(?, ''), qth), locator = COALESCE(NULLIF(?, ''), locator),
                comments = COALESCE(NULLIF(?, ''), comments)
            WHERE guid = ?
            """,
            (now, snr_sent, snr_received, name, qth, locator, comments, qso_guid),
        )
        return self.query_one("SELECT * FROM qso WHERE guid = ?", (qso_guid,)) or {}

    def record_snr_sample(self, qso_guid: str, direction: str, snr: int) -> None:
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO qso_snr_report(guid, qso_guid, direction, snr, sample_time, creation_time)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), qso_guid, direction.upper(), int(snr), now, now),
        )

    def add_cqframe(
        self,
        frame_type_id: int,
        from_callsign: str,
        band: str,
        frequency: int,
        bandwidth: int,
        snr: int,
        slot: int = 0,
        locator: str = "",
        data: str = "",
        is_emcomm: bool = False,
        is_email_gateway: bool = False,
        is_ai_gateway: bool = False,
        is_bbs: bool = False,
        vmail_parking_allowed: bool = False,
        is_scanning: bool = False,
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO cqframe(guid, cqframe_time, cqframe_type_id, from_callsign, band, frequency,
                                bandwidth, snr, slot, locator, data, is_emcomm, is_email_gateway,
                                is_ai_gateway, is_bbs, creation_time, vmail_parking_allowed, is_scanning)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guid,
                now,
                frame_type_id,
                from_callsign.upper(),
                band,
                frequency,
                bandwidth,
                snr,
                slot,
                locator,
                data,
                1 if is_emcomm else 0,
                1 if is_email_gateway else 0,
                1 if is_ai_gateway else 0,
                1 if is_bbs else 0,
                now,
                1 if vmail_parking_allowed else 0,
                1 if is_scanning else 0,
            ),
        )
        return self.query_one("SELECT * FROM cqframe WHERE guid = ?", (guid,)) or {}

    def add_broadcast(
        self,
        from_callsign: str,
        to_callsign: str,
        via_callsign: str,
        band: str,
        frequency: int,
        snr: int,
        message: str,
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO broadcast(guid, broadcast_time, from_callsign, to_callsign, via_callsign,
                                  band, frequency, snr, broadcast_message, creation_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guid, now, from_callsign.upper(), to_callsign.upper(), via_callsign.upper(), band, frequency, snr, message, now),
        )
        return self.query_one("SELECT * FROM broadcast WHERE guid = ?", (guid,)) or {}

    def add_alert(
        self,
        source_id: int,
        from_callsign: str,
        to_callsign: str,
        band: str,
        frequency: int,
        snr: int,
        matched_tag: str,
        message: str,
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        now = utc_now_iso()
        self.execute(
            """
            INSERT INTO alert(guid, alert_time, alert_source_id, from_callsign, to_callsign,
                              band, frequency, snr, matched_tag, message, is_archived, creation_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (guid, now, source_id, from_callsign.upper(), to_callsign.upper(), band, frequency, snr, matched_tag, message, now),
        )
        return self.query_one("SELECT * FROM alert WHERE guid = ?", (guid,)) or {}

    def add_pathfinder_report(
        self,
        *,
        source: str,
        target_callsign: str,
        relay_callsign: str,
        band: str = "20m",
        frequency: int = 14105000,
        snr: int = 0,
        rx_snr: int = 0,
        age_hours: int = 0,
        direct: bool = False,
        target_locator: str = "",
        relay_locator: str = "",
        observed_time: str = "",
    ) -> dict[str, Any]:
        """Persists an RF Path Finder or PSKReporter hearing report with short-window deduplication."""
        clean_src = str(source or "rf_pathfinder").strip().lower()[:32]
        clean_target = str(target_callsign or "").strip().upper().split("/")[0].split("-")[0]
        clean_relay = str(relay_callsign or "").strip().upper().split("/")[0].split("-")[0]
        clean_band = str(band or "20m").strip().lower()
        now = utc_now_iso()
        obs_ts = str(observed_time or "").strip() or now
        if not clean_target or not clean_relay:
            return {}

        # Deduplicate identical source/target/relay/band observations with the same timestamp (or within 2 minutes)
        dedup_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = self.query_one(
            """
            SELECT * FROM pathfinder_report
            WHERE source = ? AND target_callsign = ? AND relay_callsign = ? AND band = ?
              AND (observed_time = ? OR creation_time >= ?)
            ORDER BY id DESC LIMIT 1
            """,
            (clean_src, clean_target, clean_relay, clean_band, obs_ts, dedup_cutoff),
        )
        if existing:
            self.execute(
                """
                UPDATE pathfinder_report
                SET snr = ?, rx_snr = ?, age_hours = ?, direct = ?,
                    target_locator = COALESCE(NULLIF(?, ''), target_locator),
                    relay_locator = COALESCE(NULLIF(?, ''), relay_locator),
                    observed_time = ?
                WHERE id = ?
                """,
                (
                    int(snr),
                    int(rx_snr),
                    max(0, int(age_hours)),
                    1 if direct else 0,
                    str(target_locator or "").strip().upper(),
                    str(relay_locator or "").strip().upper(),
                    obs_ts,
                    int(existing["id"]),
                ),
            )
            return self.query_one("SELECT * FROM pathfinder_report WHERE id = ?", (int(existing["id"]),)) or existing

        guid = str(uuid.uuid4())
        self.execute(
            """
            INSERT INTO pathfinder_report(
                guid, observed_time, source, target_callsign, relay_callsign,
                band, frequency, snr, rx_snr, age_hours, direct,
                target_locator, relay_locator, creation_time
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guid,
                obs_ts,
                clean_src,
                clean_target,
                clean_relay,
                clean_band,
                int(frequency or 0),
                int(snr),
                int(rx_snr),
                max(0, int(age_hours)),
                1 if direct else 0,
                str(target_locator or "").strip().upper(),
                str(relay_locator or "").strip().upper(),
                now,
            ),
        )
        return self.query_one("SELECT * FROM pathfinder_report WHERE guid = ?", (guid,)) or {}

    def get_pathfinder_reports(
        self,
        *,
        target_callsign: str = "",
        relay_callsign: str = "",
        sources: Sequence[str] | None = None,
        max_age_hours: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Queries persisted RF Path Finder & PSKReporter hearing reports using static parameterized SQL."""
        clean_t = str(target_callsign or "").strip().upper().split("/")[0].split("-")[0]
        clean_r = str(relay_callsign or "").strip().upper().split("/")[0].split("-")[0]
        cutoff = ""
        if max_age_hours is not None and int(max_age_hours) > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=int(max_age_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
        safe_limit = max(1, min(int(limit or 100), 1000))
        fetch_limit = min(2000, safe_limit * 3) if sources else safe_limit
        rows = self.query_all(
            """
            SELECT * FROM pathfinder_report
            WHERE (? = '' OR target_callsign = ?)
              AND (? = '' OR relay_callsign = ?)
              AND (? = '' OR observed_time >= ?)
            ORDER BY observed_time DESC, id DESC
            LIMIT ?
            """,
            (clean_t, clean_t, clean_r, clean_r, cutoff, cutoff, fetch_limit),
        )
        if sources:
            src_set = {str(s).strip().lower() for s in sources if str(s).strip()}
            if src_set:
                rows = [r for r in rows if str(r.get("source") or "").strip().lower() in src_set]
        return rows[:safe_limit]

    def upsert_vmail_delivery_job(
        self,
        *,
        vmail_guid: str,
        target_callsign: str = "",
        recipient_email: str = "",
        state: str = "pending",
        watch_band: str = "",
        watch_freq_hz: int = 0,
        watch_started_at: str = "",
        watch_expires_at: str = "",
        chosen_relay: str = "",
        relay_candidates_json: str = "[]",
        direct_attempts: int = 0,
        relay_attempts: int = 0,
        tried_relays_json: str = "[]",
        last_error: str = "",
        last_event: str = "",
    ) -> dict[str, Any]:
        """Creates or updates the persistent hands-off delivery job for a VMail."""
        vguid = str(vmail_guid or "").strip()
        if not vguid:
            return {}
        now = utc_now_iso()
        existing = self.query_one("SELECT * FROM vmail_delivery_job WHERE vmail_guid = ?", (vguid,))
        if existing:
            self.execute(
                """
                UPDATE vmail_delivery_job
                SET target_callsign = ?, recipient_email = ?, state = ?,
                    watch_band = ?, watch_freq_hz = ?, watch_started_at = ?, watch_expires_at = ?,
                    chosen_relay = ?, relay_candidates_json = ?, direct_attempts = ?,
                    relay_attempts = ?, tried_relays_json = ?, last_error = ?,
                    last_event = ?, updated_at = ?
                WHERE vmail_guid = ?
                """,
                (
                    str(target_callsign or "").strip().upper(),
                    str(recipient_email or "").strip(),
                    str(state or "pending").strip().lower(),
                    str(watch_band or "").strip().lower(),
                    int(watch_freq_hz or 0),
                    str(watch_started_at or ""),
                    str(watch_expires_at or ""),
                    str(chosen_relay or "").strip().upper(),
                    str(relay_candidates_json or "[]"),
                    max(0, int(direct_attempts or 0)),
                    max(0, int(relay_attempts or 0)),
                    str(tried_relays_json or "[]"),
                    str(last_error or ""),
                    str(last_event or ""),
                    now,
                    vguid,
                ),
            )
            return self.query_one("SELECT * FROM vmail_delivery_job WHERE vmail_guid = ?", (vguid,)) or {}

        guid = str(uuid.uuid4())
        self.execute(
            """
            INSERT INTO vmail_delivery_job(
                guid, vmail_guid, target_callsign, recipient_email, state,
                watch_band, watch_freq_hz, watch_started_at, watch_expires_at,
                chosen_relay, relay_candidates_json, direct_attempts, relay_attempts,
                tried_relays_json, last_error, last_event, updated_at, creation_time
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guid,
                vguid,
                str(target_callsign or "").strip().upper(),
                str(recipient_email or "").strip(),
                str(state or "pending").strip().lower(),
                str(watch_band or "").strip().lower(),
                int(watch_freq_hz or 0),
                str(watch_started_at or ""),
                str(watch_expires_at or ""),
                str(chosen_relay or "").strip().upper(),
                str(relay_candidates_json or "[]"),
                max(0, int(direct_attempts or 0)),
                max(0, int(relay_attempts or 0)),
                str(tried_relays_json or "[]"),
                str(last_error or ""),
                str(last_event or ""),
                now,
                now,
            ),
        )
        return self.query_one("SELECT * FROM vmail_delivery_job WHERE vmail_guid = ?", (vguid,)) or {}

    def get_vmail_delivery_job(self, vmail_guid: str) -> dict[str, Any] | None:
        vguid = str(vmail_guid or "").strip()
        if not vguid:
            return None
        return self.query_one("SELECT * FROM vmail_delivery_job WHERE vmail_guid = ?", (vguid,))

    def list_vmail_delivery_jobs(self, states: Sequence[str] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 100), 500))
        if states:
            clean_set = {str(s).strip().lower() for s in states if str(s).strip()}
            if clean_set:
                rows = self.query_all("SELECT * FROM vmail_delivery_job ORDER BY id ASC LIMIT ?", (500,))
                return [r for r in rows if str(r.get("state") or "").strip().lower() in clean_set][:safe_limit]
        return self.query_all("SELECT * FROM vmail_delivery_job ORDER BY id DESC LIMIT ?", (safe_limit,))

    def delete_vmail_delivery_job(self, vmail_guid: str) -> bool:
        vguid = str(vmail_guid or "").strip()
        if not vguid:
            return False
        cur = self.execute("DELETE FROM vmail_delivery_job WHERE vmail_guid = ?", (vguid,))
        return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._backend.close()
