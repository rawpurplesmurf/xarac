"""Comprehensive offline unit & API tests for dual-dialect SQLite/MySQL storage, prefixing, migrations & TLS bootstrap."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from xarac.config import StationConfig, read_carto_api_key_from_env_or_files
from xarac.db import (
    MySQLBackend,
    XaracDatabase,
    _is_legacy_parameter_table,
    _is_legacy_vmail_table,
    _normalize_row,
)
from xarac.db_config import (
    DatabaseConfig,
    get_db_config_path,
    load_database_config,
    normalize_table_prefix,
    save_database_config,
)
from xarac.db_migrator import copy_all_tables, inspect_mysql_target, migrate_storage
from xarac.db_schema import (
    CANONICAL_TABLES,
    LATEST_SCHEMA_VERSION,
    SHARED_STATION_PARAMETERS,
    SHARED_STATION_PARAMETER_TABLE,
    SHARED_VMAIL_TABLES,
    render_mysql_ddl_statements,
    render_sqlite_ddl,
    resolve_table_name,
    rewrite_sql,
)
from xarac.session_engine import XaracSessionEngine
from xarac.tls_config import load_persisted_tls_settings


class _FakePyMySQLCursor:
    """Offline PyMySQL DictCursor shim backed by SQLite so full MySQLBackend & migrator logic runs deterministically."""

    def __init__(self, fake_conn: _FakePyMySQLConnection) -> None:
        self._fake_conn = fake_conn
        self._rows: list[dict[str, Any]] = []
        self._idx = 0
        self.rowcount = 0
        self.lastrowid: int | None = None

    def __enter__(self) -> _FakePyMySQLCursor:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    @staticmethod
    def _adapt_mysql_sql(sql: str) -> str:
        s = sql.strip()
        # Strip MySQL CREATE TABLE clauses for SQLite execution
        if re.match(r"^CREATE\s+TABLE\b", s, re.IGNORECASE):
            s = re.sub(r"ENGINE\s*=\s*InnoDB[^;]*$", "", s, flags=re.IGNORECASE)
            s = re.sub(r"\bBIGINT\s+NOT\s+NULL\s+AUTO_INCREMENT\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.IGNORECASE)
            s = re.sub(r"\bAUTO_INCREMENT\b", "AUTOINCREMENT", s, flags=re.IGNORECASE)
            s = re.sub(r",\s*`_vmail_ref_uk`[\s\S]*?STORED", "", s, flags=re.IGNORECASE)
            s = re.sub(r",\s*UNIQUE\s+KEY\s+`[^`]+`\s*\(`_vmail_ref_uk`\)", "", s, flags=re.IGNORECASE)
            s = re.sub(r",\s*UNIQUE\s+KEY\s+`[^`]+`\s*(\([^)]+\))", r", UNIQUE \1", s, flags=re.IGNORECASE)
            s = re.sub(r",\s*KEY\s+`[^`]+`\s*\([^)]+\)", "", s, flags=re.IGNORECASE)
            return s
        s = re.sub(r"\bINSERT\s+IGNORE\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.IGNORECASE)
        s = re.sub(r"\bREPLACE\s+INTO\b", "INSERT OR REPLACE INTO", s, flags=re.IGNORECASE)
        s = s.replace("%s", "?").replace("%%", "%")
        return s

    def execute(self, sql: str, args: Any = None) -> int:
        self._fake_conn.executed_sql.append(sql)
        if self._fake_conn.fail_next_execute_exc is not None:
            exc = self._fake_conn.fail_next_execute_exc
            self._fake_conn.fail_next_execute_exc = None
            raise exc

        stripped = sql.strip()
        upper = stripped.upper()

        if upper.startswith("SELECT VERSION()"):
            self._rows = [{"ver": "12.3.3-MariaDB-offline-test"}]
            self._idx = 0
            self.rowcount = 1
            return 1

        if "INFORMATION_SCHEMA.TABLES" in upper:
            if "TABLE_NAME AS TBL_NAME" in upper:
                rows = self._fake_conn.sqlite.execute(
                    "SELECT name AS tbl_name FROM sqlite_master WHERE type='table' ORDER BY name ASC"
                ).fetchall()
                self._rows = [{"tbl_name": r["tbl_name"]} for r in rows]
                self._idx = 0
                self.rowcount = len(self._rows)
                return self.rowcount
            tbl_name = args[1] if args and len(args) > 1 else ""
            row = self._fake_conn.sqlite.execute(
                "SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (tbl_name,),
            ).fetchone()
            self._rows = [{"ok": 1}] if row else []
            self._idx = 0
            self.rowcount = len(self._rows)
            return self.rowcount

        if "INFORMATION_SCHEMA.COLUMNS" in upper:
            tbl_name = args[1] if args and len(args) > 1 else ""
            rows = self._fake_conn.sqlite.execute(f'PRAGMA table_info("{tbl_name}")').fetchall()
            self._rows = [{"col_name": r["name"]} for r in rows]
            if tbl_name.endswith("station_stream") and self._rows:
                self._rows.append({"col_name": "_vmail_ref_uk"})
            self._idx = 0
            self.rowcount = len(self._rows)
            return self.rowcount

        if "INFORMATION_SCHEMA.STATISTICS" in upper:
            tbl_name = args[1] if args and len(args) > 1 else ""
            idx_name = args[2] if args and len(args) > 2 else ""
            row = self._fake_conn.sqlite.execute(
                "SELECT 1 AS ok FROM sqlite_master WHERE type='index' AND tbl_name=? AND name=? LIMIT 1",
                (tbl_name, idx_name),
            ).fetchone()
            self._rows = [{"ok": 1}] if row else []
            self._idx = 0
            self.rowcount = len(self._rows)
            return self.rowcount

        if upper.startswith("ALTER TABLE") and "AUTO_INCREMENT" in upper:
            self._rows = []
            self.rowcount = 0
            return 0

        if upper.startswith("CREATE TABLE") and self._fake_conn.deny_ddl:
            raise RuntimeError("ERROR 1142 (42000): CREATE command denied to user")

        adapted = self._adapt_mysql_sql(stripped)
        cur = self._fake_conn.sqlite.execute(adapted, tuple(args) if args else ())
        self.rowcount = int(cur.rowcount or 0)
        self.lastrowid = cur.lastrowid
        if cur.description:
            raw_rows = [dict(r) for r in cur.fetchall()]
            # Inject simulated generated column on station_stream to test stripping
            if "STATION_STREAM" in upper and upper.startswith("SELECT *"):
                for r in raw_rows:
                    r["_vmail_ref_uk"] = "vmail:fake" if r.get("category") == "vmail" else None
            self._rows = raw_rows
        else:
            self._rows = []
        self._idx = 0
        return self.rowcount

    def executemany(self, sql: str, seq_of_args: list[tuple[Any, ...]]) -> int:
        self._fake_conn.executed_sql.append(sql)
        adapted = self._adapt_mysql_sql(sql)
        cur = self._fake_conn.sqlite.executemany(adapted, seq_of_args)
        self.rowcount = int(cur.rowcount or 0)
        return self.rowcount

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None


class _FakePyMySQLConnection:
    """In-process fake PyMySQL connection backed by a shared SQLite file simulating a persistent MariaDB server."""

    def __init__(self, backing_file: str, *, deny_ddl: bool = False) -> None:
        self.backing_file = backing_file
        self.deny_ddl = deny_ddl
        self.sqlite = sqlite3.connect(backing_file, check_same_thread=False)
        self.sqlite.execute("PRAGMA synchronous = OFF")
        self.sqlite.execute("PRAGMA journal_mode = MEMORY")
        self.sqlite.row_factory = sqlite3.Row
        self.executed_sql: list[str] = []
        self.ping_count = 0
        self.closed = False
        self.fail_next_execute_exc: Exception | None = None

    def cursor(self) -> _FakePyMySQLCursor:
        return _FakePyMySQLCursor(self)

    def ping(self, reconnect: bool = True) -> None:
        self.ping_count += 1

    def begin(self) -> None:
        if not self.sqlite.in_transaction:
            self.sqlite.execute("BEGIN")

    def commit(self) -> None:
        self.sqlite.commit()

    def rollback(self) -> None:
        self.sqlite.rollback()

    def close(self) -> None:
        self.closed = True
        self.sqlite.close()


def _make_fake_mysql_backend_factory(
    server_file: Path,
    *,
    deny_ddl: bool = False,
    created_conns: list[_FakePyMySQLConnection] | None = None,
):
    def _factory(cfg: DatabaseConfig) -> MySQLBackend:
        valid = cfg.validated(require_mysql_fields=True)
        fake_conn = _FakePyMySQLConnection(str(server_file), deny_ddl=deny_ddl)
        if created_conns is not None:
            created_conns.append(fake_conn)
        with patch.object(MySQLBackend, "_connect_once", return_value=fake_conn):
            return MySQLBackend(valid, connect_attempts=1)

    return _factory


# ---------------------------------------------------------------------------
# 1. Prefix Normalization, Config Validation & 0600 Persistence
# ---------------------------------------------------------------------------
def test_prefix_normalization_and_validation() -> None:
    assert normalize_table_prefix("") == ""
    assert normalize_table_prefix("   ") == ""
    assert normalize_table_prefix("IC-705") == "ic_705_"
    assert normalize_table_prefix("IC-910") == "ic_910_"
    assert normalize_table_prefix("ic_705_") == "ic_705_"
    assert normalize_table_prefix("FT 991A!!") == "ft_991a_"
    assert normalize_table_prefix("___") == ""

    with pytest.raises(ValueError, match="exceeds maximum length"):
        normalize_table_prefix("a_very_long_radio_prefix_name_exceeding_limit")

    bad_cfg = DatabaseConfig(backend="mysql", mysql_host="bad host; drop", mysql_database="xarac", mysql_user="xarac")
    with pytest.raises(ValueError, match="hostname"):
        bad_cfg.validated()

    bad_db = DatabaseConfig(backend="mysql", mysql_host="mysql.local", mysql_database="xarac;DROP", mysql_user="xarac")
    with pytest.raises(ValueError, match="database name"):
        bad_db.validated()

    bad_port = DatabaseConfig(backend="mysql", mysql_host="mysql.local", mysql_port=99999, mysql_database="xarac", mysql_user="xarac")
    with pytest.raises(ValueError, match="port"):
        bad_port.validated()


def test_db_config_atomic_0600_persistence_and_password_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XARAC_DB_BACKEND", raising=False)
    monkeypatch.delenv("XARAC_DB_CONFIG_OVERRIDE", raising=False)

    default_cfg = load_database_config(str(tmp_path))
    assert default_cfg.backend == "sqlite"

    cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_port=3306,
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="xarac",
        mysql_password="super_secret_test_value",
        mysql_ssl=False,
    )
    saved_path = save_database_config(str(tmp_path), cfg)
    assert Path(saved_path) == get_db_config_path(str(tmp_path))
    mode = stat.S_IMODE(Path(saved_path).stat().st_mode)
    assert mode == 0o600

    loaded = load_database_config(str(tmp_path))
    assert loaded.backend == "mysql"
    assert loaded.mysql_prefix == "ic_705_"
    assert loaded.mysql_password == "super_secret_test_value"

    public = loaded.public_dict()
    assert "mysql_password" not in public
    assert public["mysql_password_set"] is True
    assert public["mysql_prefix"] == "ic_705_"

    # Env override takes precedence only when XARAC_DB_CONFIG_OVERRIDE=true
    monkeypatch.setenv("XARAC_DB_CONFIG_OVERRIDE", "true")
    monkeypatch.setenv("XARAC_DB_BACKEND", "sqlite")
    assert load_database_config(str(tmp_path)).backend == "sqlite"


# ---------------------------------------------------------------------------
# 2. SQL Rewriter, DDL Parity & Row Normalization
# ---------------------------------------------------------------------------
def test_sql_rewriter_prefixing_and_literal_safety() -> None:
    sql = (
        "SELECT COUNT(*) AS c FROM (SELECT callsign FROM qso UNION SELECT from_callsign FROM cqframe) "
        "AS combined_calls WHERE category IN ('vmail', 'email_gw') AND note LIKE ?"
    )
    rewritten = rewrite_sql(sql, dialect="mysql", prefix="IC-705", has_params=True)
    assert "FROM `ic_705_qso`" in rewritten
    assert "FROM `ic_705_cqframe`" in rewritten
    assert "('vmail', 'email_gw')" in rewritten  # string literal MUST NOT be prefixed
    assert "LIKE %s" in rewritten

    # Literal '%' inside SQL with parameters must be escaped to '%%' for PyMySQL
    like_sql = "DELETE FROM datastream WHERE entry LIKE '[RF BEACON]%' AND callsign = ?"
    rewritten_like = rewrite_sql(like_sql, dialect="mysql", prefix="IC-910", has_params=True)
    assert "DELETE FROM `ic_910_datastream`" in rewritten_like
    assert "'[RF BEACON]%%'" in rewritten_like
    assert "callsign = %s" in rewritten_like

    # INSERT OR IGNORE / INSERT OR REPLACE translation
    ins = rewrite_sql("INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (1610, ?)", dialect="mysql", prefix="ic_705_", has_params=True)
    assert ins.startswith("INSERT IGNORE INTO `ic_705_schema_version`")
    rep = rewrite_sql("INSERT OR REPLACE INTO parameter(name, value, update_time) VALUES (?, ?, ?)", dialect="mysql", prefix="ic_705_", has_params=True)
    assert rep.startswith("REPLACE INTO `ic_705_parameter`")

    # Unknown table name rejected by allowlist
    with pytest.raises(ValueError, match="Unknown XarAC table"):
        resolve_table_name("users; DROP TABLE qso", "ic_705_")


def test_mysql_and_sqlite_ddl_contain_all_25_prefixed_tables() -> None:
    sqlite_ddl = render_sqlite_ddl("IC-705")
    mysql_stmts = render_mysql_ddl_statements("IC-705")
    joined_mysql = "\n".join(mysql_stmts)

    assert len(mysql_stmts) == len(CANONICAL_TABLES) == 25
    for tbl in CANONICAL_TABLES:
        assert f"ic_705_{tbl}" in sqlite_ddl
        assert f"`ic_705_{tbl}`" in joined_mysql
    assert "LONGBLOB" in joined_mysql
    assert "_vmail_ref_uk" in joined_mysql
    assert "GENERATED ALWAYS AS" in joined_mysql
    assert "utf8mb4_unicode_ci" in joined_mysql


def test_normalize_row_strips_generated_cols_and_converts_decimal() -> None:
    raw = {
        "id": 1,
        "unread_count": Decimal("4"),
        "avg_snr": Decimal("2.5"),
        "_vmail_ref_uk": "vmail:abc",
        "body": "hello",
    }
    norm = _normalize_row(raw)
    assert "_vmail_ref_uk" not in norm
    assert norm["unread_count"] == 4 and isinstance(norm["unread_count"], int)
    assert norm["avg_snr"] == 2.5 and isinstance(norm["avg_snr"], float)


# ---------------------------------------------------------------------------
# 3. Full Dual-Radio Isolation & Bidirectional Migration (SQLite <-> MySQL)
# ---------------------------------------------------------------------------
def _seed_rich_station_data(db: XaracDatabase, radio_tag: str) -> dict[str, Any]:
    db.set_parameter("callsign", "K7NGS")
    db.set_parameter("rig", radio_tag)
    db.set_parameter("qth", f"Newington, CT ({radio_tag})")
    db.upsert_contact("W1AW", name="ARRL HQ", qth="Newington, CT", locator="FN31pr", notes=f"Heard on {radio_tag}")
    qso_guid = db.create_qso("W1AW", "K7NGS", 14105000, "20m", 2300, my_rig=radio_tag)
    db.finalize_qso(qso_guid, snr_sent="+04", snr_received="+06", name="ARRL", qth="CT", locator="FN31pr", comments="FB QSO")
    db.record_snr_sample(qso_guid, "SENT", 4)
    db.record_snr_sample(qso_guid, "RCVD", 6)
    db.add_datastream_entry(3, "K7NGS", f"[SYS] Booted {radio_tag}", qso_guid=qso_guid)
    db.add_station_entry("W1AW", "K7NGS", "tx", "chat", f"Hello from {radio_tag}!", qso_guid=qso_guid, frequency_hz=14105000, band="20m")
    db.add_station_entry("W1AW", "W1AW", "rx", "chat", "73 de W1AW", qso_guid=qso_guid, frequency_hz=14105000, band="20m")
    db.add_cqframe(1, "W1AW", "20m", 14105000, 500, 5, slot=0, locator="FN31pr", data="BEACON")
    db.add_broadcast("W1AW", "ALL", "", "20m", 14105000, 3, f"Broadcast seen by {radio_tag}")
    db.add_alert(2, "W1AW", "ALL", "20m", 14105000, 5, "@EMCOMM", f"Alert on {radio_tag}")

    vmail_guid = f"vm-{radio_tag.lower()}"
    db.execute(
        """
        INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                          to_callsign, subject, msg, read_status, has_attachment, attachment_size)
        VALUES (?, '2026-11-29T12:00:00Z', '2026-11-29T12:00:00Z', 1, 'W1AW', 'K7NGS', ?, ?, 0, 1, 8)
        """,
        (vmail_guid, f"Test VMail {radio_tag}", "Full body content with UTF-8: 73 Ø"),
    )
    att_blob = b"\x89PNG\r\n\x1a\n"
    db.execute(
        """
        INSERT INTO vmail_attachment(guid, vmail_guid, file_name, file_size, file_data, creation_time)
        VALUES (?, ?, 'card.png', ?, ?, '2026-11-29T12:00:00Z')
        """,
        (f"att-{radio_tag.lower()}", vmail_guid, len(att_blob), att_blob),
    )
    db.upsert_station_vmail_event(
        vmail_guid=vmail_guid,
        partner_callsign="W1AW",
        sender_callsign="W1AW",
        direction="rx",
        is_email_gw=False,
        subject=f"Test VMail {radio_tag}",
        body="[Received] Full body content",
        read_status=0,
    )
    return {"qso_guid": qso_guid, "vmail_guid": vmail_guid, "att_blob": att_blob}


def test_bidirectional_migration_and_two_radio_prefix_isolation(tmp_path: Path) -> None:
    """Tests IC-705 and IC-910 sharing one simulated MariaDB DB with complete prefix isolation + SQLite round-trip."""
    shared_mariadb_file = tmp_path / "shared_mariadb_xarac.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb_file)

    dir_705 = tmp_path / "data-ic705"
    dir_910 = tmp_path / "data-ic910"
    dir_705.mkdir()
    dir_910.mkdir()

    # IC-705 starts on legacy VarAC.db with rich data; IC-910 starts on xarac.db
    db_705 = XaracDatabase(dir_705 / "VarAC.db")
    seed_705 = _seed_rich_station_data(db_705, "IC-705")
    src_counts_705 = db_705.get_table_row_counts()

    db_910 = XaracDatabase(dir_910 / "xarac.db")
    _seed_rich_station_data(db_910, "IC-910")
    src_counts_910 = db_910.get_table_row_counts()

    cfg_705 = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_port=3306,
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="xarac",
        mysql_password="pw",
    )
    cfg_910 = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_port=3306,
        mysql_database="xarac",
        mysql_prefix="IC-910",
        mysql_user="xarac",
        mysql_password="pw",
    )

    # 1. Inspect empty MySQL target before migration
    probe_before = inspect_mysql_target(cfg_705, mysql_backend_factory=factory)
    assert probe_before["ok"] is True
    assert probe_before["normalized_prefix"] == "ic_705_"
    assert probe_before["privileges_ok"] is True
    assert probe_before["has_existing_data"] is False

    # 2. Migrate IC-705 SQLite (VarAC.db) -> MySQL (ic_705_*)
    res_705 = migrate_storage(db_705, cfg_705, data_dir=str(dir_705), mode="migrate", mysql_backend_factory=factory)
    assert res_705["ok"] is True
    assert res_705["direction"] == "sqlite_to_mysql"
    assert res_705["backup_path"] and Path(res_705["backup_path"]).is_file()
    assert res_705["verified_counts"] == src_counts_705
    assert db_705.dialect == "mysql"
    assert db_705.table_prefix == "ic_705_"
    assert db_705.get_schema_version() == LATEST_SCHEMA_VERSION

    # 3. Migrate IC-910 SQLite (xarac.db) -> SAME MySQL database (ic_910_*)
    res_910 = migrate_storage(db_910, cfg_910, data_dir=str(dir_910), mode="migrate", mysql_backend_factory=factory)
    assert res_910["ok"] is True
    assert res_910["verified_counts"] == src_counts_910
    assert db_910.dialect == "mysql"
    assert db_910.table_prefix == "ic_910_"

    # 4. Verify complete data isolation between IC-705 and IC-910 in the shared database
    assert db_705.get_parameter("rig") == "IC-705"
    assert db_910.get_parameter("rig") == "IC-910"
    db_910.upsert_contact("K7SPY", name="VHF Station")
    assert db_910.query_one("SELECT * FROM contact WHERE callsign = ?", ("K7SPY",)) is not None
    assert db_705.query_one("SELECT * FROM contact WHERE callsign = ?", ("K7SPY",)) is None

    # Verify binary BLOB attachment survived SQLite -> MySQL intact
    att_705 = db_705.query_one("SELECT file_data FROM vmail_attachment WHERE vmail_guid = ?", (seed_705["vmail_guid"],))
    assert att_705 is not None and att_705["file_data"] == seed_705["att_blob"]

    # Verify complex JOIN & analytics queries work on MySQL backend
    convs = db_705.get_station_conversations()
    assert len(convs) == 1 and convs[0]["partner_callsign"] == "W1AW"
    assert "_vmail_ref_uk" not in db_705.get_station_messages(partner_callsign="W1AW")[0]

    # Inspect now reports existing data for ic_705_
    probe_after = inspect_mysql_target(cfg_705, mysql_backend_factory=factory)
    assert probe_after["ok"] is True
    assert probe_after["has_existing_data"] is True
    assert len(probe_after["existing_tables"]) == 25

    # 5. Migrate IC-910 BACK to Local SQLite (MySQL -> SQLite) and verify newly added K7SPY contact persists!
    res_back = migrate_storage(
        db_910,
        DatabaseConfig(backend="sqlite"),
        data_dir=str(dir_910),
        mode="migrate",
    )
    assert res_back["ok"] is True
    assert res_back["direction"] == "mysql_to_sqlite"
    assert res_back["backup_path"] and Path(res_back["backup_path"]).is_file()
    assert db_910.dialect == "sqlite"
    assert db_910.db_path == str(dir_910 / "xarac.db")
    assert db_910.query_one("SELECT * FROM contact WHERE callsign = ?", ("K7SPY",)) is not None

    # Verify db_config.json cleared MySQL password when returning to SQLite while preserving non-secret host/prefix
    saved_910_cfg = load_database_config(str(dir_910))
    assert saved_910_cfg.backend == "sqlite"
    assert saved_910_cfg.mysql_host == "db.example.org"
    assert saved_910_cfg.mysql_prefix == "ic_910_"
    assert saved_910_cfg.mysql_password == ""

    # 6. Test `attach` mode: fresh empty SQLite attaches to existing ic_705_* MySQL without overwriting data!
    dir_attach = tmp_path / "data-attach"
    dir_attach.mkdir()
    db_attach = XaracDatabase(dir_attach / "xarac.db")
    res_attach = migrate_storage(db_attach, cfg_705, data_dir=str(dir_attach), mode="attach", mysql_backend_factory=factory)
    assert res_attach["ok"] is True
    assert res_attach["mode"] == "attach"
    assert db_attach.get_parameter("rig") == "IC-705"
    assert db_attach.query_one("SELECT * FROM contact WHERE callsign = ?", ("W1AW",)) is not None

    db_705.close()
    db_910.close()
    db_attach.close()


def test_mysql_inspect_privilege_failure_and_lost_connection_retry(tmp_path: Path) -> None:
    server_file = tmp_path / "priv_test.sqlite"
    denied_factory = _make_fake_mysql_backend_factory(server_file, deny_ddl=True)
    cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="readonly_user",
        mysql_password="pw",
    )
    res = inspect_mysql_target(cfg, mysql_backend_factory=denied_factory)
    assert res["ok"] is False
    assert res["privileges_ok"] is False
    assert "CREATE command denied" in res["error"]

    # Verify MySQLBackend transparently retries once on error code 2006 ("MySQL server has gone away")
    conns: list[_FakePyMySQLConnection] = []
    ok_factory = _make_fake_mysql_backend_factory(server_file, created_conns=conns)
    backend = ok_factory(cfg)
    db = XaracDatabase(backend=backend, db_config=cfg, init_schema_now=True)
    db.set_parameter("test_key", "alive")

    class _GoneAwayError(Exception):
        pass

    conns[0].fail_next_execute_exc = _GoneAwayError(2006, "MySQL server has gone away")
    replacement_conn = _FakePyMySQLConnection(str(server_file))
    with patch.object(backend, "_connect_once", return_value=replacement_conn):
        assert db.get_parameter("test_key") == "alive"
    db.close()


def test_migration_rejects_same_target_and_rolls_back_on_mismatch(tmp_path: Path) -> None:
    db = XaracDatabase(tmp_path / "xarac.db")
    with pytest.raises(ValueError, match="already the active database"):
        migrate_storage(db, DatabaseConfig(backend="sqlite"), data_dir=str(tmp_path), mode="migrate")

    # Seed pre-existing sentinel data on target; parity mismatch MUST roll back target completely
    target_db = XaracDatabase(tmp_path / "target.db")
    target_db.set_parameter("preexisting_sentinel", "must_survive_rollback")
    db.set_parameter("keep_me", "yes")
    with patch.object(target_db, "get_table_row_counts", return_value={t: 0 for t in CANONICAL_TABLES}):
        with pytest.raises(RuntimeError, match="Row count verification failed"):
            copy_all_tables(db, target_db)

    assert db.get_parameter("keep_me") == "yes"
    assert target_db.get_parameter("preexisting_sentinel") == "must_survive_rollback"
    assert target_db.get_parameter("keep_me") == ""
    db.close()
    target_db.close()


def test_concurrent_reads_and_writes_survive_live_backend_swap(tmp_path: Path) -> None:
    """Proves holding db._lock across migrate_storage/swap_backend prevents in-flight race errors."""
    import threading

    shared_mariadb_file = tmp_path / "concurrent_mariadb.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb_file)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = XaracDatabase(data_dir / "xarac.db")
    db.set_parameter("station_tag", "concurrent_ok")

    errors: list[Exception] = []
    stop_event = threading.Event()

    def _worker(worker_id: int) -> None:
        i = 0
        while not stop_event.is_set() and i < 40:
            try:
                val = db.get_parameter("station_tag")
                assert val == "concurrent_ok"
                db.set_parameter(f"worker_{worker_id}", str(i))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
                return
            i += 1

    threads = [threading.Thread(target=_worker, args=(wid,)) for wid in range(3)]
    for t in threads:
        t.start()

    cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="xarac",
        mysql_password="pw",
    )
    res = migrate_storage(db, cfg, data_dir=str(data_dir), mode="migrate", mysql_backend_factory=factory)
    assert res["ok"] is True
    assert db.dialect == "mysql"

    stop_event.set()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert db.get_parameter("station_tag") == "concurrent_ok"
    db.close()


def test_mysql_connect_retry_never_blocks_with_sleep(tmp_path: Path) -> None:
    """Ensures MySQLBackend._connect_with_retry never calls blocking time.sleep."""
    cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="xarac",
        mysql_password="pw",
    )
    with patch("time.sleep") as mock_sleep:
        with patch.object(MySQLBackend, "_connect_once", side_effect=OSError("unreachable")):
            with pytest.raises(OSError, match="unreachable"):
                MySQLBackend(cfg, connect_attempts=2)
    mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Pre-Boot TLS Settings Lookup on MySQL Backend
# ---------------------------------------------------------------------------
def test_tls_config_reads_persisted_settings_from_mysql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XARAC_TLS_ENABLED", raising=False)
    monkeypatch.delenv("XARAC_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("XARAC_TLS_KEYFILE", raising=False)

    cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="db.example.org",
        mysql_database="xarac",
        mysql_prefix="IC-705",
        mysql_user="xarac",
        mysql_password="pw",
    )
    save_database_config(str(tmp_path), cfg)

    fake_rows = [
        ("tls_enabled", "True"),
        ("tls_certfile", "/certs/server.crt"),
        ("tls_keyfile", "/certs/server.key"),
    ]
    with patch("xarac.tls_config._load_tls_rows_from_mysql", return_value=fake_rows):
        loaded = load_persisted_tls_settings(str(tmp_path))
    assert loaded["tls_enabled"] is True
    assert loaded["tls_certfile"] == "/certs/server.crt"
    assert loaded["tls_keyfile"] == "/certs/server.key"

    # Graceful fallback to env vars when MySQL is momentarily unreachable
    monkeypatch.setenv("XARAC_TLS_ENABLED", "true")
    monkeypatch.setenv("XARAC_TLS_CERTFILE", "/env/fallback.crt")
    with patch("xarac.tls_config._load_tls_rows_from_mysql", return_value=None):
        fallback = load_persisted_tls_settings(str(tmp_path))
    assert fallback["tls_enabled"] is True
    assert fallback["tls_certfile"] == "/env/fallback.crt"

    # Exercise _load_tls_rows_from_mysql directly via mocked pymysql.connect
    from xarac.tls_config import _load_tls_rows_from_mysql

    class _SimpleCursor:
        def execute(self, _sql: str) -> None:
            return None

        def fetchall(self) -> list[tuple[str, str]]:
            return [("tls_enabled", "True"), ("tls_certfile", "/certs/direct.crt")]

        def close(self) -> None:
            return None

    class _SimpleConn:
        def cursor(self) -> _SimpleCursor:
            return _SimpleCursor()

        def close(self) -> None:
            return None

    with patch("pymysql.connect", return_value=_SimpleConn()):
        direct_rows = _load_tls_rows_from_mysql(cfg)
    assert direct_rows == [("tls_enabled", "True"), ("tls_certfile", "/certs/direct.crt")]

    with patch("pymysql.connect", side_effect=OSError("connection refused")):
        assert _load_tls_rows_from_mysql(cfg) is None


# ---------------------------------------------------------------------------
# 5. REST API (/api/database/*) & Active-QSO 409 Guard
# ---------------------------------------------------------------------------
def test_database_rest_api_endpoints_and_active_qso_guard(tmp_path: Path) -> None:
    import xarac.main as main_mod

    shared_mariadb_file = tmp_path / "api_mariadb.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb_file)

    data_dir = tmp_path / "station"
    data_dir.mkdir()
    cfg = StationConfig(callsign="K7NGS", rig="IC-705", data_dir=str(data_dir))
    eng = XaracSessionEngine(config=cfg)
    _seed_rich_station_data(eng.db, "IC-705")

    orig_engine = main_mod.engine
    main_mod.engine = eng
    try:
        client = TestClient(main_mod.app)

        # GET /api/database/status
        st_resp = client.get("/api/database/status")
        assert st_resp.status_code == 200
        st_data = st_resp.json()
        assert st_data["active_backend"] == "sqlite"
        assert st_data["can_migrate"] is True
        assert st_data["table_counts"]["qso"] == 1
        assert "mysql_password" not in st_data

        # POST /api/database/test
        with patch("xarac.db_migrator.MySQLBackend", side_effect=lambda c, connect_attempts=1: factory(c)):
            test_resp = client.post(
                "/api/database/test",
                json={
                    "mysql_host": "db.example.org",
                    "mysql_port": 3306,
                    "mysql_database": "xarac",
                    "mysql_prefix": "IC-705",
                    "mysql_user": "xarac",
                    "mysql_password": "pw",
                },
            )
            assert test_resp.status_code == 200
            t_body = test_resp.json()
            assert t_body["ok"] is True
            assert t_body["normalized_prefix"] == "ic_705_"

            # Active CONNECTED QSO must block migration with HTTP 409
            eng.modem.state.link_state = "CONNECTED"
            blk_resp = client.post(
                "/api/database/migrate",
                json={
                    "target_backend": "mysql",
                    "mode": "migrate",
                    "mysql_host": "db.example.org",
                    "mysql_port": 3306,
                    "mysql_database": "xarac",
                    "mysql_prefix": "IC-705",
                    "mysql_user": "xarac",
                    "mysql_password": "pw",
                },
            )
            assert blk_resp.status_code == 409
            assert "CONNECTED" in blk_resp.json()["detail"]
            eng.modem.state.link_state = "DISCONNECTED"

            # Migrate SQLite -> MySQL via REST API
            mig_resp = client.post(
                "/api/database/migrate",
                json={
                    "target_backend": "mysql",
                    "mode": "migrate",
                    "mysql_host": "db.example.org",
                    "mysql_port": 3306,
                    "mysql_database": "xarac",
                    "mysql_prefix": "IC-705",
                    "mysql_user": "xarac",
                    "mysql_password": "pw",
                },
            )
            assert mig_resp.status_code == 200
            m_body = mig_resp.json()
            assert m_body["ok"] is True
            assert m_body["diagnostics"]["active_backend"] == "mysql"
            assert m_body["diagnostics"]["active_prefix"] == "ic_705_"

        # Verify /api/status and /api/analytics/stats work seamlessly on active MySQL backend
        full_status = client.get("/api/status").json()
        assert full_status["database"]["active_backend"] == "mysql"
        assert full_status["database"]["mysql_password_set"] is True
        assert "mysql_password" not in full_status["database"]
        stats = client.get("/api/analytics/stats").json()
        assert stats["total_qsos"] == 1
        assert stats["unique_callsigns"] >= 1

        # Migrate MySQL -> SQLite via REST API
        back_resp = client.post(
            "/api/database/migrate",
            json={"target_backend": "sqlite", "mode": "migrate"},
        )
        assert back_resp.status_code == 200
        assert back_resp.json()["diagnostics"]["active_backend"] == "sqlite"
        assert json.loads((data_dir / "db_config.json").read_text(encoding="utf-8"))["backend"] == "sqlite"
    finally:
        eng.db.close()
        main_mod.engine = orig_engine


# ---------------------------------------------------------------------------
# 6. Shared Station VMail Mailbox & Atomic Legacy Prefixed Consolidation
# ---------------------------------------------------------------------------
def test_shared_vmail_sql_rewriting_ddl_and_env_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Linear zero-regex legacy table detector accepts valid prefixes and rejects unsafe/oversized names
    assert _is_legacy_vmail_table("ic_705_vmail") is True
    assert _is_legacy_vmail_table("ft_991_vmail") is True
    assert _is_legacy_vmail_table("vmail") is False
    assert _is_legacy_vmail_table("_vmail") is False
    assert _is_legacy_vmail_table("___vmail") is False
    assert _is_legacy_vmail_table("BAD_CASE_vmail") is False
    assert _is_legacy_vmail_table(("a_" * 40) + "vmail") is False

    # Shared mailbox tables stay unprefixed while per-radio tables stay prefixed
    for tbl in SHARED_VMAIL_TABLES:
        assert resolve_table_name(tbl, "FT-991", shared_tables=SHARED_VMAIL_TABLES) == tbl
    assert resolve_table_name("qso", "FT-991", shared_tables=SHARED_VMAIL_TABLES) == "ft_991_qso"
    assert resolve_table_name("station_stream", "FT-991", shared_tables=SHARED_VMAIL_TABLES) == "ft_991_station_stream"
    assert (
        resolve_table_name("vmail_relay_notification", "FT-991", shared_tables=SHARED_VMAIL_TABLES)
        == "ft_991_vmail_relay_notification"
    )

    mixed_sql = (
        "SELECT v.guid, s.body FROM vmail v "
        "LEFT JOIN station_stream s ON s.ref_guid = v.guid "
        "WHERE v.folder_id = ? AND v.msg != 'SELECT * FROM vmail'"
    )
    rewritten = rewrite_sql(
        mixed_sql,
        dialect="mysql",
        prefix="FT-991",
        has_params=True,
        shared_tables=SHARED_VMAIL_TABLES,
    )
    assert "FROM `vmail` v" in rewritten
    assert "LEFT JOIN `ft_991_station_stream` s" in rewritten
    assert "'SELECT * FROM vmail'" in rewritten
    assert "%s" in rewritten

    ddl_all = "\n".join(render_mysql_ddl_statements("FT-991", shared_tables=SHARED_VMAIL_TABLES))
    assert "CREATE TABLE IF NOT EXISTS `vmail`" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `vmail_folder`" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `vmail_attachment`" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `vmail_delivery_job`" in ddl_all
    assert "UNIQUE KEY `uq_vmail_guid` (`guid`)" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `ft_991_qso`" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `ft_991_station_stream`" in ddl_all
    assert "CREATE TABLE IF NOT EXISTS `ft_991_vmail`" not in ddl_all

    # Environment default for MySQL pods is mysql_shared_vmail=True, overridable to False
    monkeypatch.setenv("XARAC_DB_BACKEND", "mysql")
    monkeypatch.setenv("XARAC_MYSQL_HOST", "mysql.example.local")
    monkeypatch.setenv("XARAC_MYSQL_DATABASE", "xarac")
    monkeypatch.setenv("XARAC_MYSQL_USER", "xarac")
    monkeypatch.setenv("XARAC_MYSQL_PREFIX", "FT-991")
    monkeypatch.delenv("XARAC_MYSQL_SHARED_VMAIL", raising=False)
    env_default = DatabaseConfig.from_env()
    assert env_default.mysql_shared_vmail is True

    monkeypatch.setenv("XARAC_MYSQL_SHARED_VMAIL", "false")
    env_disabled = DatabaseConfig.from_env()
    assert env_disabled.mysql_shared_vmail is False

    # Round-trip save/load in db_config.json preserves mysql_shared_vmail
    saved_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="FT-991",
        mysql_shared_vmail=True,
    )
    save_database_config(str(tmp_path), saved_cfg)
    reloaded = load_database_config(str(tmp_path))
    assert reloaded.mysql_shared_vmail is True
    assert reloaded.public_dict()["mysql_shared_vmail"] is True


def test_two_radios_share_vmail_mailbox_and_consolidate_legacy_tables(tmp_path: Path) -> None:
    shared_mariadb = tmp_path / "shared_vmail_mariadb.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb)

    # 1. Legacy isolated mode: IC-705 and FT-991 each have their own prefixed *_vmail tables
    ic705_legacy_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-705",
        mysql_shared_vmail=False,
    )
    ft991_legacy_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="FT-991",
        mysql_shared_vmail=False,
    )
    ic705_legacy = XaracDatabase(
        db_path=str(tmp_path / "ic705.db"),
        db_config=ic705_legacy_cfg,
        backend=factory(ic705_legacy_cfg),
    )
    ft991_legacy = XaracDatabase(
        db_path=str(tmp_path / "ft991.db"),
        db_config=ft991_legacy_cfg,
        backend=factory(ft991_legacy_cfg),
    )
    try:
        ic705_legacy.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status, has_attachment, attachment_size)
            VALUES ('vm-ic705-1', '2026-11-28T10:00:00Z', '2026-11-28T10:00:00Z', 1, 'W1AW', 'K7NGS',
                    'From IC-705', 'Hello from 40m', 1, 1, 5)
            """
        )
        ic705_legacy.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-shared-dup', '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z', 2, 'K7NGS', 'KD6HWZ',
                    'Sent from IC-705', 'Duplicate guid test', 1)
            """
        )
        ic705_legacy.execute(
            """
            INSERT INTO vmail_attachment(guid, vmail_guid, file_name, file_size, file_data, creation_time)
            VALUES ('att-1', 'vm-ic705-1', 'note.txt', 5, ?, '2026-11-28T10:00:00Z')
            """,
            (b"hello",),
        )
        ic705_legacy.execute(
            """
            INSERT INTO vmail_delivery_job(guid, vmail_guid, target_callsign, recipient_email, state,
                                           relay_candidates_json, tried_relays_json, last_error,
                                           last_event, updated_at, creation_time)
            VALUES ('job-1', 'vm-ic705-1', 'W1AW', '', 'delivered', '[]', '[]', '', 'ok',
                    '2026-11-28T10:00:00Z', '2026-11-28T10:00:00Z')
            """
        )
        ic705_qso_guid = ic705_legacy.create_qso("W1AW", "K7NGS", 7105000, "40m", 2300, my_rig="IC-705")

        # Delayed VMail: composed Dec 1, received Dec 9 (must sort newest-first by sent_received_time!)
        ft991_legacy.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-ft991-1', '2026-12-01T18:44:00Z', '2026-12-09T20:10:00Z', 1, 'KD6HWZ', 'K7NGS',
                    'Hung up again', 'Delayed arrival body', 1)
            """
        )
        ft991_legacy.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-shared-dup', '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z', 2, 'K7NGS', 'KD6HWZ',
                    'Sent from IC-705', 'Duplicate guid test', 1)
            """
        )
        ft991_qso_guid = ft991_legacy.create_qso("KD6HWZ", "K7NGS", 14105000, "20m", 2300, my_rig="FT-991")
    finally:
        ic705_legacy.close()
        ft991_legacy.close()

    # 2. Upgrade FT-991 to mysql_shared_vmail=True -> atomically consolidates BOTH legacy tables!
    ft991_shared_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="FT-991",
        mysql_shared_vmail=True,
    )
    ic705_shared_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-705",
        mysql_shared_vmail=True,
    )
    ft991_shared = XaracDatabase(
        db_path=str(tmp_path / "ft991.db"),
        db_config=ft991_shared_cfg,
        backend=factory(ft991_shared_cfg),
    )
    ic705_shared = XaracDatabase(
        db_path=str(tmp_path / "ic705.db"),
        db_config=ic705_shared_cfg,
        backend=factory(ic705_shared_cfg),
    )
    try:
        assert ft991_shared.shared_tables == SHARED_VMAIL_TABLES
        diag = ft991_shared.get_storage_diagnostics()
        assert diag["mysql_shared_vmail"] is True
        assert sorted(diag["shared_tables"]) == sorted(SHARED_VMAIL_TABLES)

        # Both radios now see all 3 deduplicated VMails, attachment, and delivery job
        ft_vmails = ft991_shared.query_all(
            "SELECT guid, folder_id FROM vmail "
            "ORDER BY COALESCE(NULLIF(sent_received_time, ''), creation_time) DESC, id DESC"
        )
        assert [r["guid"] for r in ft_vmails] == ["vm-ft991-1", "vm-shared-dup", "vm-ic705-1"]
        assert ic705_shared.query_one("SELECT COUNT(*) AS c FROM vmail")["c"] == 3
        assert ic705_shared.query_one("SELECT COUNT(*) AS c FROM vmail_attachment")["c"] == 1
        assert ic705_shared.query_one("SELECT COUNT(*) AS c FROM vmail_delivery_job")["c"] == 1

        # Radio-specific tables stay strictly isolated!
        assert [r["guid"] for r in ft991_shared.query_all("SELECT guid FROM qso")] == [ft991_qso_guid]
        assert [r["guid"] for r in ic705_shared.query_all("SELECT guid FROM qso")] == [ic705_qso_guid]

        # Composing a VMail on FT-991 is immediately visible on IC-705
        ft991_shared.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-live-shared', '2026-12-09T21:00:00Z', '2026-12-09T21:00:00Z', 3, 'K7NGS', 'N7ABC',
                    'Cross-radio outbox', 'Queued on FT-991, visible on IC-705', 0)
            """
        )
        assert ic705_shared.query_one("SELECT subject FROM vmail WHERE guid = ?", ("vm-live-shared",))["subject"] == (
            "Cross-radio outbox"
        )

        # Deleting a consolidated VMail must NOT resurrect on restart (legacy tables were cleared!)
        ft991_shared.execute("DELETE FROM vmail WHERE guid = ?", ("vm-ic705-1",))
        assert ft991_shared.query_one("SELECT COUNT(*) AS c FROM vmail")["c"] == 3
    finally:
        ft991_shared.close()
        ic705_shared.close()

    ft991_restarted = XaracDatabase(
        db_path=str(tmp_path / "ft991.db"),
        db_config=ft991_shared_cfg,
        backend=factory(ft991_shared_cfg),
    )
    try:
        guids_after_restart = {r["guid"] for r in ft991_restarted.query_all("SELECT guid FROM vmail")}
        assert "vm-ic705-1" not in guids_after_restart
        assert guids_after_restart == {"vm-ft991-1", "vm-shared-dup", "vm-live-shared"}
    finally:
        ft991_restarted.close()


def test_consolidate_legacy_vmails_rolls_back_on_error(tmp_path: Path) -> None:
    shared_mariadb = tmp_path / "rollback_mariadb.sqlite"
    conns: list[_FakePyMySQLConnection] = []
    factory = _make_fake_mysql_backend_factory(shared_mariadb, created_conns=conns)

    legacy_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-7300",
        mysql_shared_vmail=False,
    )
    legacy_db = XaracDatabase(
        db_path=str(tmp_path / "ic7300.db"),
        db_config=legacy_cfg,
        backend=factory(legacy_cfg),
    )
    try:
        legacy_db.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-safe-1', '2026-12-09T10:00:00Z', '2026-12-09T10:00:00Z', 1, 'W1AW', 'K7NGS',
                    'Must survive rollback', 'Important body', 0)
            """
        )
    finally:
        legacy_db.close()

    shared_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-7300",
        mysql_shared_vmail=True,
    )
    shared_backend = factory(shared_cfg)
    shared_conn = conns[-1]
    # Create shared tables first without running consolidation, then trigger a write failure during consolidation
    for ddl in render_mysql_ddl_statements("IC-7300", shared_tables=SHARED_VMAIL_TABLES):
        shared_backend.execute(ddl)
    shared_backend.commit()

    orig_execute = _FakePyMySQLCursor.execute

    def _fail_on_delete(self: _FakePyMySQLCursor, sql: str, args: Any = None) -> int:
        if sql.strip().upper().startswith("DELETE FROM `IC_7300_VMAIL`"):
            raise RuntimeError("simulated mid-consolidation failure")
        return orig_execute(self, sql, args)

    with patch.object(_FakePyMySQLCursor, "execute", _fail_on_delete):
        with pytest.raises(RuntimeError, match="simulated mid-consolidation failure"):
            shared_backend.consolidate_legacy_prefixed_vmails()

    # Rollback preserved legacy row and left shared table clean
    assert shared_conn.sqlite.execute("SELECT COUNT(*) FROM ic_7300_vmail").fetchone()[0] == 1
    assert shared_conn.sqlite.execute("SELECT COUNT(*) FROM vmail").fetchone()[0] == 0
    shared_backend.close()


def test_copy_all_tables_merges_shared_vmail_non_destructively(tmp_path: Path) -> None:
    shared_mariadb = tmp_path / "merge_migrate_mariadb.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb)

    src1 = XaracDatabase(db_path=str(tmp_path / "radio1.db"))
    src2 = XaracDatabase(db_path=str(tmp_path / "radio2.db"))
    try:
        src1.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-r1', '2026-12-08T10:00:00Z', '2026-12-08T10:00:00Z', 1, 'W1AW', 'K7NGS',
                    'Radio 1 VMail', 'From radio 1', 1)
            """
        )
        src2.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, subject, msg, read_status)
            VALUES ('vm-r2', '2026-12-09T10:00:00Z', '2026-12-09T10:00:00Z', 1, 'KD6HWZ', 'K7NGS',
                    'Radio 2 VMail', 'From radio 2', 0)
            """
        )
        cfg1 = DatabaseConfig(
            backend="mysql",
            mysql_host="mysql.example.local",
            mysql_database="xarac",
            mysql_user="xarac",
            mysql_prefix="IC-705",
            mysql_shared_vmail=True,
        )
        cfg2 = DatabaseConfig(
            backend="mysql",
            mysql_host="mysql.example.local",
            mysql_database="xarac",
            mysql_user="xarac",
            mysql_prefix="FT-991",
            mysql_shared_vmail=True,
        )
        dst1 = XaracDatabase(db_path=str(tmp_path / "m1.db"), db_config=cfg1, backend=factory(cfg1))
        dst2 = XaracDatabase(db_path=str(tmp_path / "m2.db"), db_config=cfg2, backend=factory(cfg2))
        try:
            copy_all_tables(src1, dst1)
            copy_all_tables(src2, dst2)
            merged_guids = {r["guid"] for r in dst2.query_all("SELECT guid FROM vmail")}
            assert merged_guids == {"vm-r1", "vm-r2"}
        finally:
            dst1.close()
            dst2.close()
    finally:
        src1.close()
        src2.close()


# ---------------------------------------------------------------------------
# 7. Shared Station CARTO API Key, Secret-File Loading & Blank-Overwrite Guard
# ---------------------------------------------------------------------------
def test_carto_api_key_secret_file_loading_and_blank_db_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CARTO_API_KEY", raising=False)
    monkeypatch.delenv("CARTO_API_KEY_FILE", raising=False)

    # Empty secret dirs return blank
    empty_dir = tmp_path / "empty_secrets"
    empty_dir.mkdir()
    assert read_carto_api_key_from_env_or_files(secret_dirs=(str(empty_dir),)) == ""

    # Mounted Kubernetes secret directory file lookup (CKV_K8S_35)
    map_secret_dir = tmp_path / "map_secrets"
    map_secret_dir.mkdir()
    (map_secret_dir / "CARTO_API_KEY").write_text("  mounted_secret_carto_key\n", encoding="utf-8")
    assert read_carto_api_key_from_env_or_files(secret_dirs=(str(empty_dir), str(map_secret_dir))) == (
        "mounted_secret_carto_key"
    )

    # Explicit CARTO_API_KEY_FILE takes precedence over secret_dirs
    explicit_file = tmp_path / "explicit_carto.key"
    explicit_file.write_text("explicit_file_carto_key\n", encoding="utf-8")
    monkeypatch.setenv("CARTO_API_KEY_FILE", str(explicit_file))
    assert read_carto_api_key_from_env_or_files(secret_dirs=(str(map_secret_dir),)) == "explicit_file_carto_key"

    # Environment variable takes highest precedence
    monkeypatch.setenv("CARTO_API_KEY", "  env_carto_key_123  ")
    assert read_carto_api_key_from_env_or_files(secret_dirs=(str(map_secret_dir),)) == "env_carto_key_123"

    # Stale blank `carto_api_key=""` in SQLite parameter table must NEVER clobber env/secret CARTO_API_KEY
    data_dir = tmp_path / "sqlite_guard"
    data_dir.mkdir()
    monkeypatch.setenv("XARAC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XARAC_RUNTIME_ENV_OVERRIDE", "true")
    monkeypatch.setenv("GRID_BUSTER_URL", "")
    monkeypatch.setenv("GRID_BUSTER_LOG_ENABLED", "false")
    seed_db = XaracDatabase(db_path=str(data_dir / "xarac.db"))
    seed_db.set_parameter("carto_api_key", "")
    seed_db.close()

    eng = XaracSessionEngine()
    try:
        assert eng.config.carto_api_key == "env_carto_key_123"
        # Runtime env override restores blank carto_api_key from passed fallback without redundant disk I/O
        eng.config.carto_api_key = ""
        overridden = eng.config.apply_runtime_env_overrides(carto_fallback="cached_fallback_key")
        assert "carto_api_key" in overridden
        assert eng.config.carto_api_key == "cached_fallback_key"

        # Fresh empty DB with no carto_api_key row also resolves CARTO_API_KEY from env/secret
        fresh_dir = tmp_path / "sqlite_fresh"
        fresh_dir.mkdir()
        monkeypatch.setenv("XARAC_DATA_DIR", str(fresh_dir))
        fresh_eng = XaracSessionEngine()
        try:
            assert fresh_eng.config.carto_api_key == "env_carto_key_123"
        finally:
            fresh_eng.db.close()
    finally:
        eng.db.close()


@pytest.mark.asyncio
async def test_shared_carto_api_key_backfill_sync_and_blank_save_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import xarac.main as main_mod

    monkeypatch.delenv("CARTO_API_KEY", raising=False)
    monkeypatch.delenv("CARTO_API_KEY_FILE", raising=False)
    monkeypatch.setenv("GRID_BUSTER_URL", "")
    monkeypatch.setenv("GRID_BUSTER_LOG_ENABLED", "false")

    # Linear zero-regex table validator excludes `station_parameter` itself
    assert _is_legacy_parameter_table("ic_705_parameter") is True
    assert _is_legacy_parameter_table("ft_991_parameter") is True
    assert _is_legacy_parameter_table(SHARED_STATION_PARAMETER_TABLE) is False
    assert _is_legacy_parameter_table("parameter") is False
    assert _is_legacy_parameter_table("BAD_parameter") is False
    assert "carto_api_key" in SHARED_STATION_PARAMETERS

    shared_mariadb = tmp_path / "shared_carto_mariadb.sqlite"
    factory = _make_fake_mysql_backend_factory(shared_mariadb)

    # Simulate legacy pre-upgrade state:
    # - ic_705_parameter has a valid saved CARTO key
    # - ic_910_parameter has a poison empty '' row from an unrelated Settings save
    # - ft_991_parameter has no carto_api_key row at all
    ic705_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-705",
        mysql_shared_vmail=True,
    )
    ic910_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="IC-910",
        mysql_shared_vmail=True,
    )
    ft991_cfg = DatabaseConfig(
        backend="mysql",
        mysql_host="mysql.example.local",
        mysql_database="xarac",
        mysql_user="xarac",
        mysql_prefix="FT-991",
        mysql_shared_vmail=True,
    )

    # Seed legacy per-radio tables directly before station_parameter exists
    b705 = factory(ic705_cfg)
    b705.init_ddl()
    b705.execute(
        "INSERT OR REPLACE INTO parameter(name, value, update_time) VALUES (?, ?, ?)",
        ("carto_api_key", "legacy_ic705_carto_key", "2026-11-28T01:08:39Z"),
    )
    b705.close()

    b910 = factory(ic910_cfg)
    b910.init_ddl()
    b910.execute(
        "INSERT OR REPLACE INTO parameter(name, value, update_time) VALUES (?, ?, ?)",
        ("carto_api_key", "", "2026-12-04T18:54:09Z"),
    )
    b910.close()

    # Boot FT-991 and IC-910 concurrently against the shared MySQL database
    ft991_db = XaracDatabase(db_path=str(tmp_path / "ft991.db"), db_config=ft991_cfg, backend=factory(ft991_cfg))
    ic910_db = XaracDatabase(db_path=str(tmp_path / "ic910.db"), db_config=ic910_cfg, backend=factory(ic910_cfg))
    ft991_eng = XaracSessionEngine(config=StationConfig(data_dir=str(tmp_path / "d_ft991")), db=ft991_db)
    ic910_eng = XaracSessionEngine(config=StationConfig(data_dir=str(tmp_path / "d_ic910")), db=ic910_db)
    orig_engine = main_mod.engine
    try:
        # Both FT-991 (no legacy row) and IC-910 (poison '' row) inherit ic_705's CARTO key automatically!
        assert ft991_eng.config.carto_api_key == "legacy_ic705_carto_key"
        assert ic910_eng.config.carto_api_key == "legacy_ic705_carto_key"
        assert ft991_db.get_parameter("carto_api_key") == "legacy_ic705_carto_key"

        # Updating CARTO key on FT-991 propagates to already-running IC-910 via TTL-cached API sync
        await ft991_eng.apply_config_updates({"carto_api_key": "  rotated_shared_carto_key  "})
        assert ft991_eng.config.carto_api_key == "rotated_shared_carto_key"

        main_mod.engine = ic910_eng
        client = TestClient(main_mod.app)
        # Within TTL window, cached value is returned without redundant DB reads
        assert client.get("/api/map/data").json()["carto_api_key"] == "legacy_ic705_carto_key"
        # Once TTL expires, /api/map/data and /api/config reflect the rotated shared key
        ic910_eng._last_shared_param_sync_ts = 0.0
        assert client.get("/api/map/data").json()["carto_api_key"] == "rotated_shared_carto_key"
        assert client.get("/api/config").json()["carto_api_key"] == "rotated_shared_carto_key"
        assert ic910_eng.config.carto_api_key == "rotated_shared_carto_key"

        # TTL-based sync also refreshes on get_full_status() when TTL expires
        await ft991_eng.apply_config_updates({"carto_api_key": "status_ttl_synced_key"})
        ic910_eng._last_shared_param_sync_ts = 0.0
        assert ic910_eng.get_full_status()["station"]["carto_api_key"] == "status_ttl_synced_key"

        # Explicitly clearing carto_api_key clears station_parameter across radios
        await ft991_eng.apply_config_updates({"carto_api_key": ""})
        assert ft991_eng.config.carto_api_key == ""
        ic910_eng._last_shared_param_sync_ts = 0.0
        assert client.get("/api/map/data").json()["carto_api_key"] == ""

        # Saving unrelated Settings with blank carto_api_key does NOT clobber anything
        await ic910_eng.apply_config_updates({"qth": "Newington, CT", "carto_api_key": ""})
        assert ic910_eng.config.qth == "Newington, CT"
    finally:
        main_mod.engine = orig_engine
        ft991_db.close()
        ic910_db.close()

    # Restarting a radio after explicit clear must NOT resurrect legacy ic_705_parameter key
    ft991_restarted_db = XaracDatabase(
        db_path=str(tmp_path / "ft991_r.db"), db_config=ft991_cfg, backend=factory(ft991_cfg)
    )
    ft991_restarted_eng = XaracSessionEngine(
        config=StationConfig(data_dir=str(tmp_path / "d_ft991_r")), db=ft991_restarted_db
    )
    try:
        assert ft991_restarted_eng.config.carto_api_key == ""
    finally:
        ft991_restarted_db.close()
