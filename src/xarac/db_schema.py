"""Dual-dialect (SQLite & MySQL/MariaDB) schema definitions, prefix validation, and SQL rewriting for XarAC."""

from __future__ import annotations

import re

from xarac.db_config import normalize_table_prefix

LATEST_SCHEMA_VERSION = 1630

# Canonical table order (lookup/reference tables first, then station/runtime data tables)
CANONICAL_TABLES: tuple[str, ...] = (
    "schema_version",
    "datastream_entry_type",
    "cqframe_type",
    "vmail_folder",
    "alert_source",
    "cluster_message_type",
    "cluster_message_status",
    "band_data",
    "parameter",
    "contact",
    "qso",
    "qso_snr_report",
    "datastream",
    "cqframe",
    "broadcast",
    "vmail",
    "vmail_attachment",
    "vmail_relay_notification",
    "pathfinder_report",
    "vmail_delivery_job",
    "alert",
    "instance",
    "cluster_connected_stations",
    "cluster_interconnect",
    "station_stream",
)

CANONICAL_TABLES_SET: frozenset[str] = frozenset(CANONICAL_TABLES)

# Station-level mailbox tables optionally shared unprefixed across all radio instances in MySQL
SHARED_VMAIL_TABLES: frozenset[str] = frozenset(
    {
        "vmail_folder",
        "vmail",
        "vmail_attachment",
        "vmail_delivery_job",
    }
)

# Unprefixed station-wide parameter table in prefixed MySQL deployments for settings
# (such as CARTO basemap API key) shared identically across every radio instance.
SHARED_STATION_PARAMETER_TABLE = "station_parameter"
SHARED_STATION_PARAMETERS: frozenset[str] = frozenset({"carto_api_key"})

# Ordered canonical column lists used by both schema verification and lossless bidirectional migration.
CANONICAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "schema_version": ("version", "applied_at"),
    "datastream_entry_type": ("id", "name"),
    "cqframe_type": ("id", "name"),
    "vmail_folder": ("id", "name"),
    "alert_source": ("id", "name"),
    "cluster_message_type": ("id", "name"),
    "cluster_message_status": ("id", "name"),
    "band_data": ("id", "band", "calling_freq_hz", "lower_limit_hz", "upper_limit_hz", "default_mode"),
    "parameter": ("name", "value", "update_time"),
    "contact": (
        "id",
        "guid",
        "callsign",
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
        "time_added",
    ),
    "qso": (
        "id",
        "guid",
        "vara_modem_type",
        "mode",
        "submode",
        "starttime",
        "endtime",
        "frequency",
        "band",
        "bandwidth",
        "callsign",
        "my_callsign",
        "digipeater",
        "snr_received",
        "snr_sent",
        "my_power",
        "my_rig",
        "my_antenna",
        "comments",
        "name",
        "qth",
        "locator",
        "varac_version",
        "created_at",
        "is_ping",
        "vara_version",
        "clean_callsign",
        "me_away_during_qso",
    ),
    "qso_snr_report": ("id", "guid", "qso_guid", "direction", "snr", "sample_time", "creation_time"),
    "datastream": (
        "id",
        "guid",
        "datastream_entry_type_id",
        "qso_guid",
        "callsign",
        "entry",
        "file_path",
        "chat_id",
        "reply_on_chat_id",
        "reaction_id",
        "reaction_time",
        "creation_time",
    ),
    "cqframe": (
        "id",
        "guid",
        "cqframe_time",
        "cqframe_type_id",
        "from_callsign",
        "via_callsign",
        "band",
        "frequency",
        "bandwidth",
        "snr",
        "slot",
        "locator",
        "data",
        "is_emcomm",
        "is_email_gateway",
        "is_ai_gateway",
        "is_bbs",
        "creation_time",
        "vmail_parking_allowed",
        "is_scanning",
    ),
    "broadcast": (
        "id",
        "guid",
        "broadcast_time",
        "from_callsign",
        "to_callsign",
        "via_callsign",
        "band",
        "frequency",
        "snr",
        "broadcast_message",
        "creation_time",
    ),
    "vmail": (
        "id",
        "guid",
        "creation_time",
        "sent_received_time",
        "folder_id",
        "from_callsign",
        "to_callsign",
        "via_callsign",
        "recipient_email",
        "bandwidth",
        "snr",
        "subject",
        "msg",
        "read_status",
        "has_attachment",
        "attachment_size",
        "is_raw_email",
        "delivery_peeks",
    ),
    "vmail_attachment": ("id", "guid", "vmail_guid", "file_name", "file_size", "file_data", "creation_time"),
    "vmail_relay_notification": (
        "id",
        "guid",
        "notification_time",
        "from_callsign",
        "to_callsign",
        "frequency",
        "band",
        "snr",
        "vmail_count",
        "is_read",
        "creation_time",
    ),
    "pathfinder_report": (
        "id",
        "guid",
        "observed_time",
        "source",
        "target_callsign",
        "relay_callsign",
        "band",
        "frequency",
        "snr",
        "rx_snr",
        "age_hours",
        "direct",
        "target_locator",
        "relay_locator",
        "creation_time",
    ),
    "vmail_delivery_job": (
        "id",
        "guid",
        "vmail_guid",
        "target_callsign",
        "recipient_email",
        "state",
        "watch_band",
        "watch_freq_hz",
        "watch_started_at",
        "watch_expires_at",
        "chosen_relay",
        "relay_candidates_json",
        "direct_attempts",
        "relay_attempts",
        "tried_relays_json",
        "last_error",
        "last_event",
        "updated_at",
        "creation_time",
    ),
    "alert": (
        "id",
        "guid",
        "alert_time",
        "alert_source_id",
        "from_callsign",
        "to_callsign",
        "band",
        "frequency",
        "snr",
        "matched_tag",
        "message",
        "is_archived",
        "creation_time",
    ),
    "instance": ("id", "instance_name", "callsign", "band", "frequency", "last_heartbeat"),
    "cluster_connected_stations": ("id", "instance_id", "callsign", "band", "frequency", "connected_since"),
    "cluster_interconnect": (
        "id",
        "guid",
        "from_instance_id",
        "to_instance_id",
        "message_type_id",
        "status_id",
        "payload",
        "creation_time",
    ),
    "station_stream": (
        "id",
        "guid",
        "qso_guid",
        "partner_callsign",
        "sender_callsign",
        "direction",
        "category",
        "subject",
        "body",
        "ref_guid",
        "file_path",
        "chat_id",
        "reply_on_chat_id",
        "reaction_id",
        "reaction_time",
        "read_status",
        "frequency_hz",
        "band",
        "snr",
        "creation_time",
    ),
}

# Tables with an AUTO_INCREMENT / AUTOINCREMENT `id` primary key
AUTOINCREMENT_TABLES: frozenset[str] = frozenset(
    {
        "band_data",
        "contact",
        "qso",
        "qso_snr_report",
        "datastream",
        "cqframe",
        "broadcast",
        "vmail",
        "vmail_attachment",
        "vmail_relay_notification",
        "pathfinder_report",
        "vmail_delivery_job",
        "alert",
        "instance",
        "cluster_connected_stations",
        "cluster_interconnect",
        "station_stream",
    }
)

# Internal MySQL generated helper columns stripped from query results and excluded from migration
INTERNAL_GENERATED_COLUMNS: frozenset[str] = frozenset({"_vmail_ref_uk"})

# Matches single-quoted SQL string literals (handles '' and \' escapes)
_SQL_STRING_LITERAL_RE = re.compile(r"'(?:''|\\.|[^'\\])*'")

# Matches canonical table identifiers immediately after FROM/JOIN/INTO/UPDATE/TABLE
_SORTED_TABLE_ALTERNATION = "|".join(sorted(CANONICAL_TABLES, key=len, reverse=True))
_TABLE_REF_RE = re.compile(
    rf"\b(FROM|JOIN|INTO|UPDATE|TABLE)\s+(`?)({_SORTED_TABLE_ALTERNATION})\2\b(?!\s*\.)",
    re.IGNORECASE,
)
_INSERT_OR_IGNORE_RE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_INSERT_OR_REPLACE_RE = re.compile(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", re.IGNORECASE)
_SAFE_COL_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")


def resolve_table_name(
    table: str,
    prefix: str = "",
    *,
    shared_tables: frozenset[str] = frozenset(),
) -> str:
    """Returns the validated physical table name (unprefixed for `shared_tables`, prefixed otherwise)."""
    clean_table = str(table or "").strip().lower()
    if clean_table not in CANONICAL_TABLES_SET:
        raise ValueError(f"Unknown XarAC table: {table!r}")
    if clean_table in shared_tables:
        return clean_table
    norm_prefix = normalize_table_prefix(prefix)
    return f"{norm_prefix}{clean_table}"


def quote_identifier(ident: str, dialect: str) -> str:
    """Quotes an already-validated SQL identifier using dialect-native quotes."""
    if not _SAFE_COL_RE.fullmatch(ident):
        raise ValueError(f"Unsafe SQL identifier: {ident!r}")
    if dialect == "mysql":
        return f"`{ident}`"
    if dialect == "sqlite":
        return f'"{ident}"'
    raise ValueError(f"Unsupported SQL dialect: {dialect!r}")


def _tbl_ident(
    table: str,
    prefix: str,
    dialect: str,
    *,
    shared_tables: frozenset[str] = frozenset(),
) -> str:
    """Returns a strictly allowlisted and dialect-quoted physical table identifier."""
    return quote_identifier(resolve_table_name(table, prefix, shared_tables=shared_tables), dialect)


def _idx_ident(index_name: str, prefix: str, dialect: str) -> str:
    """Returns a strictly validated and dialect-quoted prefixed index identifier."""
    norm_prefix = normalize_table_prefix(prefix)
    return quote_identifier(f"{norm_prefix}{index_name}", dialect)


def rewrite_sql(
    sql: str,
    *,
    dialect: str,
    prefix: str = "",
    has_params: bool = False,
    shared_tables: frozenset[str] = frozenset(),
) -> str:
    """Rewrites canonical XarAC SQL for the active dialect (`sqlite` or `mysql`) and table prefix.

    Preserves single-quoted string literals untouched while:
    - Applying ``prefix`` to all canonical XarAC table references except ``shared_tables``.
    - Converting ``INSERT OR IGNORE`` / ``INSERT OR REPLACE`` to MySQL syntax.
    - Converting ``?`` parameter placeholders to ``%s`` for PyMySQL (and escaping literal ``%``).
    """
    norm_prefix = normalize_table_prefix(prefix)

    def _rewrite_code_chunk(chunk: str) -> str:
        out = chunk
        if dialect == "mysql":
            out = _INSERT_OR_IGNORE_RE.sub("INSERT IGNORE INTO", out)
            out = _INSERT_OR_REPLACE_RE.sub("REPLACE INTO", out)

        if norm_prefix or dialect == "mysql":
            def _sub_table(match: re.Match[str]) -> str:
                kw = match.group(1)
                tbl = match.group(3).lower()
                physical = tbl if tbl in shared_tables else f"{norm_prefix}{tbl}"
                if dialect == "mysql":
                    return f"{kw} `{physical}`"
                return f'{kw} "{physical}"'

            out = _TABLE_REF_RE.sub(_sub_table, out)

        if dialect == "mysql":
            if has_params:
                out = out.replace("%", "%%")
            out = out.replace("?", "%s")
        return out

    parts: list[str] = []
    last_end = 0
    for match in _SQL_STRING_LITERAL_RE.finditer(sql):
        code_seg = sql[last_end : match.start()]
        if code_seg:
            parts.append(_rewrite_code_chunk(code_seg))
        lit_seg = match.group(0)
        if dialect == "mysql" and has_params:
            lit_seg = lit_seg.replace("%", "%%")
        parts.append(lit_seg)
        last_end = match.end()

    tail = sql[last_end:]
    if tail:
        parts.append(_rewrite_code_chunk(tail))

    return "".join(parts)


def render_sqlite_ddl_statements(
    prefix: str = "",
    *,
    shared_tables: frozenset[str] = frozenset(),
) -> list[str]:
    """Renders individual validated SQLite DDL statements using quoted identifiers (never executescript)."""
    p = normalize_table_prefix(prefix)

    def t(name: str) -> str:
        return _tbl_ident(name, p, "sqlite", shared_tables=shared_tables)

    def ix(name: str, *, table: str = "") -> str:
        eff_p = "" if table in shared_tables else p
        return _idx_ident(name, eff_p, "sqlite")

    return [
        f"""
        CREATE TABLE IF NOT EXISTS {t("schema_version")} (
            "version" INTEGER PRIMARY KEY,
            "applied_at" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("qso")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "vara_modem_type" TEXT DEFAULT 'VARA_HF',
            "mode" TEXT DEFAULT 'VARA',
            "submode" TEXT DEFAULT 'VARA HF',
            "starttime" TEXT NOT NULL,
            "endtime" TEXT,
            "frequency" INTEGER DEFAULT 14105000,
            "band" TEXT DEFAULT '20m',
            "bandwidth" INTEGER DEFAULT 2300,
            "callsign" TEXT NOT NULL,
            "my_callsign" TEXT NOT NULL,
            "digipeater" TEXT DEFAULT '',
            "snr_received" TEXT DEFAULT '+00',
            "snr_sent" TEXT DEFAULT '+00',
            "my_power" TEXT DEFAULT '50W',
            "my_rig" TEXT DEFAULT 'IC-7300',
            "my_antenna" TEXT DEFAULT 'Dipole',
            "comments" TEXT DEFAULT '',
            "name" TEXT DEFAULT '',
            "qth" TEXT DEFAULT '',
            "locator" TEXT DEFAULT '',
            "varac_version" TEXT DEFAULT 'V16.1.0',
            "created_at" TEXT NOT NULL,
            "is_ping" INTEGER DEFAULT 0,
            "vara_version" TEXT DEFAULT 'VARA HF v4.8.9',
            "clean_callsign" TEXT DEFAULT '',
            "me_away_during_qso" INTEGER DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("qso_snr_report")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "qso_guid" TEXT NOT NULL,
            "direction" TEXT NOT NULL,
            "snr" INTEGER NOT NULL,
            "sample_time" TEXT NOT NULL,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("datastream_entry_type")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("datastream")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "datastream_entry_type_id" INTEGER NOT NULL,
            "qso_guid" TEXT DEFAULT '',
            "callsign" TEXT NOT NULL,
            "entry" TEXT NOT NULL,
            "file_path" TEXT DEFAULT '',
            "chat_id" TEXT DEFAULT '',
            "reply_on_chat_id" TEXT DEFAULT '',
            "reaction_id" TEXT DEFAULT '',
            "reaction_time" TEXT DEFAULT '',
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("contact")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "callsign" TEXT UNIQUE NOT NULL,
            "name" TEXT DEFAULT '',
            "qth" TEXT DEFAULT '',
            "locator" TEXT DEFAULT '',
            "rig" TEXT DEFAULT '',
            "power" TEXT DEFAULT '',
            "antenna" TEXT DEFAULT '',
            "email" TEXT DEFAULT '',
            "age" TEXT DEFAULT '',
            "profession" TEXT DEFAULT '',
            "hobbies" TEXT DEFAULT '',
            "callsign_tag" TEXT DEFAULT '',
            "notes" TEXT DEFAULT '',
            "favorite" INTEGER DEFAULT 0,
            "is_blocked" INTEGER DEFAULT 0,
            "time_added" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cqframe_type")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cqframe")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "cqframe_time" TEXT NOT NULL,
            "cqframe_type_id" INTEGER NOT NULL,
            "from_callsign" TEXT NOT NULL,
            "via_callsign" TEXT DEFAULT '',
            "band" TEXT DEFAULT '20m',
            "frequency" INTEGER DEFAULT 14105000,
            "bandwidth" INTEGER DEFAULT 500,
            "snr" INTEGER DEFAULT 0,
            "slot" INTEGER DEFAULT 0,
            "locator" TEXT DEFAULT '',
            "data" TEXT DEFAULT '',
            "is_emcomm" INTEGER DEFAULT 0,
            "is_email_gateway" INTEGER DEFAULT 0,
            "is_ai_gateway" INTEGER DEFAULT 0,
            "is_bbs" INTEGER DEFAULT 0,
            "creation_time" TEXT NOT NULL,
            "vmail_parking_allowed" INTEGER DEFAULT 0,
            "is_scanning" INTEGER DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("broadcast")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "broadcast_time" TEXT NOT NULL,
            "from_callsign" TEXT NOT NULL,
            "to_callsign" TEXT DEFAULT 'ALL',
            "via_callsign" TEXT DEFAULT '',
            "band" TEXT DEFAULT '20m',
            "frequency" INTEGER DEFAULT 14105000,
            "snr" INTEGER DEFAULT 0,
            "broadcast_message" TEXT NOT NULL,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_folder")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "creation_time" TEXT NOT NULL,
            "sent_received_time" TEXT DEFAULT '',
            "folder_id" INTEGER NOT NULL,
            "from_callsign" TEXT NOT NULL,
            "to_callsign" TEXT NOT NULL,
            "via_callsign" TEXT DEFAULT '',
            "recipient_email" TEXT DEFAULT '',
            "bandwidth" INTEGER DEFAULT 2300,
            "snr" TEXT DEFAULT '+00',
            "subject" TEXT NOT NULL,
            "msg" TEXT NOT NULL,
            "read_status" INTEGER DEFAULT 0,
            "has_attachment" INTEGER DEFAULT 0,
            "attachment_size" INTEGER DEFAULT 0,
            "is_raw_email" INTEGER DEFAULT 0,
            "delivery_peeks" INTEGER DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_attachment")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "vmail_guid" TEXT NOT NULL,
            "file_name" TEXT NOT NULL,
            "file_size" INTEGER NOT NULL,
            "file_data" BLOB,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_relay_notification")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "notification_time" TEXT NOT NULL,
            "from_callsign" TEXT NOT NULL,
            "to_callsign" TEXT NOT NULL,
            "frequency" INTEGER DEFAULT 14105000,
            "band" TEXT DEFAULT '20m',
            "snr" INTEGER DEFAULT 0,
            "vmail_count" INTEGER DEFAULT 1,
            "is_read" INTEGER DEFAULT 0,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("pathfinder_report")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "observed_time" TEXT NOT NULL,
            "source" TEXT NOT NULL DEFAULT 'rf_pathfinder',
            "target_callsign" TEXT NOT NULL,
            "relay_callsign" TEXT NOT NULL,
            "band" TEXT DEFAULT '20m',
            "frequency" INTEGER DEFAULT 14105000,
            "snr" INTEGER DEFAULT 0,
            "rx_snr" INTEGER DEFAULT 0,
            "age_hours" INTEGER DEFAULT 0,
            "direct" INTEGER DEFAULT 0,
            "target_locator" TEXT DEFAULT '',
            "relay_locator" TEXT DEFAULT '',
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_delivery_job")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "vmail_guid" TEXT UNIQUE NOT NULL,
            "target_callsign" TEXT NOT NULL DEFAULT '',
            "recipient_email" TEXT NOT NULL DEFAULT '',
            "state" TEXT NOT NULL DEFAULT 'pending',
            "watch_band" TEXT NOT NULL DEFAULT '',
            "watch_freq_hz" INTEGER DEFAULT 0,
            "watch_started_at" TEXT NOT NULL DEFAULT '',
            "watch_expires_at" TEXT NOT NULL DEFAULT '',
            "chosen_relay" TEXT NOT NULL DEFAULT '',
            "relay_candidates_json" TEXT NOT NULL DEFAULT '[]',
            "direct_attempts" INTEGER DEFAULT 0,
            "relay_attempts" INTEGER DEFAULT 0,
            "tried_relays_json" TEXT NOT NULL DEFAULT '[]',
            "last_error" TEXT NOT NULL DEFAULT '',
            "last_event" TEXT NOT NULL DEFAULT '',
            "updated_at" TEXT NOT NULL,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("alert_source")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("alert")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "alert_time" TEXT NOT NULL,
            "alert_source_id" INTEGER NOT NULL,
            "from_callsign" TEXT NOT NULL,
            "to_callsign" TEXT DEFAULT '',
            "band" TEXT DEFAULT '20m',
            "frequency" INTEGER DEFAULT 14105000,
            "snr" INTEGER DEFAULT 0,
            "matched_tag" TEXT NOT NULL,
            "message" TEXT NOT NULL,
            "is_archived" INTEGER DEFAULT 0,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("band_data")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "band" TEXT UNIQUE NOT NULL,
            "calling_freq_hz" INTEGER NOT NULL,
            "lower_limit_hz" INTEGER NOT NULL,
            "upper_limit_hz" INTEGER NOT NULL,
            "default_mode" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("parameter")} (
            "name" TEXT PRIMARY KEY,
            "value" TEXT NOT NULL,
            "update_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("instance")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "instance_name" TEXT UNIQUE NOT NULL,
            "callsign" TEXT NOT NULL,
            "band" TEXT DEFAULT '20m',
            "frequency" INTEGER DEFAULT 14105000,
            "last_heartbeat" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_connected_stations")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "instance_id" INTEGER NOT NULL,
            "callsign" TEXT NOT NULL,
            "band" TEXT NOT NULL,
            "frequency" INTEGER NOT NULL,
            "connected_since" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_message_type")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_message_status")} (
            "id" INTEGER PRIMARY KEY,
            "name" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_interconnect")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "from_instance_id" INTEGER NOT NULL,
            "to_instance_id" INTEGER NOT NULL,
            "message_type_id" INTEGER NOT NULL,
            "status_id" INTEGER NOT NULL,
            "payload" TEXT NOT NULL,
            "creation_time" TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("station_stream")} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "guid" TEXT UNIQUE NOT NULL,
            "qso_guid" TEXT DEFAULT '',
            "partner_callsign" TEXT NOT NULL,
            "sender_callsign" TEXT NOT NULL,
            "direction" TEXT NOT NULL,
            "category" TEXT NOT NULL,
            "subject" TEXT DEFAULT '',
            "body" TEXT NOT NULL,
            "ref_guid" TEXT DEFAULT '',
            "file_path" TEXT DEFAULT '',
            "chat_id" TEXT DEFAULT '',
            "reply_on_chat_id" TEXT DEFAULT '',
            "reaction_id" TEXT DEFAULT '',
            "reaction_time" TEXT DEFAULT '',
            "read_status" INTEGER DEFAULT 1,
            "frequency_hz" INTEGER DEFAULT 0,
            "band" TEXT DEFAULT '',
            "snr" TEXT DEFAULT '',
            "creation_time" TEXT NOT NULL
        )
        """,
        f'CREATE INDEX IF NOT EXISTS {ix("idx_station_stream_partner")} ON {t("station_stream")}("partner_callsign", "id")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_station_stream_unread")} ON {t("station_stream")}("read_status", "direction", "category")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_station_stream_qso")} ON {t("station_stream")}("qso_guid")',
        (
            f'CREATE UNIQUE INDEX IF NOT EXISTS {ix("idx_station_stream_ref_unique")} '
            f'ON {t("station_stream")}("category", "ref_guid") '
            "WHERE \"ref_guid\" != '' AND \"category\" IN ('vmail', 'email_gw')"
        ),
        f'CREATE INDEX IF NOT EXISTS {ix("idx_datastream_creation")} ON {t("datastream")}("creation_time")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_cqframe_creation")} ON {t("cqframe")}("creation_time")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_pf_target_time")} ON {t("pathfinder_report")}("target_callsign", "observed_time")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_pf_relay_time")} ON {t("pathfinder_report")}("relay_callsign", "observed_time")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_pf_creation")} ON {t("pathfinder_report")}("creation_time")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_vmail_job_state", table="vmail_delivery_job")} ON {t("vmail_delivery_job")}("state")',
        f'CREATE INDEX IF NOT EXISTS {ix("idx_vmail_job_target", table="vmail_delivery_job")} ON {t("vmail_delivery_job")}("target_callsign")',
    ]


def render_sqlite_ddl(prefix: str = "", *, shared_tables: frozenset[str] = frozenset()) -> str:
    """Renders the full 25-table SQLite DDL script as a string for reference/export."""
    return ";\n".join(stmt.strip() for stmt in render_sqlite_ddl_statements(prefix, shared_tables=shared_tables)) + ";\n"


def render_mysql_ddl_statements(
    prefix: str = "",
    *,
    shared_tables: frozenset[str] = frozenset(),
) -> list[str]:
    """Renders individual InnoDB/utf8mb4 `CREATE TABLE IF NOT EXISTS` statements using strictly quoted identifiers."""
    p = normalize_table_prefix(prefix)
    engine_tail = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"

    def t(name: str) -> str:
        return _tbl_ident(name, p, "mysql", shared_tables=shared_tables)

    def k(name: str, *, table: str = "") -> str:
        eff_p = "" if table in shared_tables else p
        return quote_identifier(f"{name}_{eff_p}" if eff_p else name, "mysql")

    return [
        f"""
        CREATE TABLE IF NOT EXISTS {t("schema_version")} (
            `version` INT NOT NULL PRIMARY KEY,
            `applied_at` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("qso")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `vara_modem_type` VARCHAR(32) NOT NULL DEFAULT 'VARA_HF',
            `mode` VARCHAR(32) NOT NULL DEFAULT 'VARA',
            `submode` VARCHAR(32) NOT NULL DEFAULT 'VARA HF',
            `starttime` VARCHAR(64) NOT NULL,
            `endtime` VARCHAR(64) NULL DEFAULT NULL,
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `bandwidth` INT NOT NULL DEFAULT 2300,
            `callsign` VARCHAR(64) NOT NULL,
            `my_callsign` VARCHAR(64) NOT NULL,
            `digipeater` VARCHAR(64) NOT NULL DEFAULT '',
            `snr_received` VARCHAR(32) NOT NULL DEFAULT '+00',
            `snr_sent` VARCHAR(32) NOT NULL DEFAULT '+00',
            `my_power` VARCHAR(64) NOT NULL DEFAULT '50W',
            `my_rig` VARCHAR(128) NOT NULL DEFAULT 'IC-7300',
            `my_antenna` VARCHAR(128) NOT NULL DEFAULT 'Dipole',
            `comments` MEDIUMTEXT NULL,
            `name` VARCHAR(128) NOT NULL DEFAULT '',
            `qth` VARCHAR(191) NOT NULL DEFAULT '',
            `locator` VARCHAR(32) NOT NULL DEFAULT '',
            `varac_version` VARCHAR(64) NOT NULL DEFAULT 'V16.1.0',
            `created_at` VARCHAR(64) NOT NULL,
            `is_ping` TINYINT NOT NULL DEFAULT 0,
            `vara_version` VARCHAR(64) NOT NULL DEFAULT 'VARA HF v4.8.9',
            `clean_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `me_away_during_qso` TINYINT NOT NULL DEFAULT 0,
            UNIQUE KEY {k("uq_qso_guid")} (`guid`),
            KEY {k("idx_qso_callsign")} (`callsign`),
            KEY {k("idx_qso_band")} (`band`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("qso_snr_report")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `qso_guid` VARCHAR(64) NOT NULL,
            `direction` VARCHAR(16) NOT NULL,
            `snr` INT NOT NULL,
            `sample_time` VARCHAR(64) NOT NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_qso_snr_guid")} (`guid`),
            KEY {k("idx_qso_snr_qso")} (`qso_guid`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("datastream_entry_type")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("datastream")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `datastream_entry_type_id` INT NOT NULL,
            `qso_guid` VARCHAR(64) NOT NULL DEFAULT '',
            `callsign` VARCHAR(64) NOT NULL,
            `entry` LONGTEXT NOT NULL,
            `file_path` VARCHAR(512) NOT NULL DEFAULT '',
            `chat_id` VARCHAR(64) NOT NULL DEFAULT '',
            `reply_on_chat_id` VARCHAR(64) NOT NULL DEFAULT '',
            `reaction_id` VARCHAR(32) NOT NULL DEFAULT '',
            `reaction_time` VARCHAR(64) NOT NULL DEFAULT '',
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_datastream_guid")} (`guid`),
            KEY {k("idx_datastream_creation")} (`creation_time`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("contact")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `callsign` VARCHAR(64) NOT NULL,
            `name` VARCHAR(128) NOT NULL DEFAULT '',
            `qth` VARCHAR(191) NOT NULL DEFAULT '',
            `locator` VARCHAR(32) NOT NULL DEFAULT '',
            `rig` VARCHAR(128) NOT NULL DEFAULT '',
            `power` VARCHAR(64) NOT NULL DEFAULT '',
            `antenna` VARCHAR(128) NOT NULL DEFAULT '',
            `email` VARCHAR(191) NOT NULL DEFAULT '',
            `age` VARCHAR(32) NOT NULL DEFAULT '',
            `profession` VARCHAR(191) NOT NULL DEFAULT '',
            `hobbies` VARCHAR(255) NOT NULL DEFAULT '',
            `callsign_tag` VARCHAR(128) NOT NULL DEFAULT '',
            `notes` MEDIUMTEXT NULL,
            `favorite` TINYINT NOT NULL DEFAULT 0,
            `is_blocked` TINYINT NOT NULL DEFAULT 0,
            `time_added` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_contact_guid")} (`guid`),
            UNIQUE KEY {k("uq_contact_callsign")} (`callsign`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cqframe_type")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cqframe")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `cqframe_time` VARCHAR(64) NOT NULL,
            `cqframe_type_id` INT NOT NULL,
            `from_callsign` VARCHAR(64) NOT NULL,
            `via_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `bandwidth` INT NOT NULL DEFAULT 500,
            `snr` INT NOT NULL DEFAULT 0,
            `slot` INT NOT NULL DEFAULT 0,
            `locator` VARCHAR(32) NOT NULL DEFAULT '',
            `data` TEXT NULL,
            `is_emcomm` TINYINT NOT NULL DEFAULT 0,
            `is_email_gateway` TINYINT NOT NULL DEFAULT 0,
            `is_ai_gateway` TINYINT NOT NULL DEFAULT 0,
            `is_bbs` TINYINT NOT NULL DEFAULT 0,
            `creation_time` VARCHAR(64) NOT NULL,
            `vmail_parking_allowed` TINYINT NOT NULL DEFAULT 0,
            `is_scanning` TINYINT NOT NULL DEFAULT 0,
            UNIQUE KEY {k("uq_cqframe_guid")} (`guid`),
            KEY {k("idx_cqframe_creation")} (`creation_time`),
            KEY {k("idx_cqframe_from_callsign")} (`from_callsign`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("broadcast")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `broadcast_time` VARCHAR(64) NOT NULL,
            `from_callsign` VARCHAR(64) NOT NULL,
            `to_callsign` VARCHAR(64) NOT NULL DEFAULT 'ALL',
            `via_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `snr` INT NOT NULL DEFAULT 0,
            `broadcast_message` MEDIUMTEXT NOT NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_broadcast_guid")} (`guid`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_folder")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            `sent_received_time` VARCHAR(64) NOT NULL DEFAULT '',
            `folder_id` INT NOT NULL,
            `from_callsign` VARCHAR(64) NOT NULL,
            `to_callsign` VARCHAR(64) NOT NULL,
            `via_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `recipient_email` VARCHAR(255) NOT NULL DEFAULT '',
            `bandwidth` INT NOT NULL DEFAULT 2300,
            `snr` VARCHAR(32) NOT NULL DEFAULT '+00',
            `subject` VARCHAR(512) NOT NULL,
            `msg` LONGTEXT NOT NULL,
            `read_status` TINYINT NOT NULL DEFAULT 0,
            `has_attachment` TINYINT NOT NULL DEFAULT 0,
            `attachment_size` BIGINT NOT NULL DEFAULT 0,
            `is_raw_email` TINYINT NOT NULL DEFAULT 0,
            `delivery_peeks` INT NOT NULL DEFAULT 0,
            UNIQUE KEY {k("uq_vmail_guid", table="vmail")} (`guid`),
            KEY {k("idx_vmail_folder", table="vmail")} (`folder_id`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_attachment")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `vmail_guid` VARCHAR(64) NOT NULL,
            `file_name` VARCHAR(255) NOT NULL,
            `file_size` BIGINT NOT NULL,
            `file_data` LONGBLOB NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_vmail_att_guid", table="vmail_attachment")} (`guid`),
            KEY {k("idx_vmail_att_vmail", table="vmail_attachment")} (`vmail_guid`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_relay_notification")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `notification_time` VARCHAR(64) NOT NULL,
            `from_callsign` VARCHAR(64) NOT NULL,
            `to_callsign` VARCHAR(64) NOT NULL,
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `snr` INT NOT NULL DEFAULT 0,
            `vmail_count` INT NOT NULL DEFAULT 1,
            `is_read` TINYINT NOT NULL DEFAULT 0,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_vmail_relay_guid")} (`guid`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("pathfinder_report")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `observed_time` VARCHAR(64) NOT NULL,
            `source` VARCHAR(32) NOT NULL DEFAULT 'rf_pathfinder',
            `target_callsign` VARCHAR(64) NOT NULL,
            `relay_callsign` VARCHAR(64) NOT NULL,
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `snr` INT NOT NULL DEFAULT 0,
            `rx_snr` INT NOT NULL DEFAULT 0,
            `age_hours` INT NOT NULL DEFAULT 0,
            `direct` TINYINT NOT NULL DEFAULT 0,
            `target_locator` VARCHAR(32) NOT NULL DEFAULT '',
            `relay_locator` VARCHAR(32) NOT NULL DEFAULT '',
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_pf_report_guid")} (`guid`),
            KEY {k("idx_pf_target_time")} (`target_callsign`, `observed_time`),
            KEY {k("idx_pf_relay_time")} (`relay_callsign`, `observed_time`),
            KEY {k("idx_pf_creation")} (`creation_time`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("vmail_delivery_job")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `vmail_guid` VARCHAR(64) NOT NULL,
            `target_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `recipient_email` VARCHAR(255) NOT NULL DEFAULT '',
            `state` VARCHAR(32) NOT NULL DEFAULT 'pending',
            `watch_band` VARCHAR(32) NOT NULL DEFAULT '',
            `watch_freq_hz` BIGINT NOT NULL DEFAULT 0,
            `watch_started_at` VARCHAR(64) NOT NULL DEFAULT '',
            `watch_expires_at` VARCHAR(64) NOT NULL DEFAULT '',
            `chosen_relay` VARCHAR(64) NOT NULL DEFAULT '',
            `relay_candidates_json` MEDIUMTEXT NOT NULL,
            `direct_attempts` INT NOT NULL DEFAULT 0,
            `relay_attempts` INT NOT NULL DEFAULT 0,
            `tried_relays_json` TEXT NOT NULL,
            `last_error` TEXT NOT NULL,
            `last_event` TEXT NOT NULL,
            `updated_at` VARCHAR(64) NOT NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_vmail_job_guid", table="vmail_delivery_job")} (`guid`),
            UNIQUE KEY {k("uq_vmail_job_vmail_guid", table="vmail_delivery_job")} (`vmail_guid`),
            KEY {k("idx_vmail_job_state", table="vmail_delivery_job")} (`state`),
            KEY {k("idx_vmail_job_target", table="vmail_delivery_job")} (`target_callsign`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("alert_source")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("alert")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `alert_time` VARCHAR(64) NOT NULL,
            `alert_source_id` INT NOT NULL,
            `from_callsign` VARCHAR(64) NOT NULL,
            `to_callsign` VARCHAR(64) NOT NULL DEFAULT '',
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `snr` INT NOT NULL DEFAULT 0,
            `matched_tag` VARCHAR(128) NOT NULL,
            `message` MEDIUMTEXT NOT NULL,
            `is_archived` TINYINT NOT NULL DEFAULT 0,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_alert_guid")} (`guid`),
            KEY {k("idx_alert_archived")} (`is_archived`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("band_data")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `band` VARCHAR(32) NOT NULL,
            `calling_freq_hz` BIGINT NOT NULL,
            `lower_limit_hz` BIGINT NOT NULL,
            `upper_limit_hz` BIGINT NOT NULL,
            `default_mode` VARCHAR(32) NOT NULL,
            UNIQUE KEY {k("uq_band_data_band")} (`band`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("parameter")} (
            `name` VARCHAR(191) NOT NULL PRIMARY KEY,
            `value` LONGTEXT NOT NULL,
            `update_time` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("instance")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `instance_name` VARCHAR(128) NOT NULL,
            `callsign` VARCHAR(64) NOT NULL,
            `band` VARCHAR(32) NOT NULL DEFAULT '20m',
            `frequency` BIGINT NOT NULL DEFAULT 14105000,
            `last_heartbeat` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_instance_name")} (`instance_name`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_connected_stations")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `instance_id` BIGINT NOT NULL,
            `callsign` VARCHAR(64) NOT NULL,
            `band` VARCHAR(32) NOT NULL,
            `frequency` BIGINT NOT NULL,
            `connected_since` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_message_type")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_message_status")} (
            `id` INT NOT NULL PRIMARY KEY,
            `name` VARCHAR(64) NOT NULL
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("cluster_interconnect")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `from_instance_id` BIGINT NOT NULL,
            `to_instance_id` BIGINT NOT NULL,
            `message_type_id` INT NOT NULL,
            `status_id` INT NOT NULL,
            `payload` LONGTEXT NOT NULL,
            `creation_time` VARCHAR(64) NOT NULL,
            UNIQUE KEY {k("uq_cluster_ic_guid")} (`guid`)
        ) {engine_tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {t("station_stream")} (
            `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            `guid` VARCHAR(64) NOT NULL,
            `qso_guid` VARCHAR(64) NOT NULL DEFAULT '',
            `partner_callsign` VARCHAR(64) NOT NULL,
            `sender_callsign` VARCHAR(64) NOT NULL,
            `direction` VARCHAR(16) NOT NULL,
            `category` VARCHAR(32) NOT NULL,
            `subject` VARCHAR(512) NOT NULL DEFAULT '',
            `body` LONGTEXT NOT NULL,
            `ref_guid` VARCHAR(64) NOT NULL DEFAULT '',
            `file_path` VARCHAR(512) NOT NULL DEFAULT '',
            `chat_id` VARCHAR(64) NOT NULL DEFAULT '',
            `reply_on_chat_id` VARCHAR(64) NOT NULL DEFAULT '',
            `reaction_id` VARCHAR(32) NOT NULL DEFAULT '',
            `reaction_time` VARCHAR(64) NOT NULL DEFAULT '',
            `read_status` TINYINT NOT NULL DEFAULT 1,
            `frequency_hz` BIGINT NOT NULL DEFAULT 0,
            `band` VARCHAR(32) NOT NULL DEFAULT '',
            `snr` VARCHAR(32) NOT NULL DEFAULT '',
            `creation_time` VARCHAR(64) NOT NULL,
            `_vmail_ref_uk` VARCHAR(96) GENERATED ALWAYS AS (
                CASE
                    WHEN `ref_guid` != '' AND `category` IN ('vmail', 'email_gw')
                    THEN CONCAT(`category`, ':', `ref_guid`)
                    ELSE NULL
                END
            ) STORED,
            UNIQUE KEY {k("uq_station_stream_guid")} (`guid`),
            KEY {k("idx_station_stream_partner")} (`partner_callsign`, `id`),
            KEY {k("idx_station_stream_unread")} (`read_status`, `direction`, `category`),
            KEY {k("idx_station_stream_qso")} (`qso_guid`),
            UNIQUE KEY {k("uq_station_stream_ref")} (`_vmail_ref_uk`)
        ) {engine_tail}
        """,
    ]
