"""Core XarAC session, protocol, queue, QSY, Inquire/Peeking, Alerts, Cluster & Games engine."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from xarac.analytics_qsl import AnalyticsAndQslEngine, compute_distance_and_bearing
from xarac.config import StationConfig, read_carto_api_key_from_env_or_files
from xarac.db import XaracDatabase, utc_now_iso
from xarac.db_config import DatabaseConfig, load_database_config, resolve_sqlite_db_path
from xarac.db_migrator import inspect_mysql_target, migrate_storage
from xarac.file_transfer import FileTransferAndBbsEngine
from xarac.integrations import ExternalIntegrations
from xarac.kiss_engine import (
    build_beacon_frame,
    build_broadcast_frame,
    build_cq_frame,
    build_emcomm_checkin_frame,
    decode_ax25_ui_kiss,
)
from xarac.modem_xara import XaraModemClient
from xarac.protocol_tags import (
    build_handshake_frame,
    build_services_flag,
    build_station_profile_tags,
    expand_canned_macros,
    frame_wire_payload,
    parse_wire_stream,
)
from xarac.rig_client import RigctldClient
from xarac.s3_store import XaracObjectStore
from xarac.scheduler_ale import BAND_CALLING_FREQ_MAP, SchedulerAndAleEngine, base_callsign, freq_hz_to_band
from xarac.stream_reassembler import StreamReassembler
from xarac.tls_config import ACTIVE_TLS_STATE, is_tls_restart_required, resolve_and_validate_tls
from xarac.vmail_automator import VMailAutomationController
from xarac.vmail_engine import VMailEngine

logger = logging.getLogger(__name__)


def _is_corrupt_binary_rx_text(text: str) -> tuple[bool, int, int]:
    """Detects raw leaked binary/KISS frames (multiple invalid UTF-8 bytes or C0 control chars)."""
    repl_count = text.count("\ufffd")
    ctrl_count = sum(1 for ch in text if (ord(ch) < 0x20 and ch not in "\t\r\n") or ord(ch) == 0x7F)
    is_corrupt = (repl_count >= 2) or (repl_count >= 1 and ctrl_count >= 1) or (ctrl_count >= 2)
    return is_corrupt, repl_count, ctrl_count

_STATION_INFO_LINE_RE = re.compile(r"^(RIG|PWR|ANT|AGE|PROFESSION|HOBBIES)\s*:\s*(.+)$", re.IGNORECASE)
_STATION_INFO_FIELD_MAP: dict[str, str] = {
    "RIG": "rig",
    "PWR": "power",
    "ANT": "antenna",
    "AGE": "age",
    "PROFESSION": "profession",
    "HOBBIES": "hobbies",
}


# Backward-compatible alias for tests and callers
_resolve_db_path = resolve_sqlite_db_path


class InterlockBlockedError(ValueError):
    """Raised when an outbound RF transmission is blocked by Grid Buster's multi-radio TX interlock."""


class XaracSessionEngine:
    """Orchestrates all 14 XarAC subsystems over xara (:8300/:8301/:8100), rigctld (:4532), and SQLite/MySQL."""

    def __init__(
        self,
        config: StationConfig | None = None,
        db: XaracDatabase | None = None,
        event_broadcaster: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config or StationConfig()
        if db is not None:
            self.db = db
        else:
            db_cfg = load_database_config(self.config.data_dir)
            self.db = XaracDatabase.from_config(db_cfg, data_dir=self.config.data_dir)
        self.event_broadcaster = event_broadcaster
        self._db_migration_lock: asyncio.Lock = asyncio.Lock()
        self._db_migration_in_progress: bool = False
        self._last_shared_param_sync_ts: float = 0.0
        self._shared_param_sync_ttl_sec: float = 30.0
        self._load_persisted_parameters()

        self.reassembler = StreamReassembler()
        self.rig = RigctldClient(self.config)
        self.modem = XaraModemClient(
            self.config,
            on_control_event=self.handle_modem_control_event,
            on_data_bytes=self.handle_modem_data_bytes,
            on_kiss_frame=self.handle_modem_kiss_frame,
        )
        self.object_store = XaracObjectStore.from_env()
        self.files = FileTransferAndBbsEngine(self.config, object_store=self.object_store)
        self.vmail = VMailEngine(self.config, self.db)
        self.scheduler = SchedulerAndAleEngine(self.config, self.db)
        self.analytics = AnalyticsAndQslEngine(self.config, self.db, object_store=self.object_store)
        self.integrations = ExternalIntegrations(self.config, self.db)

        # Active QSO & 2-stage Queue state
        self.current_qso_guid: str = ""
        self._connecting_callsign: str = ""
        self._connecting_bw: int = 500
        self.freq_upon_connection: int = self.config.rigctld_default_cf_hz
        self.incoming_ping: bool = False
        self.outgoing_ping: bool = False
        self.outgoing_connection: bool = False
        self.outgoing_handshake_sent: bool = False
        self._deferred_awq_handshake: bool = False
        self._deferred_incoming_awq_partner: str = ""
        self.disconnect_after_tx_empty: bool = False
        self.ping_reply_sent: bool = False
        self._ping_reply_lock: asyncio.Lock = asyncio.Lock()
        self._handshake_lock: asyncio.Lock = asyncio.Lock()
        self._awq_qsy_lock: asyncio.Lock = asyncio.Lock()
        self._ping_timeout_task: asyncio.Task[None] | None = None
        self._ping_snr_timeout_sec: float = 30.0
        self._outgoing_handshake_timeout_task: asyncio.Task[None] | None = None
        self._outgoing_handshake_timeout_sec: float = 30.0
        self._outgoing_handshake_rx_grace_sec: float = 10.0
        self._outgoing_handshake_rx_recent_sec: float = 8.0
        self._last_rx_activity_ts: float = 0.0
        self.partner_profile: dict[str, Any] = {}
        self.partner_is_typing: bool = False
        self.partner_selecting_file: bool = False
        self._last_typing_tx_ts: float = 0.0
        self._typing_tx_cooldown_sec: float = 15.0
        self.my_snr_report: str = "+00"
        self.currently_sending: str = ""
        self.in_queue: list[str] = []
        self.verbose_snr_active: bool = False
        self.verbose_snr_pending_invite: bool = False
        self.pending_qsy_offer_hz: int | None = None
        self.pending_qsy_offer_direction: str = ""
        self.qsy_state: dict[str, Any] = self._make_idle_qsy_state()
        self.last_qsy_request_ts: float = 0.0
        self._ptt_on_event: asyncio.Event = asyncio.Event()
        self._ptt_off_event: asyncio.Event = asyncio.Event()
        self._ptt_off_event.set()
        self._rx_activity_event: asyncio.Event = asyncio.Event()
        self._buffer_empty_event: asyncio.Event = asyncio.Event()
        self._buffer_empty_event.set()
        self._buffer_progress_event: asyncio.Event = asyncio.Event()
        self._buffer_progress_event.set()
        self._qsy_retune_task: asyncio.Task[None] | None = None
        self._qsy_fallback_task: asyncio.Task[None] | None = None
        self._vmail_cf_qsy_task: asyncio.Task[None] | None = None
        self._disconnect_fallback_task: asyncio.Task[None] | None = None
        self._disconnect_fallback_timeout_sec: float = 45.0
        self._disconnect_cf_return_settle_sec: float = 0.4
        self._pending_cf_return_freq_hz: int | None = None
        self._qsy_activity_seen: bool = False
        self._qsy_retune_mono: float = 0.0
        self._last_peer_rx_mono: float = 0.0
        self._pre_qsy_freq_hz: int | None = None
        self._qsy_ptt_start_grace_sec: float = 0.4
        self._qsy_ptt_wait_timeout_sec: float = 6.0
        self._qsy_post_ptt_settle_sec: float = 6.0
        self._qsy_idle_settle_timeout_sec: float = 15.0
        self._qsy_post_retune_settle_sec: float = 1.5
        self._qsy_confirm_deadband_sec: float = 1.0
        self._qsy_incoming_peer_jump_timeout_sec: float = 14.0
        self._qsy_buffer_wait_timeout_sec: float = 60.0
        self._qsy_fallback_timeout_sec: float = 35.0
        self._vmail_cf_qsy_grace_sec: float = 10.0
        self._vmail_cf_qsy_suppressed: bool = False
        self._deferred_qsy_welcome: str = ""
        self._last_welcome_wire: str = ""
        self._operator_took_over_qso: bool = False
        self.cq_slot_wait_until: float = 0.0
        self.cf_qso_warn_until: float = 0.0
        self.lh_peeked_in_qso: bool = False
        self.pending_vmail_rx: dict[str, Any] | None = None
        self.pending_sm_vmail_rx: dict[str, Any] | None = None
        self.pending_vmail_tx_queue: list[tuple[dict[str, Any], bool]] = []
        self.active_vmail_tx: tuple[dict[str, Any], bool] | None = None
        self._vmail_tx_lock: asyncio.Lock = asyncio.Lock()
        self._relay_smp_delay_sec: float = 5.0
        self._relay_smp_lbt_timeout_sec: float = 15.0
        self._pending_smp_tasks: dict[str, asyncio.Task[None]] = {}
        self._bg_task: asyncio.Task[None] | None = None
        self._last_rig_reconnect_attempt: float = 0.0
        self._rig_reconnect_interval_sec: float = 5.0
        self._last_modem_reconnect_attempt: float = 0.0
        self._modem_reconnect_interval_sec: float = 5.0
        self._last_psk_poll_ts: float = 0.0
        self._last_autoband_eval_ts: float = 0.0
        self._last_qso_or_manual_tune_ts: float = 0.0
        self._last_scanner_step_ts: float = 0.0
        self._busy_hold_until_ts: float = 0.0
        self._last_beacon_ts: float = time.time()
        self._last_beacon_tx_ts: float = 0.0
        self._next_periodic_beacon_retry_ts: float = 0.0
        self._periodic_beacon_retry_backoff_sec: float = 30.0
        self._beacon_lock: asyncio.Lock = asyncio.Lock()
        self._last_ui_activity_ts: float = time.time()
        self._away_mode_source: str = "manual" if self.config.away_enabled else ""
        self._away_reply_sent_in_qso: bool = False
        self._away_reply_sent_qso_guid: str = ""
        self._last_prune_ts: float = 0.0
        self._ale_task: asyncio.Task[None] | None = None
        self._ale_skip_event: asyncio.Event = asyncio.Event()
        self._ale_signal_event: asyncio.Event = asyncio.Event()
        self._ale_signal_payload: dict[str, Any] | None = None
        self._ale_connect_outcome_event: asyncio.Event = asyncio.Event()
        self._ale_connect_outcome: str = ""
        self._ale_connect_timeout_sec: float = 55.0
        self._ale_cooldown_between_calls_sec: float = 4.0
        self._ale_lbt_wait_sec: float = 6.0
        # Grid Buster multi-radio TX interlock state
        self._interlock_lock: asyncio.Lock = asyncio.Lock()
        self._interlock_lease_held: bool = False
        self._interlock_lease_is_burst: bool = False
        self._interlock_lease_acquired_ts: float = 0.0
        self._interlock_lease_ttl_sec: int = max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60)))
        self._interlock_lease_port: int | None = None
        self._interlock_lease_callsign: str = ""
        self._interlock_last_ptt_off_ts: float = 0.0
        self._interlock_last_poll_ts: float = 0.0
        self._interlock_last_failopen_log_ts: float = 0.0
        self._interlock_ptt_task: asyncio.Task[Any] | None = None
        self._interlock_status: dict[str, Any] = {
            "enabled": bool(self.config.grid_buster_interlock_enabled),
            "fail_closed": bool(self.config.grid_buster_interlock_fail_closed),
            "lease_ttl_sec": self._interlock_lease_ttl_sec,
            "reachable": True,
            "fail_open_warning": False,
            "lease_held": False,
            "blocked": False,
            "blocking_port": None,
            "blocking_protocol": None,
            "reason": "",
            "error": "",
            "legacy_fallback": False,
            "last_check_ts": 0.0,
        }
        self.scheduler.note_band_observed(self.rig.state.band)
        self.vmail_auto = VMailAutomationController(self)

        # HamPlay Mini-Games state
        self.game_state: dict[str, Any] = {
            "active": False,
            "game_type": "TTT",
            "board": [""] * 9,
            "my_turn": False,
            "status": "IDLE",
        }

        self._register_cluster_instance()

    def _load_persisted_parameters(self) -> None:
        rows = self.db.query_all("SELECT name, value FROM parameter")
        saved: dict[str, Any] = {str(r["name"]): r["value"] for r in rows if r.get("name")} if rows else {}
        env_or_secret_carto = read_carto_api_key_from_env_or_files()

        shared_found, shared_carto = self.db.get_shared_station_parameter("carto_api_key")
        if shared_found:
            clean_shared = shared_carto.strip()
            if clean_shared:
                saved["carto_api_key"] = clean_shared
            elif env_or_secret_carto:
                saved["carto_api_key"] = env_or_secret_carto
            else:
                saved["carto_api_key"] = ""
        elif "carto_api_key" not in saved or not str(saved.get("carto_api_key") or "").strip():
            # No shared key and per-radio DB row is missing or blank: fall back explicitly to env/secret.
            if env_or_secret_carto:
                saved["carto_api_key"] = env_or_secret_carto
            else:
                saved["carto_api_key"] = ""

        if saved:
            errs = self.config.update_from_dict(saved)
            logger.info(
                "Loaded %d persisted parameters from %s (warnings=%d)",
                len(saved),
                self.db.dialect,
                len(errs),
            )
        else:
            logger.info("No persisted parameters found in %s; using defaults", self.db.dialect)
        overridden = self.config.apply_runtime_env_overrides(carto_fallback=env_or_secret_carto)
        if overridden:
            logger.info(
                "Applied runtime env overrides for %d infrastructure field(s): %s",
                len(overridden),
                ", ".join(overridden),
            )
        self._last_shared_param_sync_ts = time.monotonic()

    def sync_shared_station_parameters(self, *, force: bool = False) -> None:
        """Refreshes station-wide shared MySQL parameters (e.g. `carto_api_key`) across live radio pods."""
        if self.db.dialect != "mysql" or not self.db.table_prefix:
            return
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_shared_param_sync_ts) < self._shared_param_sync_ttl_sec:
            return
        self._last_shared_param_sync_ts = now_mono
        try:
            found, shared_carto = self.db.get_shared_station_parameter("carto_api_key")
        except Exception as exc:
            logger.debug("Skipped shared station parameter sync: %s", exc)
            return
        if not found:
            return
        clean_shared = shared_carto.strip()
        if clean_shared:
            self.config.carto_api_key = clean_shared
        else:
            self.config.carto_api_key = read_carto_api_key_from_env_or_files()

    def _get_migration_block_reason(self) -> str:
        """Returns a non-empty reason string if live RF activity currently blocks DB cutover."""
        if self._db_migration_in_progress:
            return "A database migration is already in progress."
        if self.modem.state.link_state == "CONNECTED":
            return "Cannot migrate database while a P2P RF session is CONNECTED. Disconnect first."
        if self.files.active_tx is not None or self.files.active_rx is not None:
            return "Cannot migrate database while a file transfer is active."
        if self._ale_task is not None and not self._ale_task.done():
            return "Cannot migrate database while an ALE hunt is running. Stop ALE first."
        if self.vmail_auto.active_mode:
            return "Cannot migrate database while automated VMail delivery/pickup is active."
        return ""

    def _build_mysql_target_config(
        self,
        *,
        backend: str,
        mysql_host: str = "",
        mysql_port: int = 3306,
        mysql_database: str = "",
        mysql_prefix: str = "",
        mysql_user: str = "",
        mysql_password: str = "",
        mysql_ssl: bool = False,
        mysql_shared_vmail: bool = False,
        use_saved_password: bool = True,
    ) -> DatabaseConfig:
        effective_password = str(mysql_password or "")
        if not effective_password and use_saved_password and self.db.db_config.mysql_password:
            effective_password = self.db.db_config.mysql_password
        return DatabaseConfig(
            backend=backend,
            mysql_host=mysql_host,
            mysql_port=mysql_port,
            mysql_database=mysql_database,
            mysql_prefix=mysql_prefix,
            mysql_user=mysql_user,
            mysql_password=effective_password,
            mysql_ssl=mysql_ssl,
            mysql_shared_vmail=mysql_shared_vmail,
        )

    def get_database_status(self) -> dict[str, Any]:
        """Returns full active database status, table counts, and migration readiness."""
        diag = self.db.get_storage_diagnostics()
        block_reason = self._get_migration_block_reason()
        return {
            **diag,
            "migration_in_progress": self._db_migration_in_progress,
            "can_migrate": not bool(block_reason),
            "block_reason": block_reason,
            "suggested_prefix_rig": self.config.rig,
        }

    def test_database_connection(
        self,
        *,
        mysql_host: str = "",
        mysql_port: int = 3306,
        mysql_database: str = "",
        mysql_prefix: str = "",
        mysql_user: str = "",
        mysql_password: str = "",
        mysql_ssl: bool = False,
        mysql_shared_vmail: bool = False,
        use_saved_password: bool = True,
    ) -> dict[str, Any]:
        """Probes a target MySQL/MariaDB server, privileges, and existing prefixed tables."""
        cfg = self._build_mysql_target_config(
            backend="mysql",
            mysql_host=mysql_host,
            mysql_port=mysql_port,
            mysql_database=mysql_database,
            mysql_prefix=mysql_prefix,
            mysql_user=mysql_user,
            mysql_password=mysql_password,
            mysql_ssl=mysql_ssl,
            mysql_shared_vmail=mysql_shared_vmail,
            use_saved_password=use_saved_password,
        )
        return inspect_mysql_target(cfg)

    async def migrate_database_storage(
        self,
        *,
        target_backend: str,
        mode: str = "migrate",
        mysql_host: str = "",
        mysql_port: int = 3306,
        mysql_database: str = "",
        mysql_prefix: str = "",
        mysql_user: str = "",
        mysql_password: str = "",
        mysql_ssl: bool = False,
        mysql_shared_vmail: bool = False,
        use_saved_password: bool = True,
        mysql_backend_factory: Any = None,
    ) -> dict[str, Any]:
        """Coordinates safe SQLite <-> MySQL migration, hot-swaps active DB, and notifies UI clients."""
        async with self._db_migration_lock:
            block_reason = self._get_migration_block_reason()
            if block_reason:
                raise RuntimeError(block_reason)

            target_cfg = self._build_mysql_target_config(
                backend=target_backend,
                mysql_host=mysql_host,
                mysql_port=mysql_port,
                mysql_database=mysql_database,
                mysql_prefix=mysql_prefix,
                mysql_user=mysql_user,
                mysql_password=mysql_password,
                mysql_ssl=mysql_ssl,
                mysql_shared_vmail=mysql_shared_vmail,
                use_saved_password=use_saved_password,
            )
            self._db_migration_in_progress = True
            try:
                result = await asyncio.to_thread(
                    migrate_storage,
                    self.db,
                    target_cfg,
                    data_dir=self.config.data_dir,
                    mode=mode,
                    mysql_backend_factory=mysql_backend_factory,
                )
                if mode == "attach":
                    self._load_persisted_parameters()
                    self.scheduler.sync_from_config()
                else:
                    self.sync_shared_station_parameters(force=True)
                self._register_cluster_instance()
            finally:
                self._db_migration_in_progress = False

            await self.emit_event("database_updated", result["diagnostics"])
            await self.emit_event("config_updated", self.get_full_status())
            return result

    async def apply_config_updates(self, updates: dict[str, Any]) -> dict[str, Any]:
        reconnect_flag = bool(updates.get("reconnect", False))
        config_updates = {k: v for k, v in updates.items() if k != "reconnect"}
        old_rig_ep = (self.config.rigctld_host, self.config.rigctld_port)
        old_xara_ep = (
            self.config.xara_host,
            self.config.xara_control_port,
            self.config.xara_data_port,
            self.config.xara_kiss_port,
        )
        old_cf = self.config.rigctld_default_cf_hz

        if any(k in config_updates for k in ("tls_enabled", "tls_certfile", "tls_keyfile")):
            raw_enabled = config_updates.get("tls_enabled", self.config.tls_enabled)
            if isinstance(raw_enabled, str):
                next_tls_enabled = raw_enabled.strip().lower() in ("true", "1", "yes", "on")
            else:
                next_tls_enabled = bool(raw_enabled)
            next_tls_certfile = str(config_updates.get("tls_certfile", self.config.tls_certfile) or "").strip()
            next_tls_keyfile = str(config_updates.get("tls_keyfile", self.config.tls_keyfile) or "").strip()
            if next_tls_enabled:
                tls_check = resolve_and_validate_tls(next_tls_certfile, next_tls_keyfile)
                if not tls_check["ok"]:
                    raise ValueError(tls_check["error"])

        old_config = self.config.to_dict()
        errors = self.config.update_from_dict(config_updates)
        if errors:
            self.config.update_from_dict(old_config)
            raise ValueError("; ".join(errors))

        for k in config_updates:
            if hasattr(self.config, k):
                val = getattr(self.config, k)
                if k == "carto_api_key" and val == "" and not str(old_config.get("carto_api_key", "") or "").strip():
                    # Never poison per-radio/shared parameters with blank carto_api_key from unrelated Settings saves.
                    continue
                serialized = json.dumps(val) if isinstance(val, (list, dict)) else str(val)
                self.db.set_parameter(k, serialized)

        if "carto_api_key" in config_updates:
            if not self.config.carto_api_key:
                fallback_carto = read_carto_api_key_from_env_or_files()
                if fallback_carto:
                    self.config.carto_api_key = fallback_carto
            self._last_shared_param_sync_ts = time.monotonic()

        if "away_enabled" in config_updates:
            if self.config.away_enabled:
                self._away_mode_source = "manual"
            else:
                self._away_mode_source = ""
                self._last_ui_activity_ts = time.time()
        elif "auto_away_enabled" in config_updates and not self.config.auto_away_enabled:
            if self._away_mode_source == "auto":
                self._away_mode_source = ""
        if "beacon_enabled" in config_updates and self.config.beacon_enabled and not bool(old_config.get("beacon_enabled")):
            async with self._beacon_lock:
                self._last_beacon_ts = time.time()
                self._next_periodic_beacon_retry_ts = 0.0
        elif "beacon_interval_min" in config_updates:
            async with self._beacon_lock:
                self._next_periodic_beacon_retry_ts = 0.0

        self.rig.state.mode = self.config.rigctld_default_mode
        self.rig.state.passband_hz = self.config.rigctld_default_passband_hz
        if self.config.rigctld_default_cf_hz != old_cf:
            try:
                await self.rig.set_frequency(self.config.rigctld_default_cf_hz)
            except Exception as exc:
                logger.error("Failed to set default CF frequency on rigctld during config update: %s", exc)

        new_rig_ep = (self.config.rigctld_host, self.config.rigctld_port)
        new_xara_ep = (
            self.config.xara_host,
            self.config.xara_control_port,
            self.config.xara_data_port,
            self.config.xara_kiss_port,
        )
        if reconnect_flag or new_rig_ep != old_rig_ep:
            try:
                await self.rig.disconnect()
                await self.rig.connect()
            except Exception as exc:
                logger.error("Failed to reconnect rigctld during config update: %s", exc)
        if reconnect_flag or new_xara_ep != old_xara_ep:
            try:
                await self.modem.reconnect_all(
                    on_calling_freq=self.rig.state.on_calling_freq,
                    is_fm=self.rig.is_fm_mode,
                )
            except Exception as exc:
                logger.error("Failed to reconnect xara during config update: %s", exc)

        self.scheduler.sync_from_config()
        if any(k.startswith("vmail_auto_") for k in config_updates):
            self.vmail_auto.wake()
        if any(k.startswith("grid_buster_") for k in config_updates):
            new_port = int(self.config.grid_buster_radio_port or 2238)
            if self._interlock_lease_held and (
                not self.config.grid_buster_interlock_enabled
                or (self._interlock_lease_port is not None and self._interlock_lease_port != new_port)
            ):
                await self.release_tx_interlock_lease(reason="interlock_config_changed")
            if not self.config.grid_buster_interlock_enabled:
                self._interlock_status.update(
                    {
                        "enabled": False,
                        "fail_closed": bool(self.config.grid_buster_interlock_fail_closed),
                        "lease_ttl_sec": max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60))),
                        "reachable": True,
                        "fail_open_warning": False,
                        "lease_held": False,
                        "blocked": False,
                        "blocking_port": None,
                        "blocking_protocol": None,
                        "reason": "",
                        "error": "",
                    }
                )
            else:
                self._interlock_status.update(
                    {
                        "enabled": True,
                        "fail_closed": bool(self.config.grid_buster_interlock_fail_closed),
                        "lease_ttl_sec": max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60))),
                    }
                )
        self._register_cluster_instance()
        await self.emit_event("config_updated", self.get_full_status())
        return self.config.to_dict()

    # --- Grid Buster Bidirectional Multi-Radio TX Interlock ---
    def get_interlock_status_dict(self) -> dict[str, Any]:
        enabled = bool(self.config.grid_buster_interlock_enabled)
        fail_closed = bool(self.config.grid_buster_interlock_fail_closed)
        ttl_sec = max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60)))
        reachable = True if not enabled else bool(self._interlock_status.get("reachable", True))
        fail_open_warning = bool(enabled and not reachable and not fail_closed)
        return {
            "enabled": enabled,
            "fail_closed": fail_closed,
            "lease_ttl_sec": ttl_sec,
            "url": (self.config.grid_buster_url or "").strip(),
            "radio_port": int(self.config.grid_buster_radio_port or 2238),
            "reachable": reachable,
            "fail_open_warning": fail_open_warning,
            "lease_held": bool(enabled and self._interlock_lease_held),
            "lease_callsign": self._interlock_lease_callsign if self._interlock_lease_held else "",
            "blocked": bool(enabled and self._interlock_status.get("blocked", False)),
            "blocking_port": self._interlock_status.get("blocking_port") if enabled else None,
            "blocking_protocol": self._interlock_status.get("blocking_protocol") if enabled else None,
            "reason": str(self._interlock_status.get("reason") or "") if enabled else "",
            "error": str(self._interlock_status.get("error") or "") if enabled else "",
            "legacy_fallback": bool(self._interlock_status.get("legacy_fallback", False)) if enabled else False,
            "last_check_ts": float(self._interlock_status.get("last_check_ts") or 0.0),
        }

    def _apply_interlock_result(self, res: dict[str, Any], *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        reachable = bool(res.get("reachable", True))
        fail_closed = bool(self.config.grid_buster_interlock_fail_closed)
        fail_open_warning = bool(self.config.grid_buster_interlock_enabled and not reachable and not fail_closed)
        self._interlock_status.update(
            {
                "enabled": bool(self.config.grid_buster_interlock_enabled),
                "fail_closed": fail_closed,
                "lease_ttl_sec": max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60))),
                "reachable": reachable,
                "fail_open_warning": fail_open_warning,
                "lease_held": bool(self._interlock_lease_held),
                "blocked": bool(res.get("blocked", False)),
                "blocking_port": res.get("blocking_port"),
                "blocking_protocol": res.get("blocking_protocol"),
                "reason": str(res.get("reason") or ""),
                "error": str(res.get("error") or ""),
                "legacy_fallback": bool(res.get("legacy_fallback", False)),
                "last_check_ts": ts,
            }
        )

    async def refresh_tx_interlock_status(self, *, operator_initiated: bool = False) -> dict[str, Any]:
        """Probes Grid Buster's TX interlock clearance without acquiring a lease (used for UI badge & Settings Test)."""
        now = time.time()
        self._interlock_last_poll_ts = now
        if not self.config.grid_buster_interlock_enabled:
            self._interlock_status.update(
                {
                    "enabled": False,
                    "reachable": True,
                    "fail_open_warning": False,
                    "blocked": False,
                    "blocking_port": None,
                    "blocking_protocol": None,
                    "reason": "",
                    "error": "",
                    "last_check_ts": now,
                }
            )
            return self.get_interlock_status_dict()
        res = await self.integrations.fetch_grid_buster_interlock_status(operator_initiated=operator_initiated)
        self._apply_interlock_result(res, now=now)
        status = self.get_interlock_status_dict()
        await self.emit_event("interlock_update", status)
        return status

    async def test_grid_buster_interlock(self) -> dict[str, Any]:
        """Live diagnostic check invoked by Settings -> Tab 5 [Test TX Interlock] regardless of enabled toggle."""
        now = time.time()
        res = await self.integrations.fetch_grid_buster_interlock_status(operator_initiated=True)
        if self.config.grid_buster_interlock_enabled:
            self._apply_interlock_result(res, now=now)
            await self.emit_event("interlock_update", self.get_interlock_status_dict())
        return {
            **res,
            "enabled": bool(self.config.grid_buster_interlock_enabled),
            "fail_closed": bool(self.config.grid_buster_interlock_fail_closed),
            "lease_ttl_sec": max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60))),
            "url": (self.config.grid_buster_url or "").strip(),
            "radio_port": int(self.config.grid_buster_radio_port or 2238),
        }

    async def ensure_tx_interlock_lease(
        self,
        *,
        action: str = "TX",
        callsign: str = "",
        operator_initiated: bool = False,
        short_burst: bool = False,
        raise_on_block: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        """Checks Grid Buster TX interlock and acquires/refreshes a TTL lease before transmitting RF."""
        if not self.config.grid_buster_interlock_enabled:
            return {"allowed": True, "skipped": True, "acquired": False, "reason": ""}

        async with self._interlock_lock:
            now = time.time()
            configured_ttl = max(15, min(300, int(self.config.grid_buster_interlock_lease_ttl_sec or 60)))
            req_ttl = min(20, configured_ttl) if short_burst else configured_ttl
            clean_call = str(callsign or "").strip().upper()[:24]
            res = await self.integrations.acquire_grid_buster_tx_lease(
                callsign=clean_call,
                operator_initiated=operator_initiated,
                transmitting=True,
                ttl_sec=req_ttl,
                force=force,
            )
            if res.get("acquired"):
                self._interlock_lease_held = True
                self._interlock_lease_is_burst = bool(
                    short_burst and self.modem.state.link_state == "DISCONNECTED"
                )
                self._interlock_lease_acquired_ts = now
                self._interlock_lease_ttl_sec = int(res.get("ttl_sec") or req_ttl)
                self._interlock_lease_port = int(res.get("port") or self.config.grid_buster_radio_port or 2238)
                if clean_call:
                    self._interlock_lease_callsign = clean_call
            self._apply_interlock_result(res, now=now)
            await self.emit_event("interlock_update", self.get_interlock_status_dict())

            if res.get("fail_open_active") and (now - self._interlock_last_failopen_log_ts) >= 30.0:
                self._interlock_last_failopen_log_ts = now
                self.db.add_datastream_entry(
                    3,
                    "INTERLOCK",
                    f"[TX INTERLOCK WARNING] {res.get('reason') or 'Grid Buster unreachable — operating FAIL-OPEN'}",
                    qso_guid=self.current_qso_guid,
                )

            if not res.get("allowed", False):
                reason = str(res.get("reason") or "Blocked by Grid Buster multi-radio TX interlock")
                logger.warning("[INTERLOCK] Blocked %s: %s", action, reason)
                self.db.add_datastream_entry(
                    3,
                    "INTERLOCK",
                    f"[TX INTERLOCK BLOCKED] {action}: {reason}",
                    qso_guid=self.current_qso_guid,
                )
                if raise_on_block:
                    raise InterlockBlockedError(reason)
            return res

    async def release_tx_interlock_lease(self, *, reason: str = "") -> dict[str, Any]:
        """Releases any active Grid Buster external TX lease held by this XarAC instance."""
        async with self._interlock_lock:
            was_held = self._interlock_lease_held
            held_port = self._interlock_lease_port
            self._interlock_lease_held = False
            self._interlock_lease_is_burst = False
            self._interlock_lease_acquired_ts = 0.0
            self._interlock_lease_port = None
            self._interlock_lease_callsign = ""
            if not was_held:
                self._interlock_status["lease_held"] = False
                return {"ok": True, "released": False, "skipped": True}
            res = await self.integrations.release_grid_buster_tx_lease(port=held_port)
            self._interlock_status["lease_held"] = False
            if reason:
                logger.debug("[INTERLOCK] Released Grid Buster lease (%s, port=%s)", reason, held_port)
            await self.emit_event("interlock_update", self.get_interlock_status_dict())
            return res

    async def _acquire_ptt_interlock_safe(self, callsign: str, short_burst: bool) -> None:
        """Background wrapper for PTT-triggered lease acquisition that logs any unexpected error."""
        try:
            await self.ensure_tx_interlock_lease(
                action="MODEM PTT ON",
                callsign=callsign,
                operator_initiated=False,
                short_burst=short_burst,
                raise_on_block=False,
                force=True,
            )
        except Exception as exc:
            logger.warning("[INTERLOCK] Background PTT lease acquisition failed: %s", exc)

    async def _handle_interlock_telemetry_tick(self, now: float) -> None:
        """Periodic 2s housekeeping: refreshes active leases, releases finished KISS bursts, and polls status."""
        if not self.config.grid_buster_interlock_enabled:
            if self._interlock_lease_held:
                try:
                    await self.release_tx_interlock_lease(reason="interlock_disabled")
                except Exception as exc:
                    logger.warning("[INTERLOCK] Failed releasing lease after disable: %s", exc)
            return

        active_link = self.modem.state.link_state in ("CONNECTING", "CONNECTED")
        active_ptt = bool(self.modem.state.ptt)

        if active_link or active_ptt:
            refresh_after = max(5.0, float(self._interlock_lease_ttl_sec or 60) * 0.5)
            if not self._interlock_lease_held or (now - self._interlock_lease_acquired_ts) >= refresh_after:
                call_hint = (
                    self.modem.state.connected_callsign
                    or self._connecting_callsign
                    or self._interlock_lease_callsign
                )
                try:
                    await self.ensure_tx_interlock_lease(
                        action="SESSION LEASE REFRESH",
                        callsign=call_hint,
                        operator_initiated=False,
                        short_burst=not active_link,
                        raise_on_block=False,
                        force=True,
                    )
                except Exception as exc:
                    logger.warning("[INTERLOCK] Failed to refresh TX interlock lease: %s", exc)
            return

        # Modem is DISCONNECTED and PTT is OFF
        if self._interlock_lease_held:
            try:
                if not self._interlock_lease_is_burst:
                    await self.release_tx_interlock_lease(reason="idle_cleanup")
                else:
                    ptt_quiet_ok = (
                        self._interlock_last_ptt_off_ts >= self._interlock_lease_acquired_ts
                        and (now - self._interlock_last_ptt_off_ts) >= 3.0
                    )
                    burst_elapsed_ok = (now - self._interlock_lease_acquired_ts) >= 8.0
                    if ptt_quiet_ok or burst_elapsed_ok:
                        await self.release_tx_interlock_lease(reason="kiss_burst_complete")
            except Exception as exc:
                logger.warning("[INTERLOCK] Failed releasing idle TX interlock lease: %s", exc)

        if (now - self._interlock_last_poll_ts) >= 5.0:
            try:
                await self.refresh_tx_interlock_status(operator_initiated=False)
            except Exception as exc:
                logger.warning("[INTERLOCK] Periodic interlock status poll failed: %s", exc)

    def note_manual_tune(self) -> None:
        """Records a manual VFO/band change so Auto-Band respects the post-tune cooldown."""
        now = time.time()
        self._pending_cf_return_freq_hz = None
        self._last_qso_or_manual_tune_ts = now
        self.scheduler.note_band_observed(self.rig.state.band, now_ts=now)

    async def refresh_psk_spots(self) -> dict[str, Any]:
        """Fetches live VARAC corridor PSKReporter spots from Grid Buster and updates scheduler scores."""
        self._last_psk_poll_ts = time.time()
        payload = await self.integrations.fetch_grid_buster_varac_spots()
        return self.scheduler.update_psk_corridor_data(payload)

    async def persist_scheduler_config(self) -> None:
        """Persists scheduler entries, scanner frequencies, and allowed bands into SQLite `parameter`."""
        for key in ("schedule_entries", "scanner_frequencies_hz", "auto_band_allowed", "auto_band_cooldown_sec"):
            val = getattr(self.config, key)
            serialized = json.dumps(val) if isinstance(val, (list, dict)) else str(val)
            self.db.set_parameter(key, serialized)

    async def reconnect_backends(self) -> dict[str, Any]:
        rig_ok = False
        modem_status: dict[str, Any] = {}
        try:
            await self.rig.disconnect()
            rig_ok = await self.rig.connect()
        except Exception as exc:
            logger.error("Failed to reconnect rigctld: %s", exc)

        try:
            modem_status = await self.modem.reconnect_all(
                on_calling_freq=self.rig.state.on_calling_freq,
                is_fm=self.rig.is_fm_mode,
            )
        except Exception as exc:
            logger.error("Failed to reconnect xara: %s", exc)
            modem_status = {"error": str(exc)}

        await self.emit_event("backends_reconnected", self.get_full_status())
        return {"rig_connected": rig_ok, "modem": modem_status, "status": self.get_full_status()}

    def _register_cluster_instance(self) -> None:
        self.db.execute(
            """
            INSERT OR REPLACE INTO instance(id, instance_name, callsign, band, frequency, last_heartbeat)
            VALUES (1, ?, ?, ?, ?, ?)
            """,
            (
                self.config.cluster_instance_name,
                self.config.callsign.upper(),
                self.rig.state.band,
                self.rig.state.frequency_hz,
                utc_now_iso(),
            ),
        )

    async def emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.event_broadcaster is not None:
            await self.event_broadcaster({"type": event_type, "data": payload, "timestamp": utc_now_iso()})

    async def startup(self) -> dict[str, Any]:
        self.prune_expired_storage()
        rig_ok = await self.rig.connect()
        if not rig_ok:
            self._last_rig_reconnect_attempt = time.time()
        modem_status = await self.modem.connect_all(
            on_calling_freq=self.rig.state.on_calling_freq,
            is_fm=self.rig.is_fm_mode,
        )
        if not all(modem_status.values()):
            self._last_modem_reconnect_attempt = time.time()
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._background_telemetry_loop())
        self.vmail_auto.start()
        return {"rig_connected": rig_ok, "modem": modem_status}

    def prune_expired_storage(
        self,
        *,
        datastream_ttl_days: int | None = None,
        cqframe_ttl_days: int | None = None,
        vmail_job_ttl_days: int | None = None,
    ) -> dict[str, Any]:
        """Runs TTL retention pruning on `datastream`, `cqframe`, `pathfinder_report`, and terminal `vmail_delivery_job` rows."""
        ds_days = self.config.datastream_ttl_days if datastream_ttl_days is None else int(datastream_ttl_days)
        cq_days = self.config.cqframe_ttl_days if cqframe_ttl_days is None else int(cqframe_ttl_days)
        if vmail_job_ttl_days is None:
            raw_job_days = getattr(self.config, "vmail_job_ttl_days", 30)
            job_days = 30 if raw_job_days is None else int(raw_job_days)
        else:
            job_days = int(vmail_job_ttl_days)
        deleted = self.db.prune_expired_records(
            datastream_ttl_days=ds_days,
            cqframe_ttl_days=cq_days,
            vmail_job_ttl_days=job_days,
        )
        self._last_prune_ts = time.time()
        if (
            deleted["datastream_deleted"]
            or deleted["cqframe_deleted"]
            or deleted.get("pathfinder_deleted")
            or deleted.get("vmail_jobs_deleted")
        ):
            logger.info(
                "[TTL PRUNE] Deleted %d datastream (>%dd), %d cqframe (>%dd), %d pathfinder, %d vmail_jobs (>%dd)",
                deleted["datastream_deleted"],
                ds_days,
                deleted["cqframe_deleted"],
                cq_days,
                deleted.get("pathfinder_deleted", 0),
                deleted.get("vmail_jobs_deleted", 0),
                job_days,
            )
        return {
            **deleted,
            "datastream_ttl_days": ds_days,
            "cqframe_ttl_days": cq_days,
            "vmail_job_ttl_days": job_days,
        }

    async def record_ui_activity(self, source: str = "ui") -> dict[str, Any]:
        """Records operator interaction in the UI, resetting the idle timer and waking Away mode."""
        self._last_ui_activity_ts = time.time()
        woke_from_away = False
        if self.config.auto_away_enabled and self.config.away_enabled:
            self.config.away_enabled = False
            self._away_mode_source = ""
            self.db.set_parameter("away_enabled", "False")
            woke_from_away = True
            logger.info("[AWAY] Operator active (%s) — automatically disabled Away mode", source)
            self.db.add_datastream_entry(
                3,
                self.config.callsign,
                "[AWAY] Operator active in UI — Away mode disabled automatically",
                qso_guid=self.current_qso_guid,
            )
            await self.emit_event("away_changed", {"away_enabled": False, "source": "activity", "status": self.get_full_status()})
        return {
            "away_enabled": self.config.away_enabled,
            "away_mode_source": self._away_mode_source,
            "woke_from_away": woke_from_away,
            "idle_seconds": 0,
        }

    async def check_auto_away(self, now_ts: float | None = None) -> bool:
        """Enables Away mode automatically after `auto_away_timeout_sec` (default 120s) without UI activity."""
        if not self.config.auto_away_enabled or self.config.away_enabled:
            return False
        now = time.time() if now_ts is None else now_ts
        timeout = max(1, int(self.config.auto_away_timeout_sec or 120))
        if (now - self._last_ui_activity_ts) < timeout:
            return False
        self.config.away_enabled = True
        self._away_mode_source = "auto"
        self.db.set_parameter("away_enabled", "True")
        logger.info("[AWAY] No UI activity for %ds — automatically enabled Away mode", timeout)
        self.db.add_datastream_entry(
            3,
            self.config.callsign,
            f"[AWAY] Automatically enabled Away mode after {timeout}s of inactivity",
            qso_guid=self.current_qso_guid,
        )
        await self.emit_event("away_changed", {"away_enabled": True, "source": "auto", "status": self.get_full_status()})
        return True

    async def shutdown(self) -> None:
        self._cancel_ping_timeout()
        self._cancel_outgoing_handshake_timeout()
        self._cancel_qsy_tasks()
        self._cancel_disconnect_fallback()
        self._cancel_pending_smp_tasks()
        await self._cancel_ale_task()
        await self.vmail_auto.stop()
        self._connecting_callsign = ""
        if self._bg_task is not None:
            self._bg_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._bg_task
            self._bg_task = None
        if self._interlock_ptt_task is not None and not self._interlock_ptt_task.done():
            self._interlock_ptt_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._interlock_ptt_task
            self._interlock_ptt_task = None
        await self.release_tx_interlock_lease(reason="shutdown")
        await self.modem.disconnect_all()
        await self.rig.disconnect()

    def _cancel_ping_timeout(self) -> None:
        task = self._ping_timeout_task
        self._ping_timeout_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _cancel_outgoing_handshake_timeout(self) -> None:
        task = self._outgoing_handshake_timeout_task
        self._outgoing_handshake_timeout_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _cancel_vmail_cf_qsy_task(self, *, suppress: bool = False) -> None:
        if suppress:
            self._vmail_cf_qsy_suppressed = True
        task = self._vmail_cf_qsy_task
        self._vmail_cf_qsy_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _cancel_qsy_tasks(self) -> None:
        cur = asyncio.current_task()
        for attr in ("_qsy_retune_task", "_qsy_fallback_task", "_vmail_cf_qsy_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None and not task.done() and task is not cur:
                task.cancel()

    def _note_operator_takeover(self, reason: str) -> None:
        """Marks operator takeover of an active QSO and cancels automated VMail disconnect/CF-QSY timers."""
        if self.modem.state.link_state != "CONNECTED" and not self.current_qso_guid:
            return
        self._operator_took_over_qso = True
        self._cancel_vmail_cf_qsy_task(suppress=True)
        self.vmail_auto.on_operator_takeover(reason=reason)

    async def _flush_deferred_qsy_welcome(self) -> bool:
        """Atomically claims and re-enqueues a CF welcome message deferred ahead of incoming QSY."""
        welcome = self._deferred_qsy_welcome
        if not welcome:
            return False
        self._deferred_qsy_welcome = ""
        if self.modem.state.link_state != "CONNECTED":
            logger.debug("[QSY] Discarding deferred welcome; link not connected")
            return False
        try:
            await self.enqueue_wire_payload(welcome)
            return True
        except Exception as exc:
            logger.warning("[QSY] Failed to re-enqueue deferred welcome: %s — re-queuing", exc)
            if not self._deferred_qsy_welcome and self.modem.state.link_state == "CONNECTED":
                self._deferred_qsy_welcome = welcome
            return False

    def _can_propose_vmail_cf_qsy(self, expected_qso_guid: str) -> bool:
        """Returns True when an active outgoing VMail session on CF is still eligible to propose QSY."""
        return not (
            not expected_qso_guid
            or self.current_qso_guid != expected_qso_guid
            or self.modem.state.link_state != "CONNECTED"
            or not self.outgoing_connection
            or self.outgoing_ping
            or not self.rig.state.on_calling_freq
            or self.pending_qsy_offer_hz is not None
            or (self._qsy_retune_task is not None and not self._qsy_retune_task.done())
            or self.pending_sm_vmail_rx is not None
            or self.active_vmail_tx is not None
            or self._operator_took_over_qso
            or self._vmail_cf_qsy_suppressed
            or self.vmail_auto._pickup_received_count > 0
        )

    def _schedule_vmail_cf_qsy_proposal(self, partner_call: str, expected_qso_guid: str) -> None:
        """Schedules a clear-slot QSY proposal when a `<Q>` peer stays on CF during VMail pickup/delivery."""
        if self._vmail_cf_qsy_suppressed:
            return
        if self._vmail_cf_qsy_task is not None and not self._vmail_cf_qsy_task.done():
            return
        grace = max(0.0, float(self._vmail_cf_qsy_grace_sec))

        async def _propose_after_grace() -> None:
            try:
                if grace > 0:
                    await asyncio.sleep(grace)
                if not self._can_propose_vmail_cf_qsy(expected_qso_guid):
                    return
                chosen_slot = await self._pick_clear_qsy_slot()
                if not self._can_propose_vmail_cf_qsy(expected_qso_guid):
                    return
                target_hz = self.rig.compute_slot_frequency(self.rig.state.calling_freq_hz, chosen_slot)
                slot_lbl = self._format_qsy_slot_label(target_hz)
                logger.info(
                    "[VMAIL AUTO-QSY] Peer %s advertised <Q> on CF without initiating QSY after %.1fs — proposing %s",
                    partner_call,
                    grace,
                    slot_lbl,
                )
                await self._record_qsy_station_notice(
                    partner_call,
                    "Auto-QSY",
                    f"Proposing {slot_lbl} to {partner_call} for VMail exchange...",
                )
                await self.request_qsy(slot=chosen_slot, auto_initiated=True)
            except asyncio.CancelledError:
                logger.debug("[VMAIL AUTO-QSY] Cancelled pending CF QSY proposal for %s", partner_call)
            except Exception as exc:
                logger.warning("[VMAIL AUTO-QSY] Failed proposing CF QSY to %s: %s", partner_call, exc)
            finally:
                if self._vmail_cf_qsy_task is asyncio.current_task():
                    self._vmail_cf_qsy_task = None

        self._vmail_cf_qsy_task = asyncio.create_task(_propose_after_grace())

    def _cancel_disconnect_fallback(self) -> None:
        task = self._disconnect_fallback_task
        self._disconnect_fallback_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _wait_for_disconnect_fallback(self, expected_qso_guid: str) -> None:
        try:
            await asyncio.sleep(self._disconnect_fallback_timeout_sec)
            if (
                (not expected_qso_guid or self.current_qso_guid == expected_qso_guid)
                and self.modem.state.link_state != "DISCONNECTED"
            ):
                logger.warning(
                    "[SESSION] Modem did not emit DISCONNECTED within %.1fs after DISCONNECT — aborting and restoring CF",
                    self._disconnect_fallback_timeout_sec,
                )
                await self.modem.abort_station()
                await self._on_disconnected()
        except asyncio.CancelledError:
            pass
        finally:
            if self._disconnect_fallback_task is asyncio.current_task():
                self._disconnect_fallback_task = None

    def _should_defer_awq_handshake(self, events: list[Any], partner_call: str) -> bool:
        """Defers `3 <Q>` + `de<FC:...>` off CF when a peer greets with `<AWQ>` on Calling Frequency.

        Handles standalone `5 <AWQ>` greetings (`K6IXY->K9AHO`, `N2GWK->KL7QR`, `AK6ST->N8CMB`,
        `KH7JF->ZL2TNB`, `N2GWK->W0TRM`), combined greetings (`29 de KK6QMS <R+02> <S:V>\\r\\n<AWQ>`,
        `11 <AWQ>\\r\\n<VW>`), and `<AWQ>` frames preceded by an away banner or leftover text
        (`141 ---\\r\\n...\\r\\n<AWQ>` observed live on `KD6HWZ`), so waiting VMails and pickups
        auto-QSY off CF instead of stalling on Calling Frequency.
        """
        _ = partner_call
        if not self.rig.state.on_calling_freq:
            return False
        has_awq = False
        allowed_kinds = {
            "away_qsy",
            "away",
            "vmail_waiting",
            "snr_report",
            "services",
            "full_callsign",
            "version_report",
            "frame_length",
            "protocol_version",
            "typing",
            "plain_text",
        }
        for ev in events:
            if ev.kind == "away_qsy":
                has_awq = True
                continue
            if ev.kind in allowed_kinds:
                continue
            return False
        return has_awq

    async def _maybe_auto_propose_awq_qsy(self, partner_call: str, *, saw_vmail_waiting: bool = False) -> bool:
        """Atomically auto-proposes a clear working slot off CF when connected to an `<AWQ>` peer."""
        async with self._awq_qsy_lock:
            if (
                not self.rig.state.on_calling_freq
                or self.pending_qsy_offer_hz is not None
                or self.modem.state.link_state != "CONNECTED"
                or not self.current_qso_guid
            ):
                return False
            if self._qsy_retune_task is not None and not self._qsy_retune_task.done():
                return False
            qso_guid = self.current_qso_guid
            svc_known, allows_park_now, allows_email_now = self._partner_service_flags()
            allows_email_guess = (
                allows_email_now if svc_known else await self._partner_likely_email_gateway(partner_call)
            )
            waiting_vmails = self.vmail.get_waiting_vmails_for_partner(
                partner_call,
                partner_allows_parking=(allows_park_now if svc_known else True),
                partner_allows_email_gw=allows_email_guess,
            )
            if not (
                waiting_vmails
                or saw_vmail_waiting
                or self.config.auto_accept_qsy
                or bool(self.vmail_auto.active_mode)
            ):
                return False
            chosen_slot = await self._pick_clear_qsy_slot()
            # Re-verify session/QSY guards after async awaits in case a manual QSY or disconnect occurred.
            if (
                not self.rig.state.on_calling_freq
                or self.pending_qsy_offer_hz is not None
                or self.modem.state.link_state != "CONNECTED"
                or self.current_qso_guid != qso_guid
                or (self._qsy_retune_task is not None and not self._qsy_retune_task.done())
            ):
                return False
            target_hz = self.rig.compute_slot_frequency(self.rig.state.calling_freq_hz, chosen_slot)
            slot_lbl = self._format_qsy_slot_label(target_hz)
            if waiting_vmails:
                logger.info(
                    "[VMAIL AUTO-QSY] Peer %s greeted with <AWQ> with %d VMail(s) waiting — auto-proposing QSY to Slot %+d",
                    partner_call,
                    len(waiting_vmails),
                    chosen_slot,
                )
            elif saw_vmail_waiting:
                logger.info(
                    "[VMAIL AUTO-QSY] Peer %s greeted with <AWQ> + <VW> (VMail waiting) — auto-proposing QSY to %s",
                    partner_call,
                    slot_lbl,
                )
            else:
                logger.info(
                    "[QSY] Peer %s greeted with <AWQ> — auto-proposing QSY to %s",
                    partner_call,
                    slot_lbl,
                )
            await self._record_qsy_station_notice(
                partner_call,
                "Auto-QSY",
                f"{partner_call} requested off-CF move (<AWQ>) — moving to {slot_lbl}...",
            )
            await self.request_qsy(slot=chosen_slot, auto_initiated=True)
            return True

    async def _flush_deferred_awq_handshake(self) -> bool:
        """Atomically flushes a CF-deferred `<AWQ>` outgoing handshake under `_handshake_lock`."""
        partner_call = self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "REMOTE"
        return await self._send_outgoing_handshake_once(
            partner_call,
            self.current_qso_guid,
            require_deferred=True,
        )

    async def _flush_deferred_incoming_awq_delivery(self, partner_call: str = "") -> bool:
        """Flushes an incoming `<AWQ>` responder handshake, welcome, and waiting VMails once off Calling Frequency."""
        async with self._handshake_lock:
            target_partner = (partner_call or self._deferred_incoming_awq_partner or "").strip().upper()
            if (
                not self._deferred_incoming_awq_partner
                or self.outgoing_connection
                or self.incoming_ping
                or self.modem.state.link_state != "CONNECTED"
                or not target_partner
            ):
                return False
            self._deferred_incoming_awq_partner = ""
            hs = build_handshake_frame(
                self.config,
                initial_snr_db=self.modem.state.his_snr_last,
                qsy_capable=False,
            )
            await self.enqueue_wire_payload(hs)
        if self.config.send_welcome_on_connect and (
            not self.config.away_enabled or self.config.send_welcome_when_away
        ):
            welcome_expanded, _, _ = expand_canned_macros(
                self.config.welcome_message,
                self.config,
                partner=self.partner_profile,
                schedule_summary=self.scheduler.format_schedule_summary(),
                snr_report=f"{self.modem.state.his_snr_last:+03d}",
            )
            await self.send_chat_message(welcome_expanded, operator_initiated=False)
        _, allows_park, allows_email = self._partner_service_flags()
        await self._queue_waiting_vmails_for_partner(
            target_partner,
            partner_allows_parking=allows_park,
            partner_allows_email_gw=allows_email,
        )
        return True

    def _partner_service_flags(self) -> tuple[bool, bool, bool]:
        """Returns `(services_known, allows_parking, allows_email_gw)` for the current partner."""
        raw = str(self.partner_profile.get("services", "") or "").upper()
        if not raw:
            return False, False, False
        return True, ("V" in raw), ("E" in raw)

    async def _partner_likely_email_gateway(self, partner_call: str) -> bool:
        """Checks live `<S:...>` services or latest heard `cqframe` to see if partner advertises Email Gateway."""
        known, _, allows_email = self._partner_service_flags()
        if known:
            return allows_email
        base = partner_call.split("/")[0].split("-")[0].upper()
        if not base:
            return False
        row = await asyncio.to_thread(
            self.db.query_one,
            "SELECT is_email_gateway FROM cqframe WHERE UPPER(from_callsign) = ? OR UPPER(from_callsign) LIKE ? ORDER BY id DESC LIMIT 1",
            (base, f"{base}-%"),
        )
        if row is not None:
            return bool(row.get("is_email_gateway"))
        return True

    async def _send_outgoing_handshake_once(
        self,
        partner_call: str,
        expected_qso_guid: str,
        *,
        require_deferred: bool = False,
    ) -> bool:
        """Atomically sends the compact VarAC outgoing handshake once under `_handshake_lock`."""
        sent = False
        async with self._handshake_lock:
            if (
                (require_deferred and not self._deferred_awq_handshake)
                or not self.outgoing_connection
                or self.outgoing_ping
                or self.outgoing_handshake_sent
                or not expected_qso_guid
                or self.current_qso_guid != expected_qso_guid
                or self.modem.state.link_state != "CONNECTED"
            ):
                if self.outgoing_handshake_sent:
                    self._deferred_awq_handshake = False
                return False
            was_deferred = self._deferred_awq_handshake
            self.outgoing_handshake_sent = True
            self._deferred_awq_handshake = False
            hs = build_handshake_frame(
                self.config,
                initial_snr_db=self.modem.state.his_snr_last,
                qsy_capable=False,
                is_outgoing=True,
            )
            try:
                # VarAC v16.1.0 outgoing handshake:
                # - On Calling Frequency (`Slot 0`), prepend standalone `3 <Q>` so interactive peers
                #   evaluating `StartsWith("<Q>")` know QSY is supported, followed by `de <CALL> <R±XX>`.
                # - Already off Calling Frequency (e.g. after `<AWQ>` QSY to Slot +1), omit redundant
                #   `3 <Q>` to match live Windows VarAC callers (`W0TRM`, `KK6QMS`, `KW9Q`).
                if self.rig.state.on_calling_freq:
                    await self.enqueue_wire_payload("<Q>")
                await self.enqueue_wire_payload(hs)
            except Exception:
                self.outgoing_handshake_sent = False
                self._deferred_awq_handshake = was_deferred
                raise
            self._cancel_outgoing_handshake_timeout()
            sent = True
        if sent:
            # Gate outbound parked/Email-GW VMail queuing strictly on the partner's advertised `<S:...>` flags.
            _, allows_park, allows_email = self._partner_service_flags()
            await self._queue_waiting_vmails_for_partner(
                partner_call,
                partner_allows_parking=allows_park,
                partner_allows_email_gw=allows_email,
            )
        return sent

    def _is_remote_rx_active(self) -> bool:
        if self.modem.state.busy and not self.modem.state.ptt:
            return True
        if self._last_rx_activity_ts > 0 and (time.time() - self._last_rx_activity_ts) < self._outgoing_handshake_rx_recent_sec:
            return True
        return False

    async def _wait_for_outgoing_handshake_timeout(self, partner_call: str, expected_qso_guid: str) -> None:
        try:
            await asyncio.sleep(self._outgoing_handshake_timeout_sec)
            if (
                self._outgoing_handshake_rx_grace_sec > 0
                and self.outgoing_connection
                and not self.outgoing_ping
                and not self.outgoing_handshake_sent
                and self.current_qso_guid == expected_qso_guid
                and self.modem.state.link_state == "CONNECTED"
                and self._is_remote_rx_active()
            ):
                logger.info(
                    "[SESSION] Remote RX still active from %s at %.1fs; deferring fallback handshake up to %.1fs",
                    partner_call,
                    self._outgoing_handshake_timeout_sec,
                    self._outgoing_handshake_rx_grace_sec,
                )
                grace_deadline = time.time() + self._outgoing_handshake_rx_grace_sec
                while (
                    self.outgoing_connection
                    and not self.outgoing_ping
                    and not self.outgoing_handshake_sent
                    and self.current_qso_guid == expected_qso_guid
                    and self.modem.state.link_state == "CONNECTED"
                    and self._is_remote_rx_active()
                ):
                    remaining = grace_deadline - time.time()
                    if remaining <= 0:
                        self._last_rx_activity_ts = 0.0
                        break
                    await asyncio.sleep(min(0.5, max(0.02, remaining)))
                if self.modem.state.link_state != "CONNECTED" or self.current_qso_guid != expected_qso_guid:
                    self._last_rx_activity_ts = 0.0
            if (
                self.outgoing_connection
                and not self.outgoing_ping
                and not self.outgoing_handshake_sent
                and self.current_qso_guid == expected_qso_guid
                and self.modem.state.link_state == "CONNECTED"
            ):
                logger.info(
                    "[SESSION] No remote greeting from %s after %.1fs; sending compact outgoing handshake",
                    partner_call,
                    self._outgoing_handshake_timeout_sec,
                )
                await self._send_outgoing_handshake_once(partner_call, expected_qso_guid)
        except asyncio.CancelledError:
            pass
        finally:
            if self._outgoing_handshake_timeout_task is asyncio.current_task():
                self._outgoing_handshake_timeout_task = None

    async def _wait_for_ping_snr_timeout(self, partner_call: str, expected_qso_guid: str) -> None:
        try:
            await asyncio.sleep(self._ping_snr_timeout_sec)
            should_disconnect = False
            async with self._ping_reply_lock:
                if (
                    self.outgoing_ping
                    and not self.ping_reply_sent
                    and self.current_qso_guid == expected_qso_guid
                    and self.modem.state.link_state == "CONNECTED"
                ):
                    logger.warning(
                        "[PING] Timeout (%.1fs) waiting for SNR report from %s",
                        self._ping_snr_timeout_sec,
                        partner_call,
                    )
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[PING RESULT] Timeout — no SNR report received from {partner_call}",
                        qso_guid=self.current_qso_guid,
                    )
                    await self.emit_event(
                        "ping_timeout",
                        {"callsign": partner_call, "timeout_sec": self._ping_snr_timeout_sec},
                    )
                    should_disconnect = True
            if should_disconnect:
                await self.modem.disconnect_station()
        except asyncio.CancelledError:
            pass
        finally:
            if self._ping_timeout_task is asyncio.current_task():
                self._ping_timeout_task = None

    async def _telemetry_tick_once(self) -> None:
        now = time.time()
        try:
            if not self.rig.state.connected:
                if (
                    not self.modem.state.ptt
                    and (now - self._last_rig_reconnect_attempt) >= self._rig_reconnect_interval_sec
                ):
                    self._last_rig_reconnect_attempt = now
                    should_init = self.config.rigctld_init_on_startup and not self.rig.state.initialized
                    reconnected = await self.rig.connect(run_init=should_init)
                    if reconnected:
                        logger.info(
                            "Automatically reconnected to rigctld at %s:%s (init=%s)",
                            self.config.rigctld_host,
                            self.config.rigctld_port,
                            should_init,
                        )
                        await asyncio.wait_for(self.rig.poll_telemetry(), timeout=8.0)
            elif not self.modem.state.ptt:
                await asyncio.wait_for(self.rig.poll_telemetry(), timeout=8.0)

            self.modem.set_fm_mode(self.rig.is_fm_mode)

            modem_missing = not (
                self.modem.state.control_connected
                and self.modem.state.data_connected
                and self.modem.state.kiss_connected
            )
            if (
                modem_missing
                and not self.modem.state.ptt
                and (now - self._last_modem_reconnect_attempt) >= self._modem_reconnect_interval_sec
            ):
                self._last_modem_reconnect_attempt = now
                before = (
                    self.modem.state.control_connected,
                    self.modem.state.data_connected,
                    self.modem.state.kiss_connected,
                )
                status = await self.modem.ensure_connected(
                    on_calling_freq=self.rig.state.on_calling_freq,
                    is_fm=self.rig.is_fm_mode,
                )
                after = (
                    bool(status.get("control")),
                    bool(status.get("data")),
                    bool(status.get("kiss")),
                )
                if after != before:
                    logger.info(
                        "Automatically reconnected xara modem sockets at %s:%s/%s/%s (control=%s data=%s kiss=%s)",
                        self.config.xara_host,
                        self.config.xara_control_port,
                        self.config.xara_data_port,
                        self.config.xara_kiss_port,
                        after[0],
                        after[1],
                        after[2],
                    )

            if (
                self._pending_cf_return_freq_hz is not None
                and self.config.auto_return_cf_on_disconnect
                and self.modem.state.link_state == "DISCONNECTED"
                and not self.modem.state.ptt
                and not self.rig.state.sniffer_active
                and self.rig.state.connected
            ):
                target_cf = int(self._pending_cf_return_freq_hz)
                if abs(self.rig.state.frequency_hz - target_cf) < 50:
                    self._pending_cf_return_freq_hz = None
                else:
                    await self.rig.set_frequency(target_cf)
                    if self.rig.state.connected and abs(self.rig.state.frequency_hz - target_cf) < 50:
                        self._pending_cf_return_freq_hz = None
                        await self.modem.set_bandwidth(500)
                        logger.info("[SESSION] Recovered Calling Frequency return to %d Hz", target_cf)

            if self.cq_slot_wait_until > 0 and now >= self.cq_slot_wait_until:
                self.cq_slot_wait_until = 0.0
                if self.modem.state.link_state == "DISCONNECTED":
                    await self.rig.set_frequency(self.rig.state.calling_freq_hz)
                    await self.modem.set_bandwidth(500)

            # Periodically refresh Grid Buster VARAC PSKReporter corridor spots
            psk_interval = max(15, int(self.config.auto_band_psk_poll_sec or 60))
            if self.config.grid_buster_url and (now - self._last_psk_poll_ts) >= psk_interval:
                await self.refresh_psk_spots()

            # Maintain Grid Buster TX interlock lease refresh, burst release & live badge status
            await self._handle_interlock_telemetry_tick(now)

            # Track busy hold for scanner / auto-band safety
            if self.modem.state.busy or self.modem.state.ptt:
                self._busy_hold_until_ts = max(self._busy_hold_until_ts, now + self.scheduler.busy_hold_sec)

            self.scheduler.note_band_observed(self.rig.state.band, now_ts=now)

            # Execute Multi-Band Scanner or PSKReporter Auto-Band strictly when idle & safe
            idle_for_band_hop = (
                self.modem.state.link_state == "DISCONNECTED"
                and not self.modem.state.ptt
                and not self.modem.state.busy
                and self.cq_slot_wait_until == 0.0
                and not self.scheduler.ale_active
                and not self.vmail_auto.is_holding_band()
                and now >= self._busy_hold_until_ts
            )
            if idle_for_band_hop and self.scheduler.scanner_active:
                if (now - self._last_scanner_step_ts) >= self.scheduler.scan_interval_sec:
                    nxt_freq = self.scheduler.next_scanner_frequency()
                    if nxt_freq and nxt_freq != self.rig.state.frequency_hz:
                        self._last_scanner_step_ts = now
                        await self.rig.set_frequency(nxt_freq)
                        await self.modem.set_bandwidth(500)
                        if self.scheduler.send_beacon_on_step and not self.config.ptt_disabled:
                            await self.transmit_beacon(operator_initiated=False)
            elif idle_for_band_hop and self.config.auto_band_enabled:
                cooldown = max(30, int(self.config.auto_band_cooldown_sec or 120))
                if (now - self._last_qso_or_manual_tune_ts) >= cooldown and (now - self._last_autoband_eval_ts) >= 30.0:
                    self._last_autoband_eval_ts = now
                    decision = self.scheduler.evaluate_autoband(current_band=self.rig.state.band, now_ts=now)
                    target_band = decision.get("target_band")
                    target_freq = decision.get("target_freq_hz")
                    if target_band and target_freq and int(target_freq) != self.rig.state.frequency_hz:
                        self._last_qso_or_manual_tune_ts = now
                        await self.rig.initialize_radio_for_varac(target_band=str(target_band))
                        await self.modem.set_bandwidth(500)
                        self.scheduler.note_band_observed(str(target_band), now_ts=now)
                        self.db.add_datastream_entry(
                            3,
                            self.config.callsign,
                            f"[AUTO-BAND] Switched to {target_band} ({int(target_freq) / 1e6:.6f} MHz) — {decision.get('reason', '')}",
                            qso_guid=self.current_qso_guid,
                        )
                        await self.emit_event("auto_band_switch", decision)
                        if decision.get("send_beacon") and not self.config.ptt_disabled:
                            await self.transmit_beacon(operator_initiated=False)

            await self._maybe_transmit_periodic_beacon(now)
            await self.check_auto_away(now_ts=now)
            if (now - self._last_prune_ts) >= 21600.0:
                self.prune_expired_storage()

            await self.emit_event("telemetry_tick", self.get_full_status())
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning("Telemetry poll timed out; resetting rigctld connection for auto-reconnect")
            await self.rig.disconnect()
        except Exception as exc:
            logger.debug("Telemetry poll error: %s", exc)

    async def _background_telemetry_loop(self) -> None:
        while True:
            await asyncio.sleep(2.0)
            if self._db_migration_in_progress:
                continue
            await self._telemetry_tick_once()

    # --- Subsystem 1: P2P Session Lifecycle & Handshake ---
    async def initiate_connect(
        self,
        callsign: str,
        via: str = "",
        bandwidth: int = 2300,
        is_ping: bool = False,
        *,
        operator_initiated: bool = True,
    ) -> dict[str, Any]:
        if self.config.ptt_disabled:
            raise ValueError("PTT is currently disabled (RX-only mode).")
        target_call = callsign.strip().upper()
        via_clean = via.strip().upper()
        await self.ensure_tx_interlock_lease(
            action=f"{'PING' if is_ping else 'CONNECT'} {target_call}",
            callsign=target_call,
            operator_initiated=operator_initiated,
            short_burst=False,
            raise_on_block=True,
        )
        try:
            await self.rig.ensure_no_drift_before_tx()
        except Exception:
            await self.release_tx_interlock_lease(reason="drift_check_failed")
            raise
        bw = 500 if self.rig.state.on_calling_freq else bandwidth
        self.outgoing_ping = bool(is_ping)
        self._away_reply_sent_in_qso = False
        self._away_reply_sent_qso_guid = ""
        logger.info(
            "[SESSION] Calling %s%s (BW %d Hz%s)",
            target_call,
            f" VIA {via_clean}" if via_clean else "",
            bw,
            ", PING" if is_ping else "",
        )
        try:
            await self.modem.connect_station(target_call, via=via_clean, bw_hz=bw, is_ping=is_ping)
        except Exception as exc:
            self.outgoing_ping = False
            self.outgoing_connection = False
            self._connecting_callsign = ""
            if self.modem.state.link_state != "CONNECTED":
                self.current_qso_guid = ""
                self.modem.state.link_state = "DISCONNECTED"
                self.modem.state.connected_callsign = ""
                await self.release_tx_interlock_lease(reason="connect_failed")
            logger.warning("[SESSION] Connect to %s failed: %s", target_call, exc)
            self.db.add_datastream_entry(
                3,
                target_call,
                f"[CONNECT FAILED] {target_call}: {exc}",
            )
            await self.emit_event(
                "session_connect_failed",
                {"callsign": target_call, "bandwidth": bw, "reason": str(exc)},
            )
            raise
        self._connecting_callsign = target_call
        self._connecting_bw = bw
        self.db.add_datastream_entry(
            3,
            target_call,
            f"[CALLING] Calling {target_call}{f' via {via_clean}' if via_clean else ''} (BW: {bw} Hz{', PING' if is_ping else ''})...",
        )
        await self.emit_event("session_connecting", {"callsign": target_call, "bandwidth": bw, "is_ping": is_ping})
        return self.get_full_status()

    async def disconnect_session(self) -> dict[str, Any]:
        if self.modem.state.link_state == "CONNECTED":
            self._cancel_qsy_tasks()
            self.disconnect_after_tx_empty = False
            await self.send_wire_text("<END>")
            if self.modem.state.control_connected:
                # Let xara finish delivering `<END>` and `QRT` on the active working slot before
                # `handle_modem_control_event("DISCONNECTED")` triggers `_on_disconnected()` to
                # restore Calling Frequency and `BW500` without mid-link `WRONG` or CF retries.
                # Arm a bounded fallback timer so a dropped/wedged modem never strands the VFO off-CF.
                self._cancel_disconnect_fallback()
                self._disconnect_fallback_task = asyncio.create_task(
                    self._wait_for_disconnect_fallback(self.current_qso_guid)
                )
                await self.modem.disconnect_station()
                return self.get_full_status()
        self._cancel_disconnect_fallback()
        await self.modem.disconnect_station()
        await self._on_disconnected()
        return self.get_full_status()

    async def abort_session(self) -> dict[str, Any]:
        await self.modem.abort_station()
        await self._on_disconnected()
        return self.get_full_status()

    async def handle_modem_control_event(self, line: str) -> None:
        upper = line.upper()
        tokens = upper.split()
        is_buffer_empty = upper == "BUFFEREMPTY" or (
            len(tokens) == 2 and tokens[0] == "BUFFER" and tokens[1] == "0"
        )
        is_clean_tx = upper.startswith("CLEANTXBUFFER") and "FAILED" not in upper
        if upper == "PTT ON":
            self._ptt_off_event.clear()
            self._ptt_on_event.set()
            await self.rig.set_ptt(True)
            if self.config.grid_buster_interlock_enabled and not self._interlock_lease_held:
                if self._interlock_ptt_task is None or self._interlock_ptt_task.done():
                    self._interlock_ptt_task = asyncio.create_task(
                        self._acquire_ptt_interlock_safe(
                            self.modem.state.connected_callsign or self._connecting_callsign,
                            self.modem.state.link_state == "DISCONNECTED",
                        )
                    )
        elif upper == "PTT OFF":
            self._ptt_on_event.clear()
            self._ptt_off_event.set()
            self._interlock_last_ptt_off_ts = time.time()
            await self.rig.set_ptt(False)
        elif upper.startswith("CONNECTED "):
            logger.info("MODEM CTRL: %s", line)
            await self._on_connected(line)
        elif upper == "DISCONNECTED":
            logger.info("MODEM CTRL: %s", line)
            await self._on_disconnected()
        elif is_buffer_empty or is_clean_tx:
            logger.info("MODEM CTRL: %s", line)
            if is_buffer_empty:
                self._last_peer_rx_mono = asyncio.get_running_loop().time()
            self.currently_sending = ""
            if self.in_queue:
                await self._flush_next_in_queue()
            if is_buffer_empty:
                if self.currently_sending:
                    # A queued frame just moved into `currently_sending`; signal drain progress without marking empty.
                    self._buffer_progress_event.set()
                else:
                    # Both `currently_sending` and `in_queue` are completely drained.
                    self._buffer_empty_event.set()
                    self._buffer_progress_event.set()
                    await self._mark_qsy_activity()
                    self.vmail_auto.on_tx_buffer_drained()
                    if self.disconnect_after_tx_empty and self.modem.state.link_state == "CONNECTED":
                        self.disconnect_after_tx_empty = False
                        await self.modem.disconnect_station()
        elif upper == "BUSY ON":
            if not self.modem.state.ptt:
                self._last_rx_activity_ts = time.time()
        elif upper == "BUSY OFF":
            pass
        elif upper == "WRONG":
            failed_wrong_call = ""
            if self.modem.state.link_state == "DISCONNECTED" and not self.current_qso_guid:
                failed_wrong_call = self._connecting_callsign
                self.outgoing_ping = False
                self._connecting_callsign = ""
                await self.release_tx_interlock_lease(reason="modem_wrong")
            self.vmail_auto.on_session_disconnected(failed_call=failed_wrong_call, reason="xara WRONG")
            self.db.add_datastream_entry(
                3,
                "MODEM",
                "[MODEM] xara rejected command with WRONG (channel may be busy — retry once BUSY clears)",
                qso_guid=self.current_qso_guid,
            )
            await self.emit_event(
                "modem_wrong",
                {
                    "busy": self.modem.state.busy,
                    "link_state": self.modem.state.link_state,
                },
            )
        elif upper.startswith("SN "):
            self._last_rx_activity_ts = time.time()
            self._last_peer_rx_mono = asyncio.get_running_loop().time()
            self._rx_activity_event.set()
            await self._mark_qsy_activity()
            if self.current_qso_guid:
                self.db.record_snr_sample(self.current_qso_guid, "RCVD", self.modem.state.his_snr_last)
        elif upper.startswith("BITRATE"):
            if "TX" not in upper.split():
                self._last_rx_activity_ts = time.time()
                self._last_peer_rx_mono = asyncio.get_running_loop().time()
                self._rx_activity_event.set()
            await self._mark_qsy_activity()
        elif upper.startswith("CQFRAME "):
            parts = line.split()
            if len(parts) >= 2:
                cq_call = parts[1].strip().upper()
                cq_bw = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 2300
                row = self.db.add_cqframe(
                    frame_type_id=2,
                    from_callsign=cq_call,
                    band=self.rig.state.band,
                    frequency=self.rig.state.frequency_hz,
                    bandwidth=cq_bw,
                    snr=self.modem.state.his_snr_last,
                    slot=self.rig.state.slot,
                    locator="",
                    data=f"VARA CQFRAME ({cq_bw} Hz)",
                )
                self._schedule_relay_smp_notify(cq_call)
                self.vmail_auto.on_rf_station_heard(
                    callsign=cq_call,
                    band=self.rig.state.band,
                    frequency_hz=self.rig.state.frequency_hz,
                    slot=self.rig.state.slot,
                    snr=self.modem.state.his_snr_last,
                    kind="CQ",
                )
                await self.emit_event("kiss_cqframe", row)
        await self.emit_event("modem_control", {"line": line, "status": self.get_full_status()})

    async def _on_connected(self, raw_line: str) -> None:
        parts = raw_line.split()
        src = parts[1].upper() if len(parts) > 1 else ""
        dest = parts[2].upper() if len(parts) > 2 else ""
        src_base = src.split("/")[0].split("-")[0] if src else ""
        my_base = self.config.callsign.split("/")[0].split("-")[0].upper()
        is_outgoing = (src_base == my_base) if src_base else self.outgoing_ping

        partner_raw = self.modem.state.connected_callsign or (dest if is_outgoing else src) or "UNKNOWN"
        is_ping = dest.endswith("-T") or partner_raw.endswith("-T") or self.outgoing_ping
        clean_partner = partner_raw.removesuffix("-T").upper()
        self.modem.state.link_state = "CONNECTED"
        self.modem.state.connected_callsign = clean_partner

        if self.config.grid_buster_interlock_enabled:
            await self.ensure_tx_interlock_lease(
                action=f"CONNECTED {clean_partner}",
                callsign=clean_partner,
                operator_initiated=False,
                short_burst=False,
                raise_on_block=False,
                force=True,
            )

        # Check blocklist
        contact = self.db.query_one("SELECT * FROM contact WHERE callsign = ?", (clean_partner,))
        if contact and int(contact.get("is_blocked", 0)) == 1:
            await self.modem.disconnect_station()
            return

        self._cancel_ping_timeout()
        self._cancel_outgoing_handshake_timeout()
        self._cancel_qsy_tasks()
        self._cancel_disconnect_fallback()
        self._pending_cf_return_freq_hz = None
        self._connecting_callsign = ""
        self._pre_qsy_freq_hz = None
        self._qsy_activity_seen = False
        self._qsy_retune_mono = 0.0
        self._last_peer_rx_mono = 0.0
        self._deferred_qsy_welcome = ""
        self._last_welcome_wire = ""
        self._operator_took_over_qso = False
        self._vmail_cf_qsy_suppressed = False
        self._last_rx_activity_ts = 0.0
        self._rx_activity_event.clear()
        self.reassembler.reset()
        self.freq_upon_connection = self.rig.state.frequency_hz
        self.incoming_ping = is_ping and not is_outgoing
        self.outgoing_ping = is_ping and is_outgoing
        self.outgoing_connection = bool(is_outgoing)
        self.outgoing_handshake_sent = False
        self._deferred_awq_handshake = False
        self._deferred_incoming_awq_partner = ""
        self._away_reply_sent_in_qso = False
        self._away_reply_sent_qso_guid = ""
        self._last_typing_tx_ts = 0.0
        self.disconnect_after_tx_empty = False
        self.ping_reply_sent = False
        self.my_snr_report = "+00"
        self.lh_peeked_in_qso = False
        self.pending_qsy_offer_hz = None
        self.pending_qsy_offer_direction = ""
        self._reset_qsy_state()
        self.cq_slot_wait_until = 0.0
        if self.rig.state.on_calling_freq and not is_ping:
            self.cf_qso_warn_until = time.time() + self.config.cf_qso_warning_seconds
        else:
            self.cf_qso_warn_until = 0.0

        self.partner_profile = {
            "callsign": clean_partner,
            "full_callsign": clean_partner,
            "name": (contact or {}).get("name", ""),
            "qth": (contact or {}).get("qth", ""),
            "locator": (contact or {}).get("locator", ""),
            "rig": (contact or {}).get("rig", ""),
            "power": (contact or {}).get("power", ""),
            "antenna": (contact or {}).get("antenna", ""),
            "email": (contact or {}).get("email", ""),
            "services": "",
            "varac_version": "",
            "vara_version": "",
        }
        if self.partner_profile["locator"]:
            self.partner_profile.update(
                compute_distance_and_bearing(self.config.locator, self.partner_profile["locator"])
            )

        self.current_qso_guid = self.db.create_qso(
            callsign=clean_partner,
            my_callsign=self.config.full_callsign or self.config.callsign,
            frequency=self.rig.state.frequency_hz,
            band=self.rig.state.band,
            bandwidth=self.modem.state.bandwidth_hz,
            is_ping=is_ping,
            me_away=self.config.away_enabled,
            my_power=self.config.power,
            my_rig=self.config.rig,
            my_antenna=self.config.antenna,
        )
        self.db.add_datastream_entry(
            3,
            clean_partner,
            f"CONNECTED TO {clean_partner} (BW: {self.modem.state.bandwidth_hz} FREQ: {self.rig.state.frequency_hz})",
            qso_guid=self.current_qso_guid,
        )
        self.db.execute(
            "INSERT INTO cluster_connected_stations(instance_id, callsign, band, frequency, connected_since) VALUES (1, ?, ?, ?, ?)",
            (clean_partner, self.rig.state.band, self.rig.state.frequency_hz, utc_now_iso()),
        )
        if not is_ping:
            dir_label = "Outgoing" if is_outgoing else "Incoming"
            st_row = self.db.add_station_entry(
                partner_callsign=clean_partner,
                sender_callsign=clean_partner if not is_outgoing else self.config.callsign,
                direction="sys",
                category="session",
                subject=f"{dir_label} QSO Connected",
                body=f"{dir_label} QSO on {self.rig.state.band} ({self.rig.state.frequency_hz / 1e6:.6f} MHz, BW {self.modem.state.bandwidth_hz} Hz)",
                qso_guid=self.current_qso_guid,
                read_status=1,
                frequency_hz=self.rig.state.frequency_hz,
                band=self.rig.state.band,
                snr=f"{self.modem.state.his_snr_last:+03d}",
            )
            await self.emit_event("station_event", {"entry": st_row, "chat_counts": self.db.get_unread_chat_summary()})
        await self.emit_event(
            "session_connected",
            {
                "callsign": clean_partner,
                "direction": "outgoing" if is_outgoing else "incoming",
                "is_ping": is_ping,
                "frequency_hz": self.rig.state.frequency_hz,
                "band": self.rig.state.band,
                "bandwidth_hz": self.modem.state.bandwidth_hz,
                "away_enabled": self.config.away_enabled,
                "qso_guid": self.current_qso_guid,
            },
        )

        if self.scheduler.ale_active:
            target_base = base_callsign(self.scheduler.ale_target_callsign)
            if target_base and base_callsign(clean_partner) == target_base:
                self._ale_connect_outcome = "connected"
                self._ale_connect_outcome_event.set()
            elif not is_outgoing:
                self._ale_connect_outcome = "incoming_other"
                self._ale_connect_outcome_event.set()

        self.vmail_auto.on_session_connected(clean_partner, is_outgoing=is_outgoing)

        # Ping fast path (VarAC v16.1.0 turn order: called station transmits SNR report first)
        if is_ping:
            if self.outgoing_ping:
                self.db.add_datastream_entry(
                    3,
                    clean_partner,
                    f"[PING] Connected to {clean_partner}-T — waiting for remote SNR report...",
                    qso_guid=self.current_qso_guid,
                )
                self._ping_timeout_task = asyncio.create_task(
                    self._wait_for_ping_snr_timeout(clean_partner, self.current_qso_guid)
                )
                return
            self.db.add_datastream_entry(
                3,
                clean_partner,
                f"[PING] Incoming Ping from {clean_partner} — sending SNR reply...",
                qso_guid=self.current_qso_guid,
            )
            hs = build_handshake_frame(
                self.config,
                initial_snr_db=self.modem.state.his_snr_last,
                qsy_capable=False,
            )
            await self.enqueue_wire_payload(hs)
            self.disconnect_after_tx_empty = True
            return

        # Normal outgoing connection: wait for the called station's Away/Welcome + SNR frame
        # (VarAC v16.1.0 responder-first turn order) with a fallback timeout for quiet peers.
        if is_outgoing:
            self.db.add_datastream_entry(
                3,
                clean_partner,
                f"[SESSION] Connected to {clean_partner} — waiting for remote greeting...",
                qso_guid=self.current_qso_guid,
            )
            self._outgoing_handshake_timeout_task = asyncio.create_task(
                self._wait_for_outgoing_handshake_timeout(clean_partner, self.current_qso_guid)
            )
            return

        # Incoming normal connection (non-ping): VarAC v16.1.0 responder-first turn order
        if not self.incoming_ping:
            if self.config.away_enabled and self.config.away_auto_qsy and self.rig.state.on_calling_freq:
                # Real Windows VarAC v16.1.0 Away+Auto-QSY peers (verified live on KH7JF, WX5OKE,
                # N9PMI, KC0TAF, VO1CBL) emit `5 <AWQ>` — or `11 <AWQ>\r\n<VW>` when holding
                # waiting VMails for the caller — as the complete initial incoming greeting on CF
                # so the caller can immediately propose QSY without CF airtime bloat.
                # Defer responder handshake, welcome, and waiting parked VMails until off CF.
                waiting_for_caller = self.vmail.get_waiting_vmails_for_partner(clean_partner)
                awq_greeting = "<AWQ>\r\n<VW>" if waiting_for_caller else "<AWQ>"
                await self.enqueue_wire_payload(awq_greeting)
                self.outgoing_handshake_sent = True
                self._deferred_incoming_awq_partner = clean_partner
                return

            hs = build_handshake_frame(
                self.config,
                initial_snr_db=self.modem.state.his_snr_last,
                qsy_capable=False,
            )
            await self.enqueue_wire_payload(hs)
            if self.rig.state.on_calling_freq:
                await self.enqueue_wire_payload("<Q>")
            self.outgoing_handshake_sent = True

            if (
                self.config.send_welcome_on_connect
                and not (self.config.delay_welcome_until_qsy and self.rig.state.on_calling_freq)
            ):
                if not self.config.away_enabled or self.config.send_welcome_when_away:
                    welcome_expanded, _, _ = expand_canned_macros(
                        self.config.welcome_message,
                        self.config,
                        partner=self.partner_profile,
                        schedule_summary=self.scheduler.format_schedule_summary(),
                        snr_report=f"{self.modem.state.his_snr_last:+03d}",
                    )
                    self._last_welcome_wire = welcome_expanded
                    await self.send_chat_message(welcome_expanded, operator_initiated=False)

            await self._queue_waiting_vmails_for_partner(clean_partner, partner_allows_parking=False)

    async def _should_auto_log_qso(self, qso: dict[str, Any]) -> bool:
        """Permits automatic Wavelog logging on disconnect only when explicitly enabled and two-way chat occurred."""
        if (
            not self.modem.state.control_connected
            or not self.config.grid_buster_log_enabled
            or not self.config.grid_buster_auto_log_on_disconnect
        ):
            return False
        if int(qso.get("is_ping") or 0) == 1:
            return False
        if self.vmail_auto.active_mode:
            return False
        if int(qso.get("me_away") or 0) == 1 or bool(self.partner_profile.get("away")):
            return False
        qso_guid = str(qso.get("guid") or self.current_qso_guid or "")
        if not qso_guid:
            return False
        row = await asyncio.to_thread(
            self.db.query_one,
            """
            SELECT
              SUM(CASE WHEN direction = 'tx' THEN 1 ELSE 0 END) AS tx_chats,
              SUM(CASE WHEN direction = 'rx' THEN 1 ELSE 0 END) AS rx_chats
            FROM station_stream
            WHERE qso_guid = ? AND category = 'chat'
            """,
            (qso_guid,),
        )
        return bool(row and int(row.get("tx_chats") or 0) > 0 and int(row.get("rx_chats") or 0) > 0)

    async def _on_disconnected(self) -> None:
        failed_call = ""
        failed_bw = self._connecting_bw
        ended_call = ""
        ended_qso_guid = self.current_qso_guid
        was_ping = self.incoming_ping or self.outgoing_ping
        if self.current_qso_guid:
            his_snr = f"{self.modem.state.his_snr_last:+03d}"
            ended_call = str(self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "").upper()
            qso = self.db.finalize_qso(
                self.current_qso_guid,
                snr_sent=his_snr,
                snr_received=self.my_snr_report,
                name=self.partner_profile.get("name", ""),
                qth=self.partner_profile.get("qth", ""),
                locator=self.partner_profile.get("locator", ""),
            )
            self._last_qso_or_manual_tune_ts = time.time()
            if await self._should_auto_log_qso(qso):
                await self.integrations.push_qso_to_grid_buster(qso)
            self.db.add_datastream_entry(
                3,
                ended_call or "SYSTEM",
                "DISCONNECTED",
                qso_guid=self.current_qso_guid,
            )
            if not was_ping and ended_call:
                st_row = self.db.add_station_entry(
                    partner_callsign=ended_call,
                    sender_callsign=ended_call,
                    direction="sys",
                    category="session",
                    subject="QSO Disconnected",
                    body=f"Disconnected ({self.rig.state.band}, SNR sent {his_snr} / rcvd {self.my_snr_report} dB)",
                    qso_guid=self.current_qso_guid,
                    read_status=1,
                    frequency_hz=self.rig.state.frequency_hz,
                    band=self.rig.state.band,
                    snr=his_snr,
                )
                await self.emit_event("station_event", {"entry": st_row, "chat_counts": self.db.get_unread_chat_summary()})
        elif self._connecting_callsign:
            failed_call = self._connecting_callsign
            logger.warning("[SESSION] Connect to %s timed out / no response (DISCONNECTED)", failed_call)
            self.db.add_datastream_entry(
                3,
                failed_call,
                f"[CONNECT FAILED] No response from {failed_call} (DISCONNECTED)",
            )
        self._cancel_ping_timeout()
        self._cancel_outgoing_handshake_timeout()
        self._cancel_qsy_tasks()
        self._cancel_disconnect_fallback()
        self._connecting_callsign = ""
        self._pre_qsy_freq_hz = None
        self._qsy_activity_seen = False
        self._qsy_retune_mono = 0.0
        self._last_peer_rx_mono = 0.0
        self._deferred_qsy_welcome = ""
        self._last_welcome_wire = ""
        self._operator_took_over_qso = False
        self._vmail_cf_qsy_suppressed = False
        self._last_rx_activity_ts = 0.0
        self._rx_activity_event.clear()
        self._buffer_empty_event.set()
        self._buffer_progress_event.set()
        self.db.execute("DELETE FROM cluster_connected_stations WHERE instance_id = 1")
        self.current_qso_guid = ""
        self.incoming_ping = False
        self.outgoing_ping = False
        self.outgoing_connection = False
        self.outgoing_handshake_sent = False
        self._deferred_awq_handshake = False
        self._deferred_incoming_awq_partner = ""
        self._away_reply_sent_in_qso = False
        self._away_reply_sent_qso_guid = ""
        self._last_typing_tx_ts = 0.0
        self.disconnect_after_tx_empty = False
        self.ping_reply_sent = False
        self.partner_is_typing = False
        self.partner_selecting_file = False
        self.currently_sending = ""
        self.in_queue.clear()
        self.pending_vmail_rx = None
        self.pending_sm_vmail_rx = None
        self.pending_vmail_tx_queue.clear()
        self.active_vmail_tx = None
        self.verbose_snr_active = False
        self.pending_qsy_offer_hz = None
        self.pending_qsy_offer_direction = ""
        self._reset_qsy_state()
        self.cf_qso_warn_until = 0.0
        self.modem.state.link_state = "DISCONNECTED"
        self.modem.state.connected_callsign = ""
        await self.release_tx_interlock_lease(reason="disconnected")
        if self.config.auto_return_cf_on_disconnect and not self.rig.state.on_calling_freq:
            target_cf = int(self.freq_upon_connection or self.rig.state.calling_freq_hz or 0)
            if target_cf > 0:
                if self.rig.state.connected:
                    if self._disconnect_cf_return_settle_sec > 0 and self._interlock_last_ptt_off_ts > 0.0:
                        elapsed_ptt_off = time.time() - self._interlock_last_ptt_off_ts
                        remaining_settle = self._disconnect_cf_return_settle_sec - elapsed_ptt_off
                        if remaining_settle > 0.0:
                            await asyncio.sleep(min(remaining_settle, self._disconnect_cf_return_settle_sec))
                    if self.modem.state.link_state == "DISCONNECTED" and not self.rig.state.on_calling_freq:
                        await self.rig.set_frequency(target_cf)
                        if self.rig.state.connected and abs(self.rig.state.frequency_hz - target_cf) < 50:
                            self._pending_cf_return_freq_hz = None
                            logger.info("[SESSION] Returned VFO to %d Hz on disconnect", target_cf)
                        else:
                            self._pending_cf_return_freq_hz = target_cf
                            logger.warning(
                                "[SESSION] Return to %d Hz on disconnect did not stick (actual=%d Hz, connected=%s) — will retry when idle",
                                target_cf,
                                self.rig.state.frequency_hz,
                                self.rig.state.connected,
                            )
                elif self.rig.state.initialized:
                    # Live rig whose rigctld TCP link dropped mid-QSO: defer CF return until reconnect.
                    self._pending_cf_return_freq_hz = target_cf
                    logger.warning(
                        "[SESSION] rigctld disconnected during session close — deferring return to %d Hz until reconnect",
                        target_cf,
                    )
                else:
                    await self.rig.set_frequency(target_cf)
                    self._pending_cf_return_freq_hz = None
            await self.modem.set_bandwidth(500)
        if failed_call:
            if (
                self.scheduler.ale_active
                and base_callsign(failed_call) == base_callsign(self.scheduler.ale_target_callsign)
            ):
                self._ale_connect_outcome = "failed"
                self._ale_connect_outcome_event.set()
            self.vmail_auto.on_session_disconnected(failed_call=failed_call)
            await self.emit_event("session_connect_failed", {"callsign": failed_call, "bandwidth": failed_bw})
        elif ended_qso_guid:
            self.vmail_auto.on_session_disconnected()
            await self.emit_event(
                "session_disconnected",
                {
                    "callsign": ended_call,
                    "qso_guid": ended_qso_guid,
                    "is_ping": was_ping,
                    "chat_counts": self.db.get_unread_chat_summary(),
                },
            )
        else:
            self.vmail_auto.on_session_disconnected()

    # --- Two-Stage Outgoing Queue (`Currently sending` vs. `In queue`) ---
    async def send_wire_text(self, payload: str) -> int:
        """Frames a VarAC v16.1.0 text payload with `<utf16_len> ` and sends it on `:8301`."""
        framed = frame_wire_payload(payload)
        if not framed:
            return 0
        if self.modem.state.data_connected and self.modem.state.link_state != "CONNECTED":
            logger.warning("Skipping live DATA TX %r while disconnected from peer", framed)
            return 0
        logger.info("DATA TX: %r", framed)
        return await self.modem.send_data(framed)

    async def enqueue_wire_payload(self, payload: str, *, priority: bool = False) -> None:
        if not payload:
            return
        if self.modem.state.data_connected and self.modem.state.link_state != "CONNECTED":
            logger.warning("Ignoring outbound payload %r while disconnected from peer", payload)
            return
        self._buffer_empty_event.clear()
        if not self.currently_sending:
            self.currently_sending = payload
            await self.send_wire_text(payload)
            if not self.modem.state.data_connected:
                # In offline/unit mode without active socket drain events, keep buffer visible until cleared or flushed
                pass
        elif priority:
            self.in_queue.insert(0, payload)
        else:
            self.in_queue.append(payload)

    async def _flush_next_in_queue(self) -> None:
        if self.in_queue and not self.currently_sending:
            nxt = self.in_queue.pop(0)
            self.currently_sending = nxt
            await self.send_wire_text(nxt)

    async def clear_currently_sending(self) -> dict[str, Any]:
        """Flushes VARA TX buffer (`CLEAN`) and sends `<MAB>` (*Message Aborted*)."""
        await self.modem.clear_tx_buffer()
        self.currently_sending = ""
        await self.send_wire_text("<MAB>")
        if self.current_qso_guid:
            self.db.add_datastream_entry(
                3,
                self.config.callsign,
                "<< MESSAGE TRANSFER ABORTED BY SENDER >>",
                qso_guid=self.current_qso_guid,
            )
        return self.get_queue_status()

    def clear_in_queue(self) -> dict[str, Any]:
        self.in_queue.clear()
        return self.get_queue_status()

    def pop_in_queue_for_edit(self) -> dict[str, Any]:
        """Pulls the queued message back out of `In queue` so the operator can edit it in the composer."""
        if not self.in_queue:
            return {"edited_text": "", **self.get_queue_status()}
        raw = self.in_queue.pop(0)
        clean = raw
        if clean.startswith("<C:") and clean.endswith(">"):
            inner = clean[3:-1]
            if "|" in inner and inner.startswith("id="):
                _, _, clean = inner.partition("|")
            else:
                clean = inner
        return {"edited_text": clean, **self.get_queue_status()}

    def get_queue_status(self) -> dict[str, Any]:
        return {
            "currently_sending": self.currently_sending,
            "in_queue": list(self.in_queue),
            "tx_buffer_bytes": self.modem.state.tx_buffer_bytes,
        }

    def _require_live_connected(self, action: str) -> None:
        if self.modem.state.data_connected and self.modem.state.link_state != "CONNECTED":
            raise ValueError(f"Not connected to a station — connect first before {action}.")

    # --- Chat, Replies & Reactions ---
    async def send_chat_message(
        self,
        text: str,
        reply_on_chat_id: str | None = None,
        *,
        operator_initiated: bool = True,
    ) -> dict[str, Any]:
        if self.modem.state.data_connected and self.modem.state.link_state != "CONNECTED":
            raise ValueError(
                "Not connected to a station — connect first, or use Broadcast (:8100) for unconnected messages."
            )
        if operator_initiated:
            self._note_operator_takeover("chat send")
        expanded, _, auto_disc = expand_canned_macros(
            text,
            self.config,
            partner=self.partner_profile,
            schedule_summary=self.scheduler.format_schedule_summary(),
            snr_report=f"{self.modem.state.his_snr_last:+03d}",
        )
        chat_id = str(uuid.uuid4())[:8]
        # Empirically verified on 20m against Windows VarAC v16.1.0 (`KD6HWZ`, `CO2DC`):
        # Regular P2P chat frames are plain length-prefixed UTF-8 text (`<len> <text>`),
        # while `<C:...>` (`tag_reply_chat`) is reserved strictly for explicit threaded replies.
        if reply_on_chat_id:
            wire = f"<C:id={chat_id},re={reply_on_chat_id}|{expanded}>"
        else:
            wire = expanded
        partner_call = (
            str(self.partner_profile.get("callsign") or "").strip().upper()
            or str(self.modem.state.connected_callsign or "").strip().upper()
            or self.config.callsign.upper()
        )
        row = self.db.add_station_entry(
            partner_callsign=partner_call,
            sender_callsign=self.config.callsign,
            direction="tx",
            category="chat",
            body=expanded,
            qso_guid=self.current_qso_guid,
            chat_id=chat_id,
            reply_on_chat_id=reply_on_chat_id or "",
            read_status=1,
            frequency_hz=self.rig.state.frequency_hz,
            band=self.rig.state.band,
            snr=f"{self.modem.state.his_snr_last:+03d}",
        )
        self._last_typing_tx_ts = 0.0
        await self._flush_deferred_awq_handshake()
        await self.enqueue_wire_payload(wire)
        if auto_disc:
            await self.disconnect_session()
        await self.emit_event("chat_tx", row)
        await self.emit_event("station_event", {"entry": row, "chat_counts": self.db.get_unread_chat_summary()})
        return row

    async def _record_incoming_chat(
        self,
        partner_call: str,
        text: str,
        *,
        chat_id: str = "",
        reply_on_chat_id: str = "",
        suppress_away_reply: bool = False,
    ) -> dict[str, Any]:
        self.partner_is_typing = False
        row = self.db.add_station_entry(
            partner_callsign=partner_call,
            sender_callsign=partner_call,
            direction="rx",
            category="chat",
            body=text,
            qso_guid=self.current_qso_guid,
            chat_id=chat_id,
            reply_on_chat_id=reply_on_chat_id,
            read_status=0,
            frequency_hz=self.rig.state.frequency_hz,
            band=self.rig.state.band,
            snr=f"{self.modem.state.his_snr_last:+03d}",
        )
        self._check_alert_tags(4, partner_call, self.config.callsign, text)
        chat_counts = self.db.get_unread_chat_summary()
        await self.emit_event("chat_rx", {**row, "chat_counts": chat_counts})
        await self.emit_event("station_event", {"entry": row, "chat_counts": chat_counts})
        if text.upper().startswith("AI:"):
            await self._handle_inbound_ai_query(text, partner_call)
        elif (
            self.config.away_enabled
            and not self._away_reply_sent_in_qso
            and self.current_qso_guid
            and self._away_reply_sent_qso_guid != self.current_qso_guid
            and self.modem.state.link_state == "CONNECTED"
            and self.config.away_message.strip()
            and not self.incoming_ping
            and not self.outgoing_ping
            and not self.vmail_auto.active_mode
            and not partner_call.upper().endswith("-T")
            and not (self.config.away_auto_qsy and self.rig.state.on_calling_freq)
            and not (self.rig.state.on_calling_freq and (suppress_away_reply or self.partner_profile.get("away_auto_qsy")))
        ):
            self._away_reply_sent_in_qso = True
            self._away_reply_sent_qso_guid = self.current_qso_guid
            try:
                await self.send_chat_message(self.config.away_message, operator_initiated=False)
            except Exception as exc:
                logger.warning("[AWAY] Failed sending one-shot Away auto-reply to %s: %s", partner_call, exc)
        return row

    async def send_reaction(self, chat_id: str, reaction_id: str) -> dict[str, Any]:
        self._require_live_connected("sending a chat reaction")
        self._note_operator_takeover("chat reaction")
        self.db.apply_reaction(chat_id, reaction_id)
        wire = f"&L{chat_id}:{reaction_id}"
        await self.enqueue_wire_payload(wire)
        return {"chat_id": chat_id, "reaction_id": reaction_id}

    async def send_typing_indicator(self) -> bool:
        """Sends `&IT&` at most once per cooldown window and only while TX buffer/queue is idle."""
        if self.modem.state.data_connected and self.modem.state.link_state != "CONNECTED":
            return False
        if self.modem.state.link_state == "CONNECTED":
            self._note_operator_takeover("typing")
        if self.modem.state.tx_buffer_bytes > 0 or self.currently_sending or self.in_queue:
            return False
        now = time.time()
        if self._last_typing_tx_ts > 0.0 and (now - self._last_typing_tx_ts) < self._typing_tx_cooldown_sec:
            return False
        self._last_typing_tx_ts = now
        await self.send_wire_text("&IT&")
        return True

    async def send_clear_watermark(self) -> None:
        self._require_live_connected("clearing the screen watermark")
        await self.enqueue_wire_payload("<CWM>")
        self.db.add_datastream_entry(3, self.config.callsign, "Cleared screen watermark (<CWM>)", qso_guid=self.current_qso_guid)

    def _drop_corrupt_binary_rx_if_detected(self, text: str, raw_byte_len: int) -> bool:
        """Drops leaked non-UTF8/binary frames (e.g. CF KISS beacons) before they pollute chat."""
        is_corrupt, repl_cnt, ctrl_cnt = _is_corrupt_binary_rx_text(text)
        if not is_corrupt:
            return False
        parsed_probe = parse_wire_stream(text)
        if any(ev.kind not in ("chat", "plain_text", "frame_length") for ev in parsed_probe):
            return False
        self.reassembler.last_utf8_arr = b""
        partner_call = (
            self.partner_profile.get("callsign")
            or self.modem.state.connected_callsign
            or "REMOTE"
        )
        logger.warning(
            "[SESSION] Dropped corrupt/leaked binary RX frame on :8301 from %s "
            "(%d B, %d invalid UTF-8, %d ctrl bytes): %r",
            partner_call,
            raw_byte_len,
            repl_cnt,
            ctrl_cnt,
            text,
        )
        self.db.add_datastream_entry(
            3,
            partner_call,
            f"[MODEM RX DROPPED] Ignored non-UTF8/binary frame ({raw_byte_len} B — likely leaked CF KISS beacon)",
            qso_guid=self.current_qso_guid,
        )
        return True

    # --- Incoming Data Stream (:8301) Handler ---
    async def handle_modem_data_bytes(self, raw_bytes: bytes) -> None:
        self._last_rx_activity_ts = time.time()
        self._rx_activity_event.set()
        raw_byte_len = len(raw_bytes)
        pkt = self.reassembler.feed(raw_bytes)
        for chunk in pkt.binary_chunks:
            done, reply_tag, rec = self.files.append_incoming_chunk(chunk)
            if done and reply_tag:
                await self.send_wire_text(reply_tag)
                if rec:
                    partner_call = self.partner_profile.get("callsign", "REMOTE")
                    cat = "image" if rec.get("is_inline_image") else "file"
                    st_row = self.db.add_station_entry(
                        partner_callsign=partner_call,
                        sender_callsign=partner_call,
                        direction="rx",
                        category=cat,
                        subject=str(rec.get("filename", "file")),
                        body=f"RECEIVED FILE: {rec['filename']} ({rec['size']} B)",
                        qso_guid=self.current_qso_guid,
                        file_path=rec.get("saved_path", ""),
                        read_status=0,
                        frequency_hz=self.rig.state.frequency_hz,
                        band=self.rig.state.band,
                        snr=f"{self.modem.state.his_snr_last:+03d}",
                    )
                    await self.emit_event("file_rx_complete", rec)
                    await self.emit_event("station_event", {"entry": st_row, "chat_counts": self.db.get_unread_chat_summary()})
        if pkt.text:
            if not pkt.binary_chunks and not self.reassembler.file_incoming:
                if self._drop_corrupt_binary_rx_if_detected(pkt.text, raw_byte_len):
                    return
            await self._process_decoded_wire_text(pkt.text)

    async def _process_decoded_wire_text(self, text: str) -> None:
        self._last_peer_rx_mono = asyncio.get_running_loop().time()
        await self._mark_qsy_activity()
        events = parse_wire_stream(text)
        partner_call = self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "REMOTE"
        logger.info("DATA RX (%s): %r", partner_call, text)
        saw_profile_field = False
        saw_services_v = False
        saw_services_e = False
        has_awq_in_chunk = any(e.kind == "away_qsy" for e in events)
        saw_vmail_waiting = any(e.kind == "vmail_waiting" for e in events)
        has_sm_email_body = any(
            e.kind in ("vmail_to", "vmail_subject", "vmail_msg", "vmail_recipient", "vmail_raw_email")
            for e in events
        ) and not any(e.kind == "vmail_header" for e in events)
        for ev in events:
            if ev.kind == "typing":
                self.partner_is_typing = True
            elif ev.kind == "frame_length":
                self.partner_profile["last_frame_length"] = ev.value
            elif ev.kind == "selecting_file":
                self.partner_selecting_file = True
            elif ev.kind == "full_callsign":
                self.partner_profile["full_callsign"] = ev.value
            elif ev.kind == "snr_report":
                self.my_snr_report = ev.value
                if self.current_qso_guid:
                    try:
                        self.db.record_snr_sample(self.current_qso_guid, "SENT", int(ev.value))
                    except ValueError:
                        pass
                his_snr = f"{self.modem.state.his_snr_last:+03d}"
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[SNR REPORT] {partner_call} reports My SNR: {ev.value} dB (His SNR: {his_snr} dB)",
                    qso_guid=self.current_qso_guid,
                )
                if self.outgoing_ping:
                    async with self._ping_reply_lock:
                        if self.outgoing_ping and not self.ping_reply_sent:
                            hs = build_handshake_frame(
                                self.config,
                                initial_snr_db=self.modem.state.his_snr_last,
                                qsy_capable=False,
                                is_outgoing=True,
                            )
                            await self.enqueue_wire_payload(hs)
                            self.disconnect_after_tx_empty = True
                            self.ping_reply_sent = True
                            self._cancel_ping_timeout()
                            self.db.add_datastream_entry(
                                3,
                                partner_call,
                                f"[PING RESULT] {partner_call} -> My SNR: {ev.value} dB | His SNR: {his_snr} dB",
                                qso_guid=self.current_qso_guid,
                            )
                            await self.emit_event(
                                "ping_result",
                                {"callsign": partner_call, "my_snr": ev.value, "his_snr": his_snr},
                            )
            elif ev.kind == "services":
                self.partner_profile["services"] = ev.value
                svc_upper = ev.value.upper()
                if "V" in svc_upper:
                    saw_services_v = True
                if "E" in svc_upper:
                    saw_services_e = True
            elif ev.kind == "version_report" and ev.meta:
                self.partner_profile["varac_version"] = ev.meta.get("varac", "")
                self.partner_profile["vara_version"] = ev.meta.get("vara", "")
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[VERSION] {partner_call}: {ev.value}",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "version_req":
                await self.enqueue_wire_payload("<VER:V16.1.0;VARA HF v4.8.9>")
            elif ev.kind == "profile_field" and ev.meta:
                saw_profile_field = True
                fld = ev.meta["field"]
                self.partner_profile[fld] = ev.value
                self.db.upsert_contact(partner_call, **{fld: ev.value})
                if fld == "locator" and ev.value:
                    self.partner_profile.update(compute_distance_and_bearing(self.config.locator, ev.value))
            elif ev.kind == "chat":
                meta = ev.meta or {}
                await self._record_incoming_chat(
                    partner_call,
                    ev.value,
                    chat_id=meta.get("chat_id", ""),
                    reply_on_chat_id=meta.get("reply_on_chat_id", ""),
                    suppress_away_reply=has_awq_in_chunk,
                )
            elif ev.kind == "reaction" and ev.meta:
                self.db.apply_reaction(ev.meta["chat_id"], ev.meta["reaction_id"])
            elif ev.kind == "message_abort":
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    "<< MESSAGE TRANSFER ABORTED BY SENDER >>",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "clear_watermark":
                self.db.add_datastream_entry(3, partner_call, "Remote station cleared screen", qso_guid=self.current_qso_guid)
            elif ev.kind == "away":
                self.partner_profile["away"] = True
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[AWAY] {partner_call} is in Away / Unattended mode",
                    qso_guid=self.current_qso_guid,
                )
                await self.emit_event("partner_away", {"callsign": partner_call})
            elif ev.kind == "away_qsy":
                self.partner_profile["away"] = True
                self.partner_profile["away_auto_qsy"] = True
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[AWAY + AUTO-QSY] {partner_call} is Away with Auto-QSY enabled",
                    qso_guid=self.current_qso_guid,
                )
                await self.emit_event(
                    "partner_away_qsy",
                    {"callsign": partner_call, "on_calling_freq": self.rig.state.on_calling_freq},
                )
                if (
                    self.pending_qsy_offer_direction == "outgoing"
                    and self.pending_qsy_offer_hz is not None
                    and self.pending_qsy_offer_hz != self.rig.state.frequency_hz
                    and (self._qsy_retune_task is None or self._qsy_retune_task.done())
                    and self._should_defer_qsy_retune(wait_for_buffer=True)
                ):
                    await self._schedule_or_apply_qsy_retune(
                        target_hz=self.pending_qsy_offer_hz,
                        partner_call=partner_call,
                        wait_for_buffer=True,
                        post_qsy_wire="<TL>",
                    )
            elif ev.kind == "end":
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[END] {partner_call} signaled end of session",
                    qso_guid=self.current_qso_guid,
                )
                if self.outgoing_ping and not self.disconnect_after_tx_empty and self.modem.state.link_state == "CONNECTED":
                    self._cancel_ping_timeout()
                    await self.modem.disconnect_station()
            elif ev.kind == "idle_timeout":
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[IDLE TIMEOUT] {partner_call} closed link due to idle time exceeded (<IE>)",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "plain_text":
                plain = ev.value.strip()
                norm_plain = plain.lower()
                if saw_profile_field and plain:
                    parsed_info: dict[str, str] = {}
                    leftover_lines: list[str] = []
                    for line in plain.splitlines():
                        clean_line = line.strip()
                        if not clean_line:
                            continue
                        m_info = _STATION_INFO_LINE_RE.match(clean_line)
                        if m_info:
                            fld_key = _STATION_INFO_FIELD_MAP[m_info.group(1).upper()]
                            parsed_info[fld_key] = m_info.group(2).strip()
                        else:
                            leftover_lines.append(clean_line)
                    if parsed_info:
                        self.partner_profile.update(parsed_info)
                        self.db.upsert_contact(partner_call, **parsed_info)
                        summary = ", ".join(f"{k.upper()}: {v}" for k, v in parsed_info.items())
                        self.db.add_datastream_entry(
                            3,
                            partner_call,
                            f"[STATION INFO] {partner_call}: {summary}",
                            qso_guid=self.current_qso_guid,
                        )
                        plain = "\n".join(leftover_lines).strip()
                        norm_plain = plain.lower()
                if plain and norm_plain not in ("de", f"de{partner_call.lower()}", f"de {partner_call.lower()}"):
                    await self._record_incoming_chat(partner_call, plain, suppress_away_reply=has_awq_in_chunk)
            elif ev.kind == "file_header" and ev.meta:
                fname = str(ev.meta["filename"])
                fsize = int(ev.meta["size"])
                foffset = int(ev.meta["offset"])
                fmd5 = str(ev.meta.get("md5", ""))
                is_b64 = ev.meta.get("wire_format") == "varac_v16"
                reply_tag, item = self.files.handle_incoming_offer(
                    fname,
                    fsize,
                    foffset,
                    expected_md5=fmd5,
                    base64_framed=is_b64,
                )
                if reply_tag == "<SFRD>":
                    self.reassembler.start_incoming_file(fsize, foffset, base64_framed=is_b64)
                    await self.send_wire_text("<SFRD>")
                else:
                    await self.emit_event("file_size_gate", {"filename": item.filename, "size": item.size})
            elif ev.kind == "file_ready":
                tx_item = self.files.active_tx
                chunks = self.files.build_sfb_chunks()
                if tx_item is not None:
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[FILE TX] {partner_call} ready (<SFRD>) — streaming {tx_item.filename} ({tx_item.size} B, {len(chunks)} packets)",
                        qso_guid=self.current_qso_guid,
                    )
                    await self.emit_event(
                        "file_tx_streaming",
                        {
                            "filename": tx_item.filename,
                            "size": tx_item.size,
                            "chunks": len(chunks),
                            "partner": partner_call,
                            "is_inline_image": tx_item.is_inline_image,
                        },
                    )
                for pkt_bytes in chunks:
                    await self.modem.send_data(pkt_bytes)
            elif ev.kind == "file_ok":
                rec = self.files.complete_outbound(ok=True)
                if rec:
                    cat = "image" if rec.get("is_inline_image") else "file"
                    st_row = self.db.add_station_entry(
                        partner_callsign=partner_call,
                        sender_callsign=self.config.callsign,
                        direction="tx",
                        category=cat,
                        subject=str(rec.get("filename", "file")),
                        body=f"SENT FILE: {rec['filename']} ({rec['size']} B) [SFOK]",
                        file_path=str(rec.get("saved_path", "")),
                        qso_guid=self.current_qso_guid,
                        read_status=1,
                        frequency_hz=self.rig.state.frequency_hz,
                        band=self.rig.state.band,
                        snr=f"{self.modem.state.his_snr_last:+03d}",
                    )
                    await self.emit_event("file_tx_complete", rec)
                    await self.emit_event("station_event", {"entry": st_row, "chat_counts": self.db.get_unread_chat_summary()})
            elif ev.kind in ("file_error", "file_abort"):
                aborted_name = (
                    self.files.active_tx.filename
                    if self.files.active_tx is not None
                    else (self.files.active_rx.filename if self.files.active_rx is not None else "")
                )
                self.reassembler.stop_incoming_file()
                self.files.abort_all()
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[FILE TRANSFER {'ABORTED' if ev.kind == 'file_abort' else 'FAILED'}] {aborted_name or 'transfer'} ({ev.value or ev.kind})",
                    qso_guid=self.current_qso_guid,
                )
                await self.emit_event(
                    "file_tx_failed",
                    {"filename": aborted_name, "reason": ev.value or ev.kind, "partner": partner_call},
                )
            elif ev.kind == "bbs_list_req":
                await self.enqueue_wire_payload(self.files.build_bbs_list_wire_response())
            elif ev.kind == "bbs_list_resp":
                self.files.parse_remote_bbs_list(ev.value)
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[BBS LIST] {partner_call} returned {len(self.files.remote_bbs_catalog)} file(s)",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "bbs_get_req":
                ok, safe_or_tag, raw = self.files.handle_bbs_get_request(ev.value)
                if not ok:
                    await self.enqueue_wire_payload(safe_or_tag)
                else:
                    hdr, _ = self.files.prepare_outbound_file(safe_or_tag, raw, on_calling_freq=False)
                    await self.enqueue_wire_payload(hdr)
            elif ev.kind == "inquire_snr":
                snr = f"{self.modem.state.his_snr_last:+03d}"
                await self.enqueue_wire_payload(f"<R{snr}>")
            elif ev.kind == "service_inquiry":
                await self.enqueue_wire_payload(build_services_flag(self.config) or "<S:>")
            elif ev.kind == "verbose_snr_invite":
                self.verbose_snr_pending_invite = True
            elif ev.kind == "verbose_snr_accept":
                self.verbose_snr_active = True
            elif ev.kind in ("verbose_snr_reject", "verbose_snr_stop"):
                self.verbose_snr_active = False
                self.verbose_snr_pending_invite = False
            elif ev.kind == "inquire_info":
                if self.config.allow_info_inquire:
                    await self.enqueue_wire_payload(build_station_profile_tags(self.config))
                else:
                    await self.enqueue_wire_payload("<INFOJ>")
            elif ev.kind == "inquire_locator":
                await self.enqueue_wire_payload(f"<LOC:{self.config.locator}>")
            elif ev.kind == "inquire_gps":
                await self.enqueue_wire_payload(f"<GPS:{self.config.gps_locator or self.config.locator}>")
            elif ev.kind == "gps_report":
                self.partner_profile["gps"] = ev.value
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[GPS] {partner_call}: {ev.value}",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "peek_lh_all_req":
                await self.enqueue_wire_payload(self._build_lh_all_response())
            elif ev.kind == "peek_lh_call_req":
                await self.enqueue_wire_payload(self._build_lh_call_response(ev.value))
            elif ev.kind == "peek_schedule_req":
                await self.enqueue_wire_payload(self.scheduler.build_schedule_peek_response())
            elif ev.kind == "peek_vmail_req":
                await self.enqueue_wire_payload(self.vmail.build_vmail_peek_response(partner_call))
            elif ev.kind == "peek_emcomm_req":
                await self.enqueue_wire_payload(self._build_emcomm_conns_response())
            elif ev.kind == "email_gw_addr_req":
                # Verified live from VO1CBL: `<EGA>` replies with the plain gateway email address (no `<EG:>` wrapper)
                if self.config.email_gateway_enabled and self.config.email:
                    await self.enqueue_wire_payload(self.config.email.strip())
                else:
                    await self.enqueue_wire_payload("<EJ>")
            elif ev.kind == "email_gw_req":
                if self.pending_sm_vmail_rx is not None:
                    self.pending_sm_vmail_rx["is_email_gw"] = True
                elif has_sm_email_body:
                    self.pending_sm_vmail_rx = self._new_pending_sm_vmail(partner_call, is_email_gw=True)
                else:
                    await self.enqueue_wire_payload("<ER>" if self.config.email_gateway_enabled else "<EJ>")
            elif ev.kind == "email_gw_ready":
                # VarAC `tag_email_delivery_succeeded` (`<ER>`): confirms Email Gateway SMTP delivery
                if self.active_vmail_tx is not None:
                    await self._handle_vmail_tx_completed()
                else:
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[EMAIL GW] {partner_call} confirmed email delivery (<ER>)",
                        qso_guid=self.current_qso_guid,
                    )
            elif ev.kind == "email_gw_finish":
                # VarAC `tag_email_delivery_failed` (`<EF>`): signals gateway SMTP delivery failure
                if self.active_vmail_tx is not None:
                    await self._handle_vmail_tx_rejected(partner_call, tag="<EF>")
                else:
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[EMAIL GW] Delivery failed / session closed by {partner_call} (<EF>)",
                        qso_guid=self.current_qso_guid,
                    )
            elif ev.kind == "cluster_req":
                await self.enqueue_wire_payload(self._build_cluster_response())
            elif ev.kind in (
                "peek_lh_all_resp",
                "peek_lh_call_resp",
                "peek_schedule_resp",
                "peek_vmail_resp",
                "peek_emcomm_resp",
                "cluster_resp",
            ):
                label = ev.kind.replace("_resp", "").upper().replace("_", " ")
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[{label}] {partner_call}: {ev.value}",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind in (
                "inquire_info_reject",
                "bbs_list_reject",
                "bbs_get_reject",
                "peek_lh_reject",
                "peek_vmail_reject",
                "peek_emcomm_reject",
            ):
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[REJECTED] {partner_call} replied {ev.kind}",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "qsy_capable":
                self.partner_profile["qsy_capable"] = True
            elif ev.kind == "qsy_request" and ev.meta:
                self._cancel_vmail_cf_qsy_task(suppress=True)
                await self._handle_incoming_qsy_request(int(ev.meta["frequency_hz"]), partner_call)
            elif ev.kind == "qsy_step":
                self._cancel_vmail_cf_qsy_task(suppress=True)
                step = max(1, self.config.hf_slot_step_hz)
                delta = step if ev.value == "<QSYU>" else -step
                await self._handle_incoming_qsy_request(self.rig.state.frequency_hz + delta, partner_call)
            elif ev.kind == "qsy_offset":
                self._cancel_vmail_cf_qsy_task(suppress=True)
                raw_off = ev.value.replace(" ", "").strip()
                try:
                    off_val = int(raw_off)
                except ValueError:
                    off_val = None
                if off_val is not None:
                    # Empirically verified via 6 live Windows-to-Windows VarAC v16.1.0 20m captures:
                    # `<Q:N>` encodes relative frequency offset in signed decahertz (10 Hz units):
                    #   `6 <Q:75>` = +750 Hz, `7 <Q:-75>` = -750 Hz, `7 <Q:225>` = +2250 Hz, `7 <Q:300>` = +3000 Hz.
                    target_hz = self.rig.state.frequency_hz + (off_val * 10)
                    await self._handle_incoming_qsy_request(target_hz, partner_call)
            elif ev.kind == "qsy_accept":
                self._cancel_vmail_cf_qsy_task(suppress=True)
                await self._mark_qsy_activity()
                if self.pending_qsy_offer_hz:
                    offered_hz = (
                        int(ev.meta["frequency_hz"])
                        if ev.meta and ev.meta.get("frequency_hz")
                        else self.pending_qsy_offer_hz
                    )
                    accepted_hz = (
                        offered_hz
                        if abs(offered_hz - self.rig.state.calling_freq_hz) <= self.config.allowed_qsy_range_hz
                        else self.pending_qsy_offer_hz
                    )
                    already_retuning_same = (
                        self._qsy_retune_task is not None
                        and not self._qsy_retune_task.done()
                        and accepted_hz == self.pending_qsy_offer_hz
                    )
                    self.pending_qsy_offer_hz = None
                    self.pending_qsy_offer_direction = ""
                    if already_retuning_same:
                        self.db.add_datastream_entry(
                            3,
                            partner_call,
                            f"[QSY CONFIRMED] {partner_call} accepted QSY to {accepted_hz} Hz (<QSYR>)",
                            qso_guid=self.current_qso_guid,
                        )
                    else:
                        await self._schedule_or_apply_qsy_retune(
                            target_hz=accepted_hz,
                            partner_call=partner_call,
                            wait_for_buffer=False,
                            post_qsy_wire="<TL>",
                        )
                else:
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[QSY CONFIRMED] {partner_call} confirmed QSY on {self.rig.state.frequency_hz} Hz (<QSYR>)",
                        qso_guid=self.current_qso_guid,
                    )
            elif ev.kind == "qsy_reject":
                self.pending_qsy_offer_hz = None
                self.pending_qsy_offer_direction = ""
                self._vmail_cf_qsy_suppressed = True
                self._cancel_qsy_tasks()
                await self._flush_deferred_qsy_welcome()
                await self._clear_qsy_state()
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[QSY REJECTED] {partner_call} declined QSY ({ev.value})",
                    qso_guid=self.current_qso_guid,
                )
                await self._record_qsy_station_notice(
                    partner_call,
                    "QSY Declined",
                    f"{partner_call} declined QSY ({ev.value}) — staying on {self._format_qsy_slot_label(self.rig.state.frequency_hz)}",
                )
                await self.emit_event("qsy_rejected", {"callsign": partner_call, "reason": ev.value})
            elif ev.kind == "test_link":
                await self._mark_qsy_activity()
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[TEST LINK] {partner_call} verified link continuity (<TL>)",
                    qso_guid=self.current_qso_guid,
                )
            elif ev.kind == "vmail_waiting":
                logger.info("[VMAIL] Partner %s signaled VMail waiting (<VW>)", partner_call)
                self.db.add_datastream_entry(
                    3,
                    partner_call,
                    f"[VMAIL WAITING] {partner_call} has VMail waiting to deliver (<VW>)",
                    qso_guid=self.current_qso_guid,
                )
                self.vmail_auto.on_peer_vmail_waiting(partner_call)
                await self.emit_event("vmail_waiting", {"callsign": partner_call})
            elif ev.kind == "vmail_ready":
                if not self._deferred_incoming_awq_partner:
                    _, allows_park, allows_email = self._partner_service_flags()
                    await self._queue_waiting_vmails_for_partner(
                        partner_call,
                        partner_allows_parking=allows_park,
                        partner_allows_email_gw=allows_email,
                    )
            elif ev.kind in ("vmail_send_req", "vmail_time", "vmail_from", "vmail_to", "vmail_via", "vmail_subject", "vmail_msg", "vmail_urgent"):
                if ev.kind == "vmail_send_req":
                    self._cancel_vmail_cf_qsy_task(suppress=True)
                    meta = ev.meta or {}
                    self.pending_sm_vmail_rx = self._new_pending_sm_vmail(
                        partner_call,
                        is_park=bool(meta.get("is_park")),
                        is_urgent=bool(meta.get("is_urgent")),
                    )
                else:
                    if self.pending_sm_vmail_rx is None:
                        self.pending_sm_vmail_rx = self._new_pending_sm_vmail(partner_call)
                    if ev.kind == "vmail_time" and ev.value:
                        self.pending_sm_vmail_rx["creation_time"] = ev.value
                    elif ev.kind == "vmail_from" and ev.value:
                        self.pending_sm_vmail_rx["from_callsign"] = ev.value.upper()
                    elif ev.kind == "vmail_to" and ev.value:
                        if self.pending_sm_vmail_rx.get("is_email_gw") or "@" in ev.value:
                            self.pending_sm_vmail_rx["recipient_email"] = ev.value.strip()
                            self.pending_sm_vmail_rx["is_email_gw"] = True
                        else:
                            self.pending_sm_vmail_rx["to_callsign"] = ev.value.upper()
                    elif ev.kind == "vmail_via" and ev.value:
                        self.pending_sm_vmail_rx["via_callsign"] = ev.value.upper()
                    elif ev.kind == "vmail_urgent":
                        self.pending_sm_vmail_rx["is_urgent"] = True
                    elif ev.kind == "vmail_subject":
                        self.pending_sm_vmail_rx["subject"] = ev.value
                    elif ev.kind == "vmail_msg":
                        self.pending_sm_vmail_rx["msg"] = ev.value
                        self.pending_sm_vmail_rx["has_msg"] = True
            elif ev.kind == "vmail_accept":
                await self._handle_vmail_tx_accepted()
            elif ev.kind == "vmail_send_ready":
                await self._handle_vmail_smr(partner_call)
            elif ev.kind in ("vmail_ok",):
                await self._handle_vmail_tx_completed()
            elif ev.kind == "vmail_send_reject":
                await self._handle_vmail_tx_rejected(partner_call, tag="<SMJ>")
            elif ev.kind in ("vmail_send_fail", "vmail_parking_not_allowed"):
                await self._handle_vmail_tx_rejected(partner_call, tag=ev.value or "<SMF>")
            elif ev.kind == "email_gw_reject":
                await self._handle_vmail_tx_rejected(partner_call, tag="<EJ>")
            elif ev.kind == "vmail_header" and ev.meta:
                self._cancel_vmail_cf_qsy_task(suppress=True)
                self.pending_vmail_rx = {
                    "header": ev.value,
                    "is_park": bool(ev.meta.get("is_park")),
                    "body": "",
                    "recipient_email": "",
                    "is_raw_email": False,
                }
                await self.enqueue_wire_payload("<VMA>")
            elif ev.kind == "vmail_recipient":
                if self.pending_vmail_rx is not None:
                    self.pending_vmail_rx["recipient_email"] = ev.value
                if self.pending_sm_vmail_rx is not None:
                    self.pending_sm_vmail_rx["reply_to_email"] = ev.value
                    if not self.pending_sm_vmail_rx.get("recipient_email") and not self.pending_sm_vmail_rx.get("is_email_gw"):
                        self.pending_sm_vmail_rx["recipient_email"] = ev.value
            elif ev.kind == "vmail_raw_email":
                if self.pending_vmail_rx is not None:
                    self.pending_vmail_rx["is_raw_email"] = True
                if self.pending_sm_vmail_rx is not None:
                    self.pending_sm_vmail_rx["is_raw_email"] = True
            elif ev.kind == "vmail_body":
                if self.pending_vmail_rx is not None:
                    self.pending_vmail_rx["body"] += ev.value
            elif ev.kind == "vmail_end":
                if self.pending_vmail_rx is not None:
                    pending = self.pending_vmail_rx
                    self.pending_vmail_rx = None
                    rx_row = self.vmail.receive_incoming_vmail(
                        pending["header"],
                        pending["body"],
                        is_park=pending["is_park"],
                        snr=f"{self.modem.state.his_snr_last:+03d}",
                        recipient_email=str(pending.get("recipient_email") or ""),
                        is_raw_email=bool(pending.get("is_raw_email")),
                    )
                    await self.enqueue_wire_payload("<VMOK>")
                    await self._record_received_vmail_and_relay(rx_row, partner_call)
            elif ev.kind == "game_invite":
                self.game_state = {"active": False, "game_type": ev.value or "TTT", "board": [""] * 9, "my_turn": False, "status": "INVITED"}
            elif ev.kind == "game_accept":
                self.game_state["active"] = True
                self.game_state["my_turn"] = True
                self.game_state["status"] = "PLAYING"
            elif ev.kind == "game_reject" or ev.kind == "game_abort":
                self.game_state["active"] = False
                self.game_state["status"] = "IDLE"
            elif ev.kind == "game_move":
                self._apply_game_move(ev.value, symbol="O")
                self.game_state["my_turn"] = True
            elif ev.kind == "game_rematch":
                size = 42 if self.game_state["game_type"] == "C4" else 9
                self.game_state["board"] = [""] * size
                self.game_state["status"] = "PLAYING"

        if self.pending_sm_vmail_rx is not None and self.pending_sm_vmail_rx.get("has_msg"):
            await self._finalize_incoming_sm_vmail(partner_call)

        awq_qsy_checked = False
        if (
            events
            and self.outgoing_connection
            and not self.outgoing_ping
            and not self.outgoing_handshake_sent
            and self.current_qso_guid
        ):
            if self._should_defer_awq_handshake(events, partner_call):
                awq_qsy_checked = True
                self._deferred_awq_handshake = True
                self._cancel_outgoing_handshake_timeout()
                logger.info(
                    "[SESSION] Peer %s greeted with <AWQ> on Calling Frequency — deferring handshake off CF for direct <Q:N> QSY",
                    partner_call,
                )
                await self._maybe_auto_propose_awq_qsy(partner_call, saw_vmail_waiting=saw_vmail_waiting)
            elif not self._deferred_awq_handshake:
                await self._send_outgoing_handshake_once(partner_call, self.current_qso_guid)

        # Direct event inspection for late `<AWQ>` / split `<VW>` packets on CF:
        # triggers on `<AWQ>` in the current chunk directly (without relying on stale profile state)
        # or on a follow-up `<VW>` chunk after an earlier `<AWQ>` greeting.
        if (
            not awq_qsy_checked
            and events
            and self.outgoing_connection
            and not self.outgoing_ping
            and self.current_qso_guid
            and self.rig.state.on_calling_freq
            and (has_awq_in_chunk or (saw_vmail_waiting and bool(self.partner_profile.get("away_auto_qsy"))))
            and self.pending_qsy_offer_hz is None
        ):
            await self._maybe_auto_propose_awq_qsy(partner_call, saw_vmail_waiting=saw_vmail_waiting)

        # Outgoing VMail pickup/delivery against non-<AWQ> peers that advertise `<Q>` on Calling Frequency:
        # if the partner does not propose QSY or transmit `<SM>` within `_vmail_cf_qsy_grace_sec`, propose a clear slot.
        if (
            events
            and self.outgoing_connection
            and not self.outgoing_ping
            and self.current_qso_guid
            and self.rig.state.on_calling_freq
            and not self.partner_profile.get("away_auto_qsy")
            and bool(self.partner_profile.get("qsy_capable"))
            and self.pending_qsy_offer_hz is None
            and (self._qsy_retune_task is None or self._qsy_retune_task.done())
            and self.pending_sm_vmail_rx is None
            and self.active_vmail_tx is None
            and not self._operator_took_over_qso
            and not self._vmail_cf_qsy_suppressed
            and (
                self.vmail_auto.active_mode in ("pickup", "deliver_direct", "deliver_park", "deliver_email_gw")
                or (saw_vmail_waiting and self.config.auto_accept_qsy)
            )
        ):
            self._schedule_vmail_cf_qsy_proposal(partner_call, self.current_qso_guid)

        if (saw_services_v or saw_services_e) and not self._deferred_awq_handshake and not self._deferred_incoming_awq_partner:
            _, allows_park, allows_email = self._partner_service_flags()
            await self._queue_waiting_vmails_for_partner(
                partner_call,
                partner_allows_parking=allows_park,
                partner_allows_email_gw=allows_email,
            )

        if self._deferred_incoming_awq_partner and (
            not self.rig.state.on_calling_freq
            or any(ev.kind in ("qsy_reject", "vmail_ready") for ev in events)
        ):
            flushed = await self._flush_deferred_incoming_awq_delivery(partner_call)
            if flushed:
                logger.info(
                    "[SESSION] Flushed deferred incoming <AWQ> responder handshake and waiting VMails for %s",
                    partner_call,
                )

    async def _handle_inbound_ai_query(self, raw_prompt: str, partner_call: str) -> None:
        """Handles remote RF `AI:` queries through the configured ai-gateway."""
        if not self.config.ai_gateway_enabled:
            await self.enqueue_wire_payload("<AIJ>")
            return
        await self.enqueue_wire_payload("<AIL>")
        res = await self.integrations.query_ai_gateway(raw_prompt, from_callsign=partner_call)
        if res.get("ok") and res.get("reply"):
            await self.send_chat_message(f"[ACie] {res['reply']}", operator_initiated=False)
        else:
            await self.enqueue_wire_payload(str(res.get("wire_error") or "<AIE>"))

    # --- Subsystem 7: Outbound VMail Transfer State Machine ---
    async def _queue_waiting_vmails_for_partner(
        self,
        partner_callsign: str,
        partner_allows_parking: bool = False,
        partner_allows_email_gw: bool = False,
    ) -> int:
        waiting = self.vmail.get_waiting_vmails_for_partner(
            partner_callsign,
            partner_allows_parking=partner_allows_parking,
            partner_allows_email_gw=partner_allows_email_gw,
        )
        if not waiting:
            return 0
        async with self._vmail_tx_lock:
            existing_guids = {row["guid"] for row, _ in self.pending_vmail_tx_queue}
            if self.active_vmail_tx is not None:
                existing_guids.add(self.active_vmail_tx[0]["guid"])
            partner_base = partner_callsign.split("/")[0].split("-")[0].upper()
            added = 0
            for row in waiting:
                if row["guid"] in existing_guids:
                    continue
                row_to = str(row.get("to_callsign") or "").strip().upper()
                is_park = bool(row_to and row_to != partner_base)
                self.pending_vmail_tx_queue.append((row, is_park))
                added += 1
            if self.active_vmail_tx is None and self.pending_vmail_tx_queue:
                await self._start_next_vmail_tx()
        return added

    async def _start_next_vmail_tx(self) -> None:
        if self.active_vmail_tx is not None or not self.pending_vmail_tx_queue:
            return
        row, is_park = self.pending_vmail_tx_queue.pop(0)
        self.active_vmail_tx = (row, is_park)
        frames = self.vmail.build_outbound_vmail_wire_frames(row, is_park=is_park)
        if frames:
            await self.enqueue_wire_payload(frames[0])

    def _new_pending_sm_vmail(
        self,
        partner_call: str,
        *,
        is_park: bool = False,
        is_urgent: bool = False,
        is_email_gw: bool = False,
    ) -> dict[str, Any]:
        return {
            "from_callsign": partner_call,
            "to_callsign": self.config.callsign,
            "via_callsign": "",
            "subject": "",
            "msg": "",
            "has_msg": False,
            "is_park": is_park,
            "is_urgent": is_urgent,
            "is_email_gw": is_email_gw,
            "recipient_email": "",
            "reply_to_email": "",
            "is_raw_email": False,
        }

    async def _record_received_vmail_and_relay(
        self,
        rx_row: dict[str, Any],
        partner_call: str,
        reply_to_email: str = "",
    ) -> dict[str, Any] | None:
        self.db.add_datastream_entry(
            3,
            rx_row.get("from_callsign", partner_call),
            f"[VMAIL RX] Received VMail '{rx_row.get('subject', '')}' -> {rx_row.get('to_callsign', '')}",
            qso_guid=self.current_qso_guid,
        )
        await self.emit_event("vmail_received", rx_row)
        await self.vmail_auto.on_vmail_rx_received(rx_row, partner_call)
        recip_email = str(rx_row.get("recipient_email") or "").strip()
        if recip_email and self.config.email_gateway_enabled:
            smtp_res = await self.integrations.send_vmail_email(
                from_callsign=str(rx_row.get("from_callsign") or partner_call),
                recipient_email=recip_email,
                subject=str(rx_row.get("subject") or "(No Subject)"),
                body=str(rx_row.get("msg") or ""),
                is_raw_email=bool(rx_row.get("is_raw_email")),
                reply_to_email=reply_to_email,
            )
            status_txt = (
                f"[EMAIL GW] Delivered VMail from {rx_row.get('from_callsign', partner_call)} -> {recip_email} via {smtp_res.get('host', '')}"
                if smtp_res.get("sent")
                else f"[EMAIL GW ERROR] Failed delivering to {recip_email}: {smtp_res.get('error', '')}"
            )
            self.db.add_datastream_entry(3, self.config.callsign, status_txt, qso_guid=self.current_qso_guid)
            await self.emit_event("email_gateway_sent" if smtp_res.get("sent") else "email_gateway_error", smtp_res)
            return smtp_res
        return None

    async def _finalize_incoming_sm_vmail(self, partner_call: str) -> None:
        pending = self.pending_sm_vmail_rx
        if pending is None:
            return
        self.pending_sm_vmail_rx = None
        from_call = str(pending.get("from_callsign") or partner_call).strip().upper()
        to_call = str(pending.get("to_callsign") or self.config.callsign).strip().upper()
        via_call = str(pending.get("via_callsign") or "").strip().upper()
        subj = str(pending.get("subject") or "").strip() or "(No Subject)"
        body = str(pending.get("msg") or "")
        recip_email = str(pending.get("recipient_email") or "").strip()
        reply_to_email = str(pending.get("reply_to_email") or "").strip()
        is_raw_email = bool(pending.get("is_raw_email"))
        is_email_gw = bool(pending.get("is_email_gw") or recip_email)
        is_park = (not is_email_gw) and (bool(pending.get("is_park")) or (to_call != self.config.callsign.upper()))

        if is_park and not self.config.vmail_parking_enabled:
            await self.enqueue_wire_payload("<SMJ>")
            self.db.add_datastream_entry(
                3,
                from_call,
                f"[VMAIL REJECTED] Rejected parked VMail for {to_call} (parking disabled)",
                qso_guid=self.current_qso_guid,
            )
            return
        if is_email_gw and not self.config.email_gateway_enabled:
            await self.enqueue_wire_payload("<EJ>")
            self.db.add_datastream_entry(
                3,
                from_call,
                f"[EMAIL GW REJECTED] Rejected email VMail for {recip_email or '(unknown)'} (gateway disabled)",
                qso_guid=self.current_qso_guid,
            )
            return

        rx_row = self.vmail.receive_incoming_vmail(
            f",{from_call},{to_call},{subj}",
            body,
            is_park=is_park,
            snr=f"{self.modem.state.his_snr_last:+03d}",
            recipient_email=recip_email,
            is_raw_email=is_raw_email,
            via_callsign=via_call,
            creation_time=str(pending.get("creation_time") or ""),
        )
        if is_email_gw:
            # Verified live from WX5OKE and VO1CBL: acknowledge RF receipt immediately with `<SMR>`,
            # then relay via SMTP and send `<ER>` (delivery succeeded) or `<EF>` (delivery failed).
            await self.enqueue_wire_payload("<SMR>")
            smtp_res = await self._record_received_vmail_and_relay(rx_row, partner_call, reply_to_email=reply_to_email)
            await self.enqueue_wire_payload("<ER>" if (smtp_res and smtp_res.get("sent")) else "<EF>")
        else:
            await self.enqueue_wire_payload("<SMR>")
            await self._record_received_vmail_and_relay(rx_row, partner_call)

    async def _complete_active_vmail_tx_locked(self) -> None:
        if self.active_vmail_tx is None:
            return
        row, is_park = self.active_vmail_tx
        if row.get("_tx_state") in ("completed", "failed"):
            self.active_vmail_tx = None
            return
        row["_tx_state"] = "completed"
        active_partner = str(self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "").upper()
        self.vmail.mark_vmail_delivered(
            str(row["guid"]),
            partner_callsign=active_partner,
            qso_guid=self.current_qso_guid,
            frequency_hz=self.rig.state.frequency_hz,
            band=self.rig.state.band,
        )
        mode_lbl = "PARKED" if is_park else "DELIVERED"
        dest_lbl = str(row.get("to_callsign") or row.get("recipient_email") or "").strip()
        self.db.add_datastream_entry(
            3,
            self.config.callsign,
            f"[VMAIL {mode_lbl}] '{row.get('subject', '')}' -> {dest_lbl}",
            qso_guid=self.current_qso_guid,
        )
        await self.emit_event(
            "vmail_delivered",
            {
                "guid": row["guid"],
                "to_callsign": row.get("to_callsign", ""),
                "recipient_email": row.get("recipient_email", ""),
                "is_park": is_park,
            },
        )
        self.active_vmail_tx = None
        await self._start_next_vmail_tx()
        await self.vmail_auto.on_vmail_tx_completed(str(row["guid"]), is_park=is_park)

    async def _handle_vmail_tx_accepted(self) -> None:
        async with self._vmail_tx_lock:
            if self.active_vmail_tx is None:
                return
            row, is_park = self.active_vmail_tx
            frames = self.vmail.build_outbound_vmail_wire_frames(row, is_park=is_park)
            for frame in frames[1:]:
                await self.enqueue_wire_payload(frame)

    async def _handle_vmail_smr(self, partner_call: str = "") -> None:
        async with self._vmail_tx_lock:
            if self.active_vmail_tx is None:
                return
            row, is_park = self.active_vmail_tx
            if row.get("_tx_state") in ("completed", "failed"):
                self.active_vmail_tx = None
                return
            frames = self.vmail.build_outbound_vmail_wire_frames(row, is_park=is_park)
            if len(frames) > 1:
                for frame in frames[1:]:
                    await self.enqueue_wire_payload(frame)
                return
            # Verified live from W0TRM <-> WX5OKE and VO1CBL: Email Gateways send `<SMR>` on RF receipt
            # followed by `<ER>` (SMTP success) or `<EF>` (SMTP failure). Keep active_vmail_tx pending
            # until `<ER>` confirms SMTP delivery so `<EF>` leaves failed emails safely in Outbox.
            if str(row.get("recipient_email") or "").strip():
                if row.get("_tx_state") == "pending_smtp":
                    return
                row["_tx_state"] = "pending_smtp"
                who = (
                    partner_call
                    or self.partner_profile.get("callsign")
                    or self.modem.state.connected_callsign
                    or "gateway"
                )
                self.db.add_datastream_entry(
                    3,
                    who,
                    f"[EMAIL GW] {who} received '{row.get('subject', '')}' (<SMR>) — awaiting SMTP delivery (<ER>)...",
                    qso_guid=self.current_qso_guid,
                )
                return
            await self._complete_active_vmail_tx_locked()

    async def _handle_vmail_tx_completed(self) -> None:
        async with self._vmail_tx_lock:
            await self._complete_active_vmail_tx_locked()

    async def _handle_vmail_tx_rejected(self, partner_call: str, tag: str = "<SMJ>") -> None:
        async with self._vmail_tx_lock:
            if self.active_vmail_tx is None:
                return
            row, _ = self.active_vmail_tx
            if row.get("_tx_state") in ("completed", "failed"):
                self.active_vmail_tx = None
                return
            row["_tx_state"] = "failed"
            self.db.add_datastream_entry(
                3,
                partner_call,
                f"[VMAIL REJECTED] {partner_call} rejected VMail '{row.get('subject', '')}' ({tag})",
                qso_guid=self.current_qso_guid,
            )
            self.active_vmail_tx = None
            await self._start_next_vmail_tx()
            await self.vmail_auto.on_vmail_tx_rejected(str(row["guid"]), partner_call, tag)

    async def push_waiting_vmails_in_active_session(self) -> dict[str, Any]:
        if self.modem.state.link_state != "CONNECTED":
            raise ValueError("Not currently connected to a station.")
        partner_profile = self.partner_profile or {}
        partner_call = partner_profile.get("callsign") or self.modem.state.connected_callsign or ""
        if not partner_call:
            raise ValueError("No active partner callsign available.")
        svc_known, allows_park, allows_email = self._partner_service_flags()
        allows_email_guess = allows_email if svc_known else await self._partner_likely_email_gateway(partner_call)
        await self._flush_deferred_awq_handshake()
        count = await self._queue_waiting_vmails_for_partner(
            partner_call,
            partner_allows_parking=allows_park,
            partner_allows_email_gw=allows_email_guess,
        )
        return {"queued": count, "partner": partner_call}

    # --- Subsystem 5: Remote Inquire / Peeking Helpers ---
    async def request_remote_bbs_list(self) -> dict[str, str]:
        self._require_live_connected("querying a remote BBS")
        await self._flush_deferred_awq_handshake()
        await self.enqueue_wire_payload("<BLR>")
        return {"wire_tag": "<BLR>"}

    async def request_remote_bbs_get(self, filename: str) -> dict[str, str]:
        self._require_live_connected("downloading a remote BBS file")
        await self._flush_deferred_awq_handshake()
        tag = f"<BG:{filename}>"
        await self.enqueue_wire_payload(tag)
        return {"wire_tag": tag}

    async def send_remote_inquiry(self, inquiry_type: str, target_callsign: str = "") -> dict[str, Any]:
        self._require_live_connected("sending a remote inquiry")
        mapping = {
            "snr": "<SR>",
            "services": "<SQ>",
            "verbose_snr_start": "<VSI>",
            "verbose_snr_stop": "<VSS>",
            "info": "<INFO>",
            "locator": "<LOCR>",
            "gps": "<GPSR>",
            "version": "<VER>",
            "peek_lh_all": "<LHR>",
            "peek_lh_call": f"<LHC:{target_callsign.upper()}>",
            "peek_schedule": "<FSR>",
            "peek_vmail": "<VRP>",
            "peek_emcomm_conns": "<LCR>",
            "email_gw_addr": "<EGA>",
        }
        tag = mapping.get(inquiry_type, "<SR>")
        if inquiry_type == "verbose_snr_stop":
            self.verbose_snr_active = False
        await self._flush_deferred_awq_handshake()
        await self.enqueue_wire_payload(tag)
        return {"inquiry_type": inquiry_type, "wire_tag": tag}

    async def respond_verbose_snr(self, accept: bool) -> dict[str, Any]:
        self.verbose_snr_pending_invite = False
        self.verbose_snr_active = bool(accept)
        tag = "<VSIR>" if accept else "<VSIJ>"
        await self.enqueue_wire_payload(tag)
        return {"verbose_snr_active": self.verbose_snr_active, "wire_tag": tag}

    def _build_lh_all_response(self) -> str:
        if not self.config.allow_last_heard_peeking or self.lh_peeked_in_qso:
            return "<LHJ>"
        self.lh_peeked_in_qso = True
        rows = self.db.query_all("SELECT from_callsign, band, snr, cqframe_time FROM cqframe ORDER BY id DESC LIMIT 15")
        encoded = ";".join(f"{r['from_callsign']}|{r['band']}|{r['snr']}|{r['cqframe_time']}" for r in rows)
        return f"<LHE:{encoded}>"

    def _build_lh_call_response(self, callsign: str) -> str:
        if not self.config.allow_last_heard_peeking:
            return "<LHJ>"
        row = self.db.query_one(
            "SELECT from_callsign, band, frequency, snr, cqframe_time FROM cqframe WHERE from_callsign = ? ORDER BY id DESC LIMIT 1",
            (callsign.upper().strip(),),
        )
        if not row:
            return f"<LHCE:{callsign.upper()}|NONE>"
        return f"<LHCE:{row['from_callsign']}|{row['band']}|{row['frequency']}|{row['snr']}|{row['cqframe_time']}>"

    def _build_emcomm_conns_response(self) -> str:
        if not self.config.allow_emcomm_peeking:
            return "<LCJ>"
        rows = self.db.query_all("SELECT callsign, starttime FROM qso ORDER BY id DESC LIMIT 5")
        encoded = ";".join(f"{r['callsign']}|{r['starttime']}" for r in rows)
        return f"<LC:{encoded}>"

    def _build_cluster_response(self) -> str:
        rows = self.db.query_all("SELECT callsign, band, frequency FROM cluster_connected_stations")
        encoded = ";".join(f"{r['callsign']}|{r['band']}|{r['frequency']}" for r in rows)
        return f"<CC:{encoded}>"

    # --- Subsystem 6: QSY Negotiation, Slot System & Double-QSY Guard ---
    @staticmethod
    def _make_idle_qsy_state() -> dict[str, Any]:
        return {
            "active": False,
            "phase": "idle",
            "direction": "",
            "target_freq_hz": 0,
            "target_slot": None,
            "partner": "",
            "auto": False,
            "can_cancel": False,
            "message": "",
        }

    def _reset_qsy_state(self) -> None:
        self.qsy_state = self._make_idle_qsy_state()

    def _compute_slot_for_freq(self, freq_hz: int) -> int | None:
        cf = int(self.rig.state.calling_freq_hz or 0)
        if cf <= 0 or freq_hz <= 0:
            return None
        band = str(self.rig.state.band or "").lower()
        step = max(1, self.config.sat_slot_step_hz if band in ("2m", "70cm") else self.config.hf_slot_step_hz)
        delta = freq_hz - cf
        if delta % step == 0:
            cand = delta // step
            if abs(cand) <= 30:
                return cand
        return None

    def _format_qsy_slot_label(self, freq_hz: int) -> str:
        mhz = f"{int(freq_hz) / 1e6:.6f} MHz"
        slot = self._compute_slot_for_freq(int(freq_hz))
        if slot is None:
            return mhz
        if slot == 0:
            return f"CF ({mhz})"
        return f"Slot {slot:+d} ({mhz})"

    async def _pick_clear_qsy_slot(self) -> int:
        """Selects the lowest positive/negative working slot without recent RF traffic in the last 3 minutes."""
        band = str(self.rig.state.band or "").strip().lower()
        cf = int(self.rig.state.calling_freq_hz or 0)
        step = max(1, self.config.sat_slot_step_hz if band in ("2m", "70cm") else self.config.hf_slot_step_hz)
        max_slot = max(1, min(10, int(self.config.allowed_qsy_range_hz) // step))
        busy_slots: set[int] = set()
        if band and cf > 0:
            cutoff_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 180.0))
            recent = await asyncio.to_thread(
                self.db.query_all,
                """
                SELECT frequency, slot FROM cqframe
                WHERE LOWER(band) = ? AND creation_time >= ?
                ORDER BY id DESC LIMIT 100
                """,
                (band, cutoff_iso),
            )
            for row in recent:
                row_slot = int(row.get("slot") or 0)
                if row_slot != 0:
                    busy_slots.add(row_slot)
                rf_hz = int(row.get("frequency") or 0)
                if rf_hz > 0 and rf_hz != cf:
                    slot = round((rf_hz - cf) / step)
                    if abs((cf + slot * step) - rf_hz) <= (step // 3) and slot != 0:
                        busy_slots.add(int(slot))
        preferred: list[int] = []
        for s in range(1, max_slot + 1):
            preferred.append(s)
        for s in range(1, max_slot + 1):
            preferred.append(-s)
        for cand in preferred:
            if cand not in busy_slots:
                return cand
        return 1

    async def _set_qsy_state(
        self,
        *,
        active: bool,
        phase: str,
        direction: str = "",
        target_freq_hz: int = 0,
        partner: str = "",
        auto: bool = False,
        can_cancel: bool = False,
        message: str = "",
    ) -> None:
        next_state = {
            "active": bool(active),
            "phase": str(phase or "idle"),
            "direction": str(direction or ""),
            "target_freq_hz": int(target_freq_hz or 0),
            "target_slot": self._compute_slot_for_freq(int(target_freq_hz)) if target_freq_hz else None,
            "partner": str(partner or "").upper(),
            "auto": bool(auto),
            "can_cancel": bool(can_cancel),
            "message": str(message or ""),
        }
        if next_state == self.qsy_state:
            return
        self.qsy_state = next_state
        await self.emit_event("qsy_update", dict(self.qsy_state))

    async def _clear_qsy_state(self) -> None:
        was_active = bool(self.qsy_state.get("active"))
        self._reset_qsy_state()
        if was_active:
            await self.emit_event("qsy_update", dict(self.qsy_state))

    async def _record_qsy_station_notice(self, partner_call: str, subject: str, body: str) -> None:
        if not self.current_qso_guid or self.incoming_ping or self.outgoing_ping:
            return
        clean_partner = str(partner_call or self.modem.state.connected_callsign or "").strip().upper()
        if not clean_partner:
            return
        st_row = self.db.add_station_entry(
            partner_callsign=clean_partner,
            sender_callsign=clean_partner,
            direction="sys",
            category="session",
            subject=subject,
            body=body,
            qso_guid=self.current_qso_guid,
            read_status=1,
            frequency_hz=self.rig.state.frequency_hz,
            band=self.rig.state.band,
            snr=f"{self.modem.state.his_snr_last:+03d}",
        )
        await self.emit_event("station_event", {"entry": st_row, "chat_counts": self.db.get_unread_chat_summary()})

    def _should_defer_qsy_retune(self, wait_for_buffer: bool = False) -> bool:
        return bool(
            self.modem.state.control_connected
            or self.modem.state.ptt
            or (wait_for_buffer and self.modem.state.data_connected)
        )

    async def _mark_qsy_activity(self, *, force: bool = False) -> None:
        if not force and self._qsy_retune_mono > 0.0 and self._qsy_confirm_deadband_sec > 0.0:
            elapsed = asyncio.get_running_loop().time() - self._qsy_retune_mono
            if elapsed < self._qsy_confirm_deadband_sec:
                logger.debug(
                    "[QSY] Ignoring pre-retune bleed-through activity %.3fs after VFO change (deadband %.2fs)",
                    elapsed,
                    self._qsy_confirm_deadband_sec,
                )
                return
        self._qsy_activity_seen = True
        was_verifying = self.qsy_state.get("phase") == "verifying"
        if was_verifying:
            await self._clear_qsy_state()
        task = self._qsy_fallback_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            self._qsy_fallback_task = None
            task.cancel()
        retune_pending = self._qsy_retune_task is not None and not self._qsy_retune_task.done()
        if not retune_pending and (was_verifying or self._qsy_retune_mono > 0.0):
            await self._flush_deferred_qsy_welcome()

    async def _wait_for_ptt_clear(self, timeout_sec: float) -> None:
        if self.modem.state.ptt:
            if self._ptt_off_event.is_set():
                self._ptt_off_event.clear()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._ptt_off_event.wait(), timeout=timeout_sec)

    async def _wait_for_ptt_quiet_window(
        self,
        quiet_sec: float,
        max_wait_sec: float,
        expected_qso_guid: str = "",
    ) -> None:
        """Waits for continuous `PTT OFF` and RX-idle silence of `quiet_sec` (bounded by `max_wait_sec`).

        After decoding `<QSYR>` or draining `<Q:N>`, `xara` transmits Layer-2 `c50`/`c21`; if the
        remote station misses an ACK, Windows VARA HF retries `c50` every `2.4–3.6 s` (and `xara`
        every `~1.8 s`). Likewise, if the remote station immediately delivers an incoming frame
        (`SN`, `BITRATE ... RX`, or `:8301` data such as `<QJO>`/`<QSYJ>`), holding the pre-QSY
        frequency until both `PTT` and genuine RX events stay quiet for `quiet_sec` (default 4.2 s,
        capped at `max_wait_sec`) avoids mid-ACK and mid-RX VFO jumps without stalling on `xara`'s
        permanent connected-mode `BUSY ON` indicator.
        """
        if quiet_sec <= 0:
            await self._wait_for_ptt_clear(self._qsy_ptt_wait_timeout_sec)
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(quiet_sec, max_wait_sec)
        while True:
            if (
                expected_qso_guid and self.current_qso_guid != expected_qso_guid
            ) or self.modem.state.link_state != "CONNECTED":
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                await self._wait_for_ptt_clear(self._qsy_ptt_wait_timeout_sec)
                return
            # Clear events BEFORE inspecting live PTT state so no PTT ON or RX activity edge is lost
            self._ptt_on_event.clear()
            self._rx_activity_event.clear()
            if self.modem.state.ptt:
                await self._wait_for_ptt_clear(min(self._qsy_ptt_wait_timeout_sec, remaining))
                continue
            wait_slice = min(quiet_sec, remaining)
            ptt_waiter = asyncio.create_task(self._ptt_on_event.wait())
            rx_waiter = asyncio.create_task(self._rx_activity_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {ptt_waiter, rx_waiter},
                    timeout=wait_slice,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                if not done:
                    if not self.modem.state.ptt:
                        return
                    continue
                if ptt_waiter in done:
                    logger.info(
                        "[QSY] Detected PTT retry before %.1fs idle settle — holding %d Hz for VARA ACK turnaround",
                        quiet_sec,
                        self.rig.state.frequency_hz,
                    )
                elif rx_waiter in done:
                    logger.info(
                        "[QSY] Detected incoming RX activity before %.1fs idle settle — holding %d Hz for remote frame",
                        quiet_sec,
                        self.rig.state.frequency_hz,
                    )
            except asyncio.CancelledError:
                for task in (ptt_waiter, rx_waiter):
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                raise

    async def _schedule_or_apply_qsy_retune(
        self,
        *,
        target_hz: int,
        partner_call: str,
        wait_for_buffer: bool,
        post_qsy_wire: str | None = None,
    ) -> bool:
        """Schedules a deferred VFO retune when a live modem is attached, or applies it immediately offline.

        Returns `True` if the retune was scheduled asynchronously (`retune_pending`), else `False`.
        """
        self._pre_qsy_freq_hz = self.rig.state.frequency_hz
        self.cf_qso_warn_until = 0.0
        if self._should_defer_qsy_retune(wait_for_buffer=wait_for_buffer):
            self._cancel_qsy_tasks()
            self._qsy_retune_task = asyncio.create_task(
                self._execute_qsy_retune(
                    target_hz=target_hz,
                    partner_call=partner_call,
                    expected_qso_guid=self.current_qso_guid,
                    wait_for_buffer=wait_for_buffer,
                    post_qsy_wire=post_qsy_wire,
                )
            )
            return True
        await self._apply_qsy_retune(
            target_hz=target_hz,
            partner_call=partner_call,
            expected_qso_guid=self.current_qso_guid,
            post_qsy_wire=post_qsy_wire,
            post_retune_delay_sec=0.0,
            start_fallback=False,
        )
        return False

    async def _wait_for_qsy_buffer_empty(
        self,
        expected_qso_guid: str,
        *,
        allow_incoming_peer_jump: bool = False,
    ) -> str:
        """Waits for queued frames (including QSY control tags) to drain (`BUFFER 0`).

        Returns:
        - `"drained"` when both `currently_sending` and `in_queue` are empty (`BUFFER 0`).
        - `"follow_peer"` when `allow_incoming_peer_jump` is enabled and the remote peer has
          been completely silent on CF for `_qsy_incoming_peer_jump_timeout_sec` (indicating a
          Windows VarAC peer already jumped to the working slot without waiting for CF `<QSYR>` ACK).
        - `"timeout"` when the bounded per-frame / total wait expires.
        - `"aborted"` when the session disconnects or changes.
        """
        loop = asyncio.get_running_loop()
        per_frame_sec = max(0.01, self._qsy_buffer_wait_timeout_sec)
        hard_deadline = loop.time() + (per_frame_sec * 4.0)
        wait_start_mono = loop.time()
        peer_jump_sec = max(0.0, float(self._qsy_incoming_peer_jump_timeout_sec))
        while not self._buffer_empty_event.is_set():
            if (
                expected_qso_guid and self.current_qso_guid != expected_qso_guid
            ) or self.modem.state.link_state != "CONNECTED":
                return "aborted"
            now = loop.time()
            remaining_total = hard_deadline - now
            if remaining_total <= 0:
                return "timeout"
            wait_limit = min(per_frame_sec, remaining_total)
            if allow_incoming_peer_jump and peer_jump_sec > 0.0:
                last_peer_activity = max(wait_start_mono, self._last_peer_rx_mono)
                remaining_peer_jump = peer_jump_sec - (now - last_peer_activity)
                if remaining_peer_jump <= 0.0:
                    return "follow_peer"
                wait_limit = min(wait_limit, remaining_peer_jump)
            # Clear progress event BEFORE re-checking `_buffer_empty_event` so no final drain edge can be missed.
            self._buffer_progress_event.clear()
            if self._buffer_empty_event.is_set():
                return "drained"
            try:
                await asyncio.wait_for(
                    self._buffer_progress_event.wait(),
                    timeout=max(0.001, wait_limit),
                )
            except asyncio.TimeoutError:
                if self._buffer_empty_event.is_set():
                    return "drained"
                if allow_incoming_peer_jump and peer_jump_sec > 0.0:
                    now_after = loop.time()
                    last_peer_activity = max(wait_start_mono, self._last_peer_rx_mono)
                    if (now_after - last_peer_activity) >= peer_jump_sec:
                        return "follow_peer"
                    if (now_after - wait_start_mono) < per_frame_sec and now_after < hard_deadline:
                        continue
                return "timeout"
        return "drained"

    async def _execute_qsy_retune(
        self,
        *,
        target_hz: int,
        partner_call: str,
        expected_qso_guid: str,
        wait_for_buffer: bool,
        post_qsy_wire: str | None = None,
    ) -> None:
        try:
            slot_lbl = self._format_qsy_slot_label(target_hz)
            cur_dir = str(self.qsy_state.get("direction") or self.pending_qsy_offer_direction or "")
            cur_auto = bool(self.qsy_state.get("auto"))
            follow_peer_fast = False
            if wait_for_buffer:
                await self._set_qsy_state(
                    active=True,
                    phase="waiting_tx",
                    direction=cur_dir,
                    target_freq_hz=target_hz,
                    partner=partner_call,
                    auto=cur_auto,
                    can_cancel=True,
                    message=f"QSY to {slot_lbl} — sending over RF before tuning...",
                )
                wait_result = await self._wait_for_qsy_buffer_empty(
                    expected_qso_guid,
                    allow_incoming_peer_jump=(cur_dir == "incoming" and self._qsy_incoming_peer_jump_timeout_sec > 0),
                )
                if wait_result == "aborted":
                    await self._flush_deferred_qsy_welcome()
                    await self._clear_qsy_state()
                    return
                if wait_result == "timeout":
                    logger.warning(
                        "[QSY] Timed out waiting %.1fs for BUFFER 0 before retuning to %d Hz — staying on %d Hz",
                        self._qsy_buffer_wait_timeout_sec,
                        target_hz,
                        self.rig.state.frequency_hz,
                    )
                    if self.pending_qsy_offer_hz == target_hz:
                        self.pending_qsy_offer_hz = None
                        self.pending_qsy_offer_direction = ""
                    await self._flush_deferred_qsy_welcome()
                    await self._clear_qsy_state()
                    return
                if wait_result == "follow_peer":
                    follow_peer_fast = True
                    logger.info(
                        "[QSY] Peer %s silent on %d Hz for %.1fs while awaiting <QSYR> ACK — assuming peer already jumped to %d Hz; following",
                        partner_call,
                        self.rig.state.frequency_hz,
                        self._qsy_incoming_peer_jump_timeout_sec,
                        target_hz,
                    )
            await self._set_qsy_state(
                active=True,
                phase="settling",
                direction=cur_dir,
                target_freq_hz=target_hz,
                partner=partner_call,
                auto=cur_auto,
                can_cancel=True,
                message=(
                    f"QSY to {slot_lbl} — peer already moved, following after PTT clear..."
                    if follow_peer_fast
                    else f"QSY to {slot_lbl} — waiting {self._qsy_post_ptt_settle_sec:.1f}s RF quiet window before tuning..."
                ),
            )
            if follow_peer_fast:
                await self._wait_for_ptt_clear(self._qsy_ptt_wait_timeout_sec)
            else:
                if self._qsy_ptt_start_grace_sec > 0:
                    self._ptt_on_event.clear()
                    if not self.modem.state.ptt:
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(
                                self._ptt_on_event.wait(),
                                timeout=self._qsy_ptt_start_grace_sec,
                            )
                await self._wait_for_ptt_clear(self._qsy_ptt_wait_timeout_sec)
                await self._wait_for_ptt_quiet_window(
                    self._qsy_post_ptt_settle_sec,
                    self._qsy_idle_settle_timeout_sec,
                    expected_qso_guid=expected_qso_guid,
                )

            if (
                expected_qso_guid and self.current_qso_guid != expected_qso_guid
            ) or self.modem.state.link_state != "CONNECTED":
                logger.info(
                    "[QSY] Skipping deferred retune to %d Hz (session ended or changed)",
                    target_hz,
                )
                await self._clear_qsy_state()
                return

            await self._apply_qsy_retune(
                target_hz=target_hz,
                partner_call=partner_call,
                expected_qso_guid=expected_qso_guid,
                post_qsy_wire=post_qsy_wire,
                post_retune_delay_sec=self._qsy_post_retune_settle_sec,
                start_fallback=True,
            )
        except asyncio.CancelledError:
            pass
        finally:
            if self._qsy_retune_task is asyncio.current_task():
                self._qsy_retune_task = None

    async def _apply_qsy_retune(
        self,
        *,
        target_hz: int,
        partner_call: str,
        expected_qso_guid: str = "",
        post_qsy_wire: str | None = None,
        post_retune_delay_sec: float = 0.0,
        start_fallback: bool = False,
    ) -> None:
        self.pending_qsy_offer_hz = None
        self.pending_qsy_offer_direction = ""
        await self.rig.set_frequency(target_hz)
        self.cf_qso_warn_until = 0.0
        self._qsy_activity_seen = False
        self._qsy_retune_mono = asyncio.get_running_loop().time()
        bw_hz = self.modem.state.bandwidth_hz
        slot_lbl = self._format_qsy_slot_label(target_hz)
        logger.info("[QSY] Retuned VFO to %d Hz (keeping active link BW %d Hz)", target_hz, bw_hz)
        self.db.add_datastream_entry(
            3,
            partner_call,
            f"[QSY ACCEPTED] Moved to {target_hz} Hz (BW {bw_hz} Hz)",
            qso_guid=self.current_qso_guid,
        )
        await self._record_qsy_station_notice(
            partner_call,
            "QSY Complete",
            f"Moved VFO to {slot_lbl} (BW {bw_hz} Hz)",
        )
        if start_fallback and self._qsy_fallback_timeout_sec > 0:
            await self._set_qsy_state(
                active=True,
                phase="verifying",
                direction=str(self.qsy_state.get("direction") or ""),
                target_freq_hz=target_hz,
                partner=partner_call,
                auto=bool(self.qsy_state.get("auto")),
                can_cancel=False,
                message=f"Moved to {slot_lbl} — verifying link with {partner_call}...",
            )
        else:
            await self._clear_qsy_state()
        await self.emit_event(
            "qsy_accepted",
            {"callsign": partner_call, "frequency_hz": target_hz, "bandwidth_hz": bw_hz, "slot_label": slot_lbl},
        )
        flush_welcome_now = (not start_fallback) or (self._qsy_fallback_timeout_sec <= 0)
        if post_qsy_wire:
            if post_retune_delay_sec > 0:
                await asyncio.sleep(post_retune_delay_sec)
            if (
                (not expected_qso_guid or self.current_qso_guid == expected_qso_guid)
                and self.modem.state.link_state == "CONNECTED"
            ):
                # Send the post-QSY wire tag (`<TL>` Test Link for callers, `<QSYR>` for `<AWQ>` responders).
                await self.enqueue_wire_payload(post_qsy_wire)
                await self._flush_deferred_awq_handshake()
                if flush_welcome_now or self._qsy_activity_seen:
                    await self._flush_deferred_qsy_welcome()
        elif (
            (not expected_qso_guid or self.current_qso_guid == expected_qso_guid)
            and self.modem.state.link_state == "CONNECTED"
        ):
            await self._flush_deferred_awq_handshake()
            if flush_welcome_now or self._qsy_activity_seen:
                await self._flush_deferred_qsy_welcome()
        if (
            start_fallback
            and not self._qsy_activity_seen
            and self._qsy_fallback_timeout_sec > 0
            and self._pre_qsy_freq_hz is not None
        ):
            fallback_hz = self._pre_qsy_freq_hz
            if self._qsy_fallback_task is not None and not self._qsy_fallback_task.done():
                self._qsy_fallback_task.cancel()
            self._qsy_fallback_task = asyncio.create_task(
                self._wait_for_qsy_fallback(
                    target_hz=target_hz,
                    fallback_hz=fallback_hz,
                    partner_call=partner_call,
                    expected_qso_guid=expected_qso_guid or self.current_qso_guid,
                )
            )

    async def _wait_for_qsy_fallback(
        self,
        *,
        target_hz: int,
        fallback_hz: int | None,
        partner_call: str,
        expected_qso_guid: str,
    ) -> None:
        try:
            await asyncio.sleep(self._qsy_fallback_timeout_sec)
            if fallback_hz is None or fallback_hz <= 0:
                logger.warning("[QSY FALLBACK] No pre-QSY frequency available to restore")
                return
            if (
                not self._qsy_activity_seen
                and expected_qso_guid
                and self.current_qso_guid == expected_qso_guid
                and self.modem.state.link_state == "CONNECTED"
                and self.rig.state.frequency_hz == target_hz
                and fallback_hz != target_hz
            ):
                await self._wait_for_ptt_clear(self._qsy_ptt_wait_timeout_sec)
                if (
                    not self._qsy_activity_seen
                    and self.current_qso_guid == expected_qso_guid
                    and self.modem.state.link_state == "CONNECTED"
                ):
                    await self.rig.set_frequency(fallback_hz)
                    self._qsy_retune_mono = 0.0
                    await self._flush_deferred_awq_handshake()
                    await self._flush_deferred_qsy_welcome()
                    await self._clear_qsy_state()
                    logger.warning(
                        "[QSY FALLBACK] No remote activity on %d Hz after %.1fs — restored %d Hz",
                        target_hz,
                        self._qsy_fallback_timeout_sec,
                        fallback_hz,
                    )
                    self.db.add_datastream_entry(
                        3,
                        partner_call,
                        f"[QSY FALLBACK] No remote activity on {target_hz} Hz after {int(self._qsy_fallback_timeout_sec)}s — restored {fallback_hz} Hz",
                        qso_guid=self.current_qso_guid,
                    )
                    await self._record_qsy_station_notice(
                        partner_call,
                        "QSY Fallback",
                        f"No reply on {self._format_qsy_slot_label(target_hz)} after {int(self._qsy_fallback_timeout_sec)}s — returned to {self._format_qsy_slot_label(fallback_hz)}",
                    )
                    await self.emit_event(
                        "qsy_fallback",
                        {
                            "callsign": partner_call,
                            "from_frequency_hz": target_hz,
                            "restored_frequency_hz": fallback_hz,
                        },
                    )
        except asyncio.CancelledError:
            pass
        finally:
            if self._qsy_fallback_task is asyncio.current_task():
                self._qsy_fallback_task = None

    async def request_qsy(
        self,
        target_freq_hz: int | None = None,
        slot: int | None = None,
        direction: str = "freq",
        *,
        auto_initiated: bool = False,
    ) -> dict[str, Any]:
        self._require_live_connected("proposing a QSY")
        self._cancel_vmail_cf_qsy_task()
        if not auto_initiated:
            self._note_operator_takeover("manual QSY")
        cf = self.rig.state.calling_freq_hz
        step = max(1, self.config.hf_slot_step_hz)
        if slot is not None:
            freq = self.rig.compute_slot_frequency(cf, slot)
        elif target_freq_hz is not None:
            freq = int(target_freq_hz)
        elif direction in ("up", "qsyu"):
            freq = self.rig.state.frequency_hz + step
        elif direction in ("down", "qsyd"):
            freq = self.rig.state.frequency_hz - step
        else:
            freq = self.rig.state.frequency_hz + step
        self.pending_qsy_offer_hz = freq
        self.pending_qsy_offer_direction = "outgoing"
        self.cf_qso_warn_until = 0.0
        self.last_qsy_request_ts = time.time()
        if self.outgoing_connection and not self.outgoing_handshake_sent and self.rig.state.on_calling_freq:
            # Defer CF handshake until after QSY completes (or falls back) so the 30s fallback
            # timer never dumps `<Q>` / `de<FC:...>` / `<SM>` behind an in-flight `<Q:N>` proposal.
            self._deferred_awq_handshake = True
            self._cancel_outgoing_handshake_timeout()

        delta_hz = freq - self.rig.state.frequency_hz
        slot_offset: int | None = None
        if (freq - cf) % step == 0:
            candidate = (freq - cf) // step
            if 1 <= abs(candidate) <= 30:
                slot_offset = candidate

        if direction == "qsyu":
            wire = "<QSYU>"
        elif direction == "qsyd":
            wire = "<QSYD>"
        elif direction == "qsyi":
            wire = f"<QSYI:{freq}>"
        elif direction == "legacy":
            wire = f"<QSYF>{freq}</QSYF>"
        elif direction == "qf":
            wire = f"<QF:{freq}>"
        elif direction == "hz" and delta_hz != 0:
            wire = f"<Q:{delta_hz:+d}>"
        elif direction == "slot" and slot_offset is not None:
            wire = f"<Q:{slot_offset:+d}>"
        elif delta_hz != 0 and abs(delta_hz) % 10 == 0:
            # Empirically verified via 6 live Windows-to-Windows VarAC v16.1.0 20m captures:
            # `<Q:N>` encodes relative frequency offset in signed decahertz (10 Hz units, no `+` sign):
            #   +750 Hz -> `6 <Q:75>`, -750 Hz -> `7 <Q:-75>`, +2250 Hz -> `7 <Q:225>`, +3000 Hz -> `7 <Q:300>`.
            wire = f"<Q:{delta_hz // 10}>"
        else:
            wire = f"<QF:{freq}>"

        await self.enqueue_wire_payload(wire)
        if self.current_qso_guid:
            self.db.add_datastream_entry(
                3,
                self.config.callsign,
                f"[QSY TX] Proposed QSY to {freq} Hz ({wire})",
                qso_guid=self.current_qso_guid,
            )

        partner_call = self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "REMOTE"
        slot_lbl = self._format_qsy_slot_label(freq)
        auto_qsy = bool(self.partner_profile.get("away_auto_qsy")) and freq != self.rig.state.frequency_hz
        retune_pending = False
        await self._set_qsy_state(
            active=True,
            phase="waiting_tx" if auto_qsy else "proposing",
            direction="outgoing",
            target_freq_hz=freq,
            partner=partner_call,
            auto=auto_initiated or auto_qsy,
            can_cancel=True,
            message=(
                f"Auto-QSY to {slot_lbl} — sending {wire} to {partner_call}..."
                if auto_initiated
                else f"QSY Pending: Proposed {slot_lbl} — waiting for {partner_call}..."
            ),
        )
        if auto_qsy and self._should_defer_qsy_retune(wait_for_buffer=True):
            # Windows VarAC v16.1.0 `<AWQ>` peers jump off CF immediately after Layer-2 ACK (`BUFFER 0`)
            # without sending `<QSYR>` on CF; `<QSYR>` is sent on the new working slot.
            # Holding CF through `_wait_for_ptt_quiet_window` still catches any immediate `<QJO>`/`<QSYJ>` rejection.
            retune_pending = await self._schedule_or_apply_qsy_retune(
                target_hz=freq,
                partner_call=partner_call,
                wait_for_buffer=True,
                post_qsy_wire="<TL>",
            )

        return {
            "pending_qsy_offer_hz": freq,
            "pending_qsy_offer_direction": "outgoing",
            "wire": wire,
            "direction": direction,
            "auto_qsy": auto_qsy,
            "retune_pending": retune_pending,
            "qsy_state": dict(self.qsy_state),
        }

    async def _handle_incoming_qsy_request(self, target_freq_hz: int, partner_call: str) -> None:
        # Double-QSY collision guard within 10 seconds
        if (time.time() - self.last_qsy_request_ts) < 10.0 and self.pending_qsy_offer_hz is not None:
            if self.config.callsign.upper() < partner_call.upper():
                return
        if abs(target_freq_hz - self.rig.state.calling_freq_hz) > self.config.allowed_qsy_range_hz:
            await self.enqueue_wire_payload("<QJO>")
            return
        self.pending_qsy_offer_hz = target_freq_hz
        self.pending_qsy_offer_direction = "incoming"
        self.cf_qso_warn_until = 0.0
        slot_lbl = self._format_qsy_slot_label(target_freq_hz)
        await self.emit_event("qsy_invitation", {"from": partner_call, "frequency_hz": target_freq_hz, "slot_label": slot_lbl})
        # Precedence is deliberate: when we advertised `<AWQ>` (`away_enabled and away_auto_qsy`),
        # the caller jumps immediately after `BUFFER 0` and expects `<QSYR>` on the new working slot
        # (`auto_qsy=True`). Otherwise, interactive `auto_accept_qsy` transmits `<QSYR>` on CF first
        # so an interactive caller knows we accepted before both sides retune (`auto_qsy=False`).
        if self.config.away_enabled and self.config.away_auto_qsy:
            logger.info(
                "[QSY] Auto-accepting incoming QSY to %d Hz from %s (Away + Auto-QSY enabled)",
                target_freq_hz,
                partner_call,
            )
            await self._record_qsy_station_notice(
                partner_call,
                "Auto-QSY",
                f"{partner_call} requested {slot_lbl} — auto-moving (Away Auto-QSY)...",
            )
            await self.respond_qsy(True, auto_qsy=True)
            return
        if self.config.auto_accept_qsy:
            logger.info(
                "[QSY] Auto-accepting incoming QSY to %d Hz from %s (Auto-Accept QSY enabled)",
                target_freq_hz,
                partner_call,
            )
            await self._record_qsy_station_notice(
                partner_call,
                "Auto-QSY",
                f"{partner_call} requested {slot_lbl} — auto-accepting & moving...",
            )
            await self.respond_qsy(True, auto_qsy=False, auto_accepted=True)
            return
        await self._set_qsy_state(
            active=True,
            phase="invitation",
            direction="incoming",
            target_freq_hz=target_freq_hz,
            partner=partner_call,
            auto=False,
            can_cancel=True,
            message=f"Incoming QSY Invitation from {partner_call}: {slot_lbl}",
        )

    async def respond_qsy(
        self,
        accept: bool,
        *,
        auto_qsy: bool = False,
        auto_accepted: bool = False,
    ) -> dict[str, Any]:
        freq = self.pending_qsy_offer_hz
        offer_dir = self.pending_qsy_offer_direction
        if offer_dir == "outgoing" and not auto_qsy:
            if accept:
                raise ValueError("Cannot accept your own outgoing QSY proposal — wait for partner or auto-retune.")
            self.pending_qsy_offer_hz = None
            self.pending_qsy_offer_direction = ""
            self._cancel_qsy_tasks()
            await self._flush_deferred_qsy_welcome()
            await self._clear_qsy_state()
            return {"accepted": False, "cancelled": True, "wire": ""}
        if not accept and freq is None and self.qsy_state.get("active") and self.qsy_state.get("can_cancel"):
            self._cancel_qsy_tasks()
            await self._flush_deferred_qsy_welcome()
            await self._clear_qsy_state()
            return {"accepted": False, "cancelled": True, "wire": ""}
        if not accept or freq is None or freq <= 0:
            partner_call = self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "REMOTE"
            had_offer = bool(freq and freq > 0)
            self.pending_qsy_offer_hz = None
            self.pending_qsy_offer_direction = ""
            await self._clear_qsy_state()
            await self.enqueue_wire_payload("<QSYJ>")
            if had_offer:
                await self._record_qsy_station_notice(
                    partner_call,
                    "QSY Declined",
                    f"Declined QSY invitation from {partner_call} — staying on {self._format_qsy_slot_label(self.rig.state.frequency_hz)}",
                )
            return {"accepted": False, "wire": "<QSYJ>"}
        self.pending_qsy_offer_hz = None
        self.pending_qsy_offer_direction = ""
        partner_call = self.partner_profile.get("callsign") or self.modem.state.connected_callsign or "REMOTE"
        slot_lbl = self._format_qsy_slot_label(freq)
        if auto_qsy:
            await self._set_qsy_state(
                active=True,
                phase="settling",
                direction="incoming",
                target_freq_hz=freq,
                partner=partner_call,
                auto=True,
                can_cancel=True,
                message=f"Auto-QSY to {slot_lbl} — waiting for RF quiet window before tuning...",
            )
            # Match Windows VarAC v16.1.0 `<AWQ>` responder behavior: retune immediately after Layer-2
            # `c50`/`c21` turnaround of `<Q:N>` and transmit `<QSYR>` on the new working slot.
            retune_pending = await self._schedule_or_apply_qsy_retune(
                target_hz=freq,
                partner_call=partner_call,
                wait_for_buffer=False,
                post_qsy_wire="<QSYR>",
            )
            return {
                "accepted": True,
                "frequency_hz": freq,
                "wire": "<QSYR>",
                "retune_pending": retune_pending,
                "auto_qsy": True,
            }
        await self._set_qsy_state(
            active=True,
            phase="waiting_tx",
            direction="incoming",
            target_freq_hz=freq,
            partner=partner_call,
            auto=auto_accepted,
            can_cancel=True,
            message=(
                f"Auto-QSY to {slot_lbl} — sending <QSYR> to {partner_call}..."
                if auto_accepted
                else f"Accepted QSY to {slot_lbl} — sending <QSYR> to {partner_call}..."
            ),
        )
        # Prioritize `<QSYR>` ahead of queued CF frames (`3 <Q>`, Welcome) so the peer isn't stranded
        # waiting 50-80s on CF; drop redundant unsent `<Q>` and defer unsent Welcome until after QSY.
        if self.in_queue:
            self.in_queue = [item for item in self.in_queue if item != "<Q>"]
            if self._last_welcome_wire and self._last_welcome_wire in self.in_queue:
                self.in_queue.remove(self._last_welcome_wire)
                self._deferred_qsy_welcome = self._last_welcome_wire
        await self.enqueue_wire_payload("<QSYR>", priority=True)
        retune_pending = await self._schedule_or_apply_qsy_retune(
            target_hz=freq,
            partner_call=partner_call,
            wait_for_buffer=True,
            post_qsy_wire=None,
        )
        return {"accepted": True, "frequency_hz": freq, "wire": "<QSYR>", "retune_pending": retune_pending}

    # --- Unconnected KISS (:8100): CQ with Slot Wait, Beacons, Broadcasts & EmComm ---
    async def transmit_cq(
        self,
        cq_type: str = "CQ",
        bandwidth: int = 2300,
        slot: int = 0,
        auto_select_slot: bool = False,
        free_text: str = "",
        *,
        operator_initiated: bool = True,
    ) -> dict[str, Any]:
        chosen_slot = 1 if (auto_select_slot and slot == 0) else slot
        if not self.config.ptt_disabled:
            await self.ensure_tx_interlock_lease(
                action=f"KISS {cq_type}",
                callsign=cq_type,
                operator_initiated=operator_initiated,
                short_burst=True,
                raise_on_block=True,
            )
            await self.rig.ensure_no_drift_before_tx()
        # Step 1: Ensure rig is on Calling Frequency to transmit the CQ frame
        await self.rig.set_frequency(self.rig.state.calling_freq_hz)
        frame = build_cq_frame(
            self.config.full_callsign or self.config.callsign,
            self.config.locator,
            bandwidth=bandwidth,
            slot=chosen_slot,
            cq_type=cq_type,
            free_text=free_text,
        )
        await self.modem.send_kiss_frame(frame)
        # Step 2: Automatically QSY to the target Slot and start the CQ Slot Wait countdown
        if chosen_slot != 0:
            await self.rig.set_slot(chosen_slot)
            await self.modem.set_bandwidth(bandwidth)
            self.cq_slot_wait_until = time.time() + self.config.cq_slot_wait_seconds
        return {
            "cq_type": cq_type,
            "slot": chosen_slot,
            "frequency_hz": self.rig.state.frequency_hz,
            "bandwidth": bandwidth,
            "wait_seconds": self.config.cq_slot_wait_seconds if chosen_slot != 0 else 0,
        }

    async def _maybe_transmit_periodic_beacon(self, now: float) -> bool:
        """Transmits a periodic unconnected KISS beacon when enabled, due, idle, clear, and on CF.

        Serialized with `self._beacon_lock` against manual/auto `transmit_beacon()` calls so concurrent
        ticks or operator triggers can never double-transmit. On transient failure or interlock block,
        `_last_beacon_ts` is intentionally left at the last *successful* TX timestamp while
        `_next_periodic_beacon_retry_ts` enforces retry backoff (`_periodic_beacon_retry_backoff_sec`).
        """
        async with self._beacon_lock:
            if not self.config.beacon_enabled or self.config.ptt_disabled:
                return False
            interval_min = int(self.config.beacon_interval_min or 0)
            if interval_min <= 0:
                return False
            if not (self.modem.state.control_connected and self.modem.state.kiss_connected):
                return False
            if not self.rig.state.on_calling_freq:
                return False
            if (
                self.modem.state.link_state != "DISCONNECTED"
                or self.modem.state.ptt
                or self.modem.state.busy
                or self.cq_slot_wait_until > 0.0
                or self.rig.state.sniffer_active
                or self.scheduler.ale_active
                or self.vmail_auto.is_holding_band()
                or self.files.active_tx is not None
                or self.files.active_rx is not None
            ):
                return False
            if now < self._next_periodic_beacon_retry_ts:
                return False
            interval_sec = max(60.0, float(interval_min) * 60.0)
            if (now - self._last_beacon_ts) < interval_sec:
                return False
            try:
                res = await self._transmit_beacon_unlocked(operator_initiated=False)
            except Exception as exc:
                self._next_periodic_beacon_retry_ts = now + self._periodic_beacon_retry_backoff_sec
                logger.warning("[BEACON] Periodic beacon attempt failed: %s", exc)
                return False
            if res.get("transmitted"):
                logger.info(
                    "[BEACON] Sent periodic beacon on %s (%.6f MHz; interval=%dm)",
                    self.rig.state.band,
                    self.rig.state.frequency_hz / 1e6,
                    interval_min,
                )
                self.db.add_datastream_entry(
                    3,
                    self.config.callsign,
                    f"[BEACON] Periodic beacon sent on {self.rig.state.band} ({self.rig.state.frequency_hz / 1e6:.6f} MHz)",
                    qso_guid=self.current_qso_guid,
                )
                return True
            self._next_periodic_beacon_retry_ts = now + self._periodic_beacon_retry_backoff_sec
            return False

    async def _transmit_beacon_unlocked(self, *, operator_initiated: bool = True) -> dict[str, Any]:
        """Transmits a KISS `0x02` beacon (caller must hold `self._beacon_lock`).

        Only advances `_last_beacon_ts` / `_last_beacon_tx_ts` after a successful write so failed
        attempts (interlock block or mid-write KISS drop) remain eligible for retry after backoff.
        """
        if not self.config.ptt_disabled:
            chk = await self.ensure_tx_interlock_lease(
                action="KISS BEACON",
                callsign="BEACON",
                operator_initiated=operator_initiated,
                short_burst=True,
                raise_on_block=operator_initiated,
            )
            if not chk.get("allowed", False):
                return {
                    "transmitted": False,
                    "interlock_blocked": True,
                    "reason": str(chk.get("reason") or ""),
                    "callsign": self.config.callsign,
                    "frequency_hz": self.rig.state.frequency_hz,
                }
            await self.rig.ensure_no_drift_before_tx()
        frame = build_beacon_frame(
            self.config.full_callsign or self.config.callsign,
            self.config.locator,
            is_emcomm=(self.config.ui_mode == "EmComm"),
            is_email_gw=self.config.email_gateway_enabled,
            is_ai_gw=self.config.ai_gateway_enabled,
            is_bbs=self.config.bbs_enabled,
            vmail_parking=self.config.vmail_parking_enabled,
            is_scanning=self.scheduler.scanner_active,
        )
        was_kiss_connected = self.modem.state.kiss_connected
        await self.modem.send_kiss_frame(frame)
        if was_kiss_connected and not self.modem.state.kiss_connected:
            return {
                "transmitted": False,
                "reason": "KISS socket disconnected during beacon transmit",
                "callsign": self.config.callsign,
                "frequency_hz": self.rig.state.frequency_hz,
            }
        if not self.config.ptt_disabled:
            now_ts = time.time()
            self._last_beacon_ts = now_ts
            self._last_beacon_tx_ts = now_ts
            self._next_periodic_beacon_retry_ts = 0.0
        return {"transmitted": True, "callsign": self.config.callsign, "frequency_hz": self.rig.state.frequency_hz}

    async def transmit_beacon(self, *, operator_initiated: bool = True) -> dict[str, Any]:
        async with self._beacon_lock:
            return await self._transmit_beacon_unlocked(operator_initiated=operator_initiated)

    async def transmit_broadcast(
        self,
        to_callsign: str,
        message: str,
        via_callsign: str = "",
        *,
        operator_initiated: bool = True,
    ) -> dict[str, Any]:
        if not self.config.ptt_disabled:
            await self.ensure_tx_interlock_lease(
                action=f"KISS BROADCAST -> {to_callsign.upper()}",
                callsign=to_callsign,
                operator_initiated=operator_initiated,
                short_burst=True,
                raise_on_block=True,
            )
            await self.rig.ensure_no_drift_before_tx()
        frame = build_broadcast_frame(
            self.config.full_callsign or self.config.callsign,
            to_callsign,
            message,
            via_call=via_callsign,
        )
        await self.modem.send_kiss_frame(frame)
        rec = self.db.add_broadcast(
            from_callsign=self.config.callsign,
            to_callsign=to_callsign,
            via_callsign=via_callsign,
            band=self.rig.state.band,
            frequency=self.rig.state.frequency_hz,
            snr=0,
            message=message,
        )
        return rec

    async def transmit_emcomm_checkin(self, *, operator_initiated: bool = True) -> dict[str, Any]:
        if not self.config.ptt_disabled:
            await self.ensure_tx_interlock_lease(
                action="KISS EMCOMM CHECK-IN",
                callsign="EMCOMM",
                operator_initiated=operator_initiated,
                short_burst=True,
                raise_on_block=True,
            )
            await self.rig.ensure_no_drift_before_tx()
        frame = build_emcomm_checkin_frame(self.config.full_callsign or self.config.callsign)
        await self.modem.send_kiss_frame(frame)
        return {"transmitted": True, "tag": "<EC>"}

    async def transmit_pathfinder(
        self,
        target_callsign: str,
        *,
        operator_initiated: bool = True,
    ) -> dict[str, Any]:
        clean_target = str(target_callsign or "").strip().upper()
        if not self.config.ptt_disabled:
            chk = await self.ensure_tx_interlock_lease(
                action=f"KISS PATHFINDER ^{clean_target}",
                callsign=clean_target,
                operator_initiated=operator_initiated,
                short_burst=True,
                raise_on_block=operator_initiated,
            )
            if not chk.get("allowed", False):
                return {
                    "transmitted": False,
                    "interlock_blocked": True,
                    "reason": str(chk.get("reason") or ""),
                    "target_callsign": clean_target,
                    "results": self.vmail.pathfinder_results,
                }
            await self.rig.ensure_no_drift_before_tx()
        frame = self.vmail.build_pathfinder_query(clean_target)
        await self.modem.send_kiss_frame(frame)
        return {
            "transmitted": True,
            "target_callsign": clean_target,
            "results": self.vmail.pathfinder_results,
        }

    def _cancel_pending_smp_tasks(self) -> None:
        items = list(self._pending_smp_tasks.items())
        self._pending_smp_tasks.clear()
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        for base_call, task in items:
            if not task.done() and task is not cur:
                task.cancel()
                # Release immediately as well in case the task was cancelled before entering its try/finally
                self.vmail.release_relay_notification_throttle(base_call)

    def _schedule_relay_smp_notify(self, heard_callsign: str) -> asyncio.Task[None] | None:
        """Schedules a polite, LBT-guarded KISS `<SMP>` relay notification without blocking KISS RX."""
        base_call = base_callsign(heard_callsign)
        if not base_call or self.config.ptt_disabled:
            return None
        if self.modem.state.link_state != "DISCONNECTED" or not self.rig.state.on_calling_freq:
            return None
        if self.vmail_auto.should_suppress_smp_for_callsign(heard_callsign):
            return None
        existing = self._pending_smp_tasks.get(base_call)
        if existing is not None and not existing.done():
            return existing
        notify_frame = self.vmail.check_and_build_relay_notification(heard_callsign)
        if notify_frame is None:
            return None
        task = asyncio.create_task(self._send_delayed_relay_smp(base_call, heard_callsign, notify_frame))
        self._pending_smp_tasks[base_call] = task
        return task

    async def _send_delayed_relay_smp(self, base_call: str, heard_callsign: str, notify_frame: bytes) -> None:
        sent = False
        try:
            if self._relay_smp_delay_sec > 0:
                await asyncio.sleep(self._relay_smp_delay_sec)
            if (
                self.config.ptt_disabled
                or self.modem.state.link_state != "DISCONNECTED"
                or not self.rig.state.on_calling_freq
                or self.vmail_auto.should_suppress_smp_for_callsign(heard_callsign)
            ):
                return
            if self.modem.state.control_connected and not self.config.ignore_dcd:
                clear = await self.modem.wait_for_channel_clear(timeout_sec=self._relay_smp_lbt_timeout_sec)
                if not clear:
                    logger.info("[VMAIL RELAY] Channel stayed busy — skipping delayed <SMP> -> %s", base_call)
                    return
            if (
                self.config.ptt_disabled
                or self.modem.state.link_state != "DISCONNECTED"
                or not self.rig.state.on_calling_freq
                or self.vmail_auto.should_suppress_smp_for_callsign(heard_callsign)
            ):
                return
            chk = await self.ensure_tx_interlock_lease(
                action=f"VMAIL <SMP> -> {base_call}",
                callsign=base_call,
                operator_initiated=False,
                short_burst=True,
                raise_on_block=False,
            )
            if not chk.get("allowed", False):
                return
            logger.info("[VMAIL RELAY] Sending KISS <SMP> notification -> %s", base_call)
            await self.modem.send_kiss_frame(notify_frame)
            sent = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[VMAIL RELAY] Failed delayed KISS <SMP> -> %s: %s", base_call, exc)
        finally:
            if not sent:
                self.vmail.release_relay_notification_throttle(base_call)
            if self._pending_smp_tasks.get(base_call) is asyncio.current_task():
                self._pending_smp_tasks.pop(base_call, None)

    async def handle_modem_kiss_frame(self, raw_kiss: bytes) -> None:
        decoded = decode_ax25_ui_kiss(raw_kiss)
        if decoded is None:
            return
        snr = await self.modem.wait_for_fresh_snr()
        flags = decoded.flags or {}
        if decoded.frame_type in ("BEACON", "CQ"):
            ftype_id = 1 if decoded.frame_type == "BEACON" else 2
            row = self.db.add_cqframe(
                frame_type_id=ftype_id,
                from_callsign=decoded.from_callsign,
                band=self.rig.state.band,
                frequency=self.rig.state.frequency_hz,
                bandwidth=decoded.bandwidth,
                snr=snr,
                slot=decoded.slot,
                locator=decoded.locator,
                data=decoded.message,
                is_emcomm=flags.get("is_emcomm", False),
                is_email_gateway=flags.get("is_email_gateway", False),
                is_ai_gateway=flags.get("is_ai_gateway", False),
                is_bbs=flags.get("is_bbs", False),
                vmail_parking_allowed=flags.get("vmail_parking_allowed", False),
                is_scanning=flags.get("is_scanning", False),
            )
            self._check_alert_tags(ftype_id, decoded.from_callsign, "CQ", f"{decoded.from_callsign} {decoded.message}")
            self._schedule_relay_smp_notify(decoded.from_callsign)
            self._notify_ale_rf_signal(
                kind=decoded.frame_type,
                from_callsign=decoded.from_callsign,
                band=self.rig.state.band,
                frequency_hz=self.rig.state.frequency_hz,
                snr=snr,
                slot=decoded.slot,
            )
            self.vmail_auto.on_rf_station_heard(
                callsign=decoded.from_callsign,
                band=self.rig.state.band,
                frequency_hz=self.rig.state.frequency_hz,
                slot=decoded.slot,
                snr=snr,
                kind=decoded.frame_type,
            )
            await self.emit_event("kiss_cqframe", row)
        elif decoded.frame_type == "BROADCAST":
            logger.info("KISS RX BROADCAST: %s -> %s: %r", decoded.from_callsign, decoded.to_callsign, decoded.message)
            row = self.db.add_broadcast(
                from_callsign=decoded.from_callsign,
                to_callsign=decoded.to_callsign,
                via_callsign=decoded.via_callsign,
                band=self.rig.state.band,
                frequency=self.rig.state.frequency_hz,
                snr=snr,
                message=decoded.message,
            )
            self._check_alert_tags(3, decoded.from_callsign, decoded.to_callsign, decoded.message)
            self._notify_ale_rf_signal(
                kind="BROADCAST",
                from_callsign=decoded.from_callsign,
                band=self.rig.state.band,
                frequency_hz=self.rig.state.frequency_hz,
                snr=snr,
            )
            self.vmail_auto.on_rf_station_heard(
                callsign=decoded.from_callsign,
                band=self.rig.state.band,
                frequency_hz=self.rig.state.frequency_hz,
                slot=0,
                snr=snr,
                kind="BROADCAST",
            )
            await self.emit_event("kiss_broadcast", row)
        elif decoded.frame_type == "RELAY_NOTIFY":
            logger.info(
                "KISS RX RELAY_NOTIFY (cmd=0x%02x): %s -> %s: %r",
                decoded.kiss_cmd,
                decoded.from_callsign,
                decoded.to_callsign,
                decoded.message,
            )
            cnt = 1
            if "count=" in decoded.message:
                _, _, cstr = decoded.message.partition("count=")
                if cstr.isdigit():
                    cnt = int(cstr)
            rec = self.vmail.record_incoming_relay_notification(
                from_callsign=decoded.from_callsign,
                to_callsign=decoded.to_callsign,
                frequency=self.rig.state.frequency_hz,
                band=self.rig.state.band,
                snr=snr,
                vmail_count=cnt,
            )
            self.db.add_datastream_entry(
                3,
                decoded.from_callsign,
                f"[RF VMAIL RELAY NOTIFY -> {decoded.to_callsign}] {decoded.message} (SNR {snr} dB)",
                qso_guid=self.current_qso_guid,
            )
            await self.vmail_auto.on_relay_notify_received(
                from_callsign=decoded.from_callsign,
                to_callsign=decoded.to_callsign,
                band=self.rig.state.band,
                frequency_hz=self.rig.state.frequency_hz,
                snr=snr,
                message=decoded.message,
            )
            await self.emit_event("kiss_relay_notify", rec)
        elif decoded.frame_type == "PATHFINDER_REQ":
            logger.info(
                "KISS RX PATHFINDER_REQ (cmd=0x%02x): %s -> %s searching %r",
                decoded.kiss_cmd,
                decoded.from_callsign,
                decoded.to_callsign,
                decoded.message,
            )
            self.vmail.record_overheard_pathfinder_query(decoded.from_callsign, decoded.message)
            self.db.add_datastream_entry(
                3,
                decoded.from_callsign,
                f"[RF PATHFINDER QUERY] {decoded.from_callsign} searching for {decoded.message} (SNR {snr} dB)",
                qso_guid=self.current_qso_guid,
            )
            resp_frame = self.vmail.handle_incoming_pathfinder_query(
                decoded.from_callsign,
                decoded.message,
                rx_snr=snr,
            )
            if resp_frame is not None and self.config.auto_respond_pathfinder and not self.config.ptt_disabled:
                chk = await self.ensure_tx_interlock_lease(
                    action=f"PATHFINDER AUTO-REPLY -> {decoded.from_callsign}",
                    callsign=decoded.from_callsign,
                    operator_initiated=False,
                    short_burst=True,
                    raise_on_block=False,
                )
                if chk.get("allowed", False):
                    await self.modem.send_kiss_frame(resp_frame)
            await self.emit_event("kiss_pathfinder_req", {"from_callsign": decoded.from_callsign, "target": decoded.message, "snr": snr})
        elif decoded.frame_type == "PATHFINDER_RESP":
            logger.info(
                "KISS RX PATHFINDER_RESP (cmd=0x%02x): %s -> %s: %r",
                decoded.kiss_cmd,
                decoded.from_callsign,
                decoded.to_callsign,
                decoded.message,
            )
            my_base = self.config.callsign.split("/")[0].split("-")[0].upper().strip()
            to_base = decoded.to_callsign.split("/")[0].split("-")[0].upper().strip()
            addressed_to_me = (not to_base) or (to_base in (my_base, "ALL"))
            entry = self.vmail.handle_incoming_pathfinder_response(
                decoded.from_callsign,
                decoded.message,
                default_band=self.rig.state.band,
                record=addressed_to_me,
                to_callsign=decoded.to_callsign,
                rx_snr=snr,
                frequency_hz=self.rig.state.frequency_hz,
            )
            detail = (
                f"DIRECT {entry['snr']:+d} dB"
                if entry.get("direct")
                else f"{decoded.message} ({entry['snr']:+d} dB, {entry['band']}, {entry['last_seen']})"
            )
            self.db.add_datastream_entry(
                3,
                decoded.from_callsign,
                f"[RF PATHFINDER REPLY -> {decoded.to_callsign}] {detail} (RX SNR {snr} dB)",
                qso_guid=self.current_qso_guid,
            )
            if entry.get("direct"):
                self.vmail_auto.on_rf_station_heard(
                    callsign=decoded.from_callsign,
                    band=str(entry.get("band") or self.rig.state.band),
                    frequency_hz=self.rig.state.frequency_hz,
                    slot=0,
                    snr=snr,
                    kind="PATHFINDER_DIRECT",
                )
            if addressed_to_me:
                pf_target = str(
                    entry.get("target_callsign")
                    or (self.scheduler.ale_target_callsign if self.scheduler.ale_active else "")
                )
                if pf_target:
                    pf_band = str(entry.get("band") or self.rig.state.band).strip().lower()
                    self._notify_ale_rf_signal(
                        kind="PATHFINDER_RESP",
                        from_callsign=pf_target,
                        band=pf_band,
                        frequency_hz=BAND_CALLING_FREQ_MAP.get(pf_band, self.rig.state.frequency_hz),
                        snr=int(entry.get("snr") or snr),
                        direct=bool(entry.get("direct")),
                        relay_callsign=decoded.from_callsign,
                    )
            await self.emit_event("kiss_pathfinder_resp", entry)
        elif decoded.frame_type == "EMCOMM_CHECKIN":
            self.db.add_datastream_entry(
                3,
                decoded.from_callsign,
                f"[RF EMCOMM CHECK-IN] {decoded.message} (SNR {snr} dB)",
                qso_guid=self.current_qso_guid,
            )
            if self.config.ui_mode == "EmComm" and not self.config.ptt_disabled:
                await self.transmit_beacon(operator_initiated=False)
            await self.emit_event("kiss_emcomm_checkin", {"from_callsign": decoded.from_callsign, "message": decoded.message, "snr": snr})

    # --- Subsystem 7b: Multi-Band ALE (Automatic Link Establishment) ---
    async def _cancel_ale_task(self) -> None:
        task = self._ale_task
        if task is not None and task is not asyncio.current_task():
            self._ale_task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("ALE hunt task failed during cancellation: %s", exc)

    def _notify_ale_rf_signal(
        self,
        *,
        kind: str,
        from_callsign: str,
        band: str,
        frequency_hz: int,
        snr: int = 0,
        slot: int = 0,
        direct: bool = True,
        relay_callsign: str = "",
    ) -> None:
        if not self.scheduler.ale_active:
            return
        target_base = base_callsign(self.scheduler.ale_target_callsign)
        if not target_base or base_callsign(from_callsign) != target_base:
            return
        self._ale_signal_payload = {
            "kind": kind,
            "callsign": from_callsign.upper().strip(),
            "band": str(band or self.rig.state.band).strip().lower(),
            "frequency_hz": int(frequency_hz or self.rig.state.frequency_hz),
            "snr": int(snr),
            "slot": int(slot or 0),
            "direct": bool(direct),
            "relay_callsign": relay_callsign.upper().strip(),
        }
        self._ale_signal_event.set()

    async def get_ale_candidates_enriched(
        self,
        callsign: str,
        lookback_days: int = 14,
        *,
        refresh_psk: bool = False,
    ) -> dict[str, Any]:
        clean_call = str(callsign or "").strip().upper()
        if refresh_psk and self.config.grid_buster_url:
            await self.refresh_psk_spots()
        psk_res = await self.integrations.fetch_grid_buster_callsign_spots(clean_call, minutes=120)
        psk_spots = psk_res.get("spots", []) if psk_res.get("ok") else []
        candidates = self.scheduler.get_ale_candidates(
            clean_call,
            lookback_days=lookback_days,
            psk_callsign_spots=psk_spots,
            pathfinder_results=self.vmail.pathfinder_results,
            current_band=self.rig.state.band,
        )
        return {
            "callsign": clean_call,
            "candidates": candidates,
            "allowed_bands": sorted(self.scheduler.get_allowed_bands_set()),
            "psk_spots_count": len(psk_spots),
            "psk_error": "" if psk_res.get("ok") else str(psk_res.get("error") or ""),
        }

    async def start_ale_hunt(
        self,
        *,
        callsign: str,
        lookback_days: int = 14,
        bandwidth: int = 2300,
        mode: str = "smart",
        listen_dwell_sec: int | None = None,
        max_bands: int = 4,
        is_ping: bool = False,
        probe_pathfinder: bool = False,
        restore_start_freq: bool = True,
    ) -> dict[str, Any]:
        norm_mode = str(mode or "smart").strip().lower()
        if norm_mode != "passive_only" and self.config.ptt_disabled:
            raise ValueError("PTT is currently disabled (RX-only). Use Passive Beacon Watch mode or enable PTT.")
        if self.modem.state.link_state == "CONNECTED":
            raise ValueError("Already connected to a station — disconnect before starting ALE.")

        if self.scheduler.ale_active or self._ale_task is not None:
            await self.stop_ale_hunt(restore_freq=False, reason="Superseded by new ALE hunt")

        enriched = await self.get_ale_candidates_enriched(callsign, lookback_days=lookback_days, refresh_psk=False)
        res = self.scheduler.start_ale(
            callsign,
            lookback_days=lookback_days,
            candidates=enriched["candidates"],
            mode=norm_mode,
            bandwidth=bandwidth,
            listen_dwell_sec=listen_dwell_sec,
            max_bands=max_bands,
            is_ping=is_ping,
            probe_pathfinder=probe_pathfinder,
            restore_start_freq=restore_start_freq,
            start_freq_hz=self.rig.state.frequency_hz,
            start_band=self.rig.state.band,
            psk_spots_found=enriched["psk_spots_count"],
        )
        self._ale_skip_event.clear()
        self._ale_signal_event.clear()
        self._ale_signal_payload = None
        self._ale_connect_outcome_event.clear()
        self._ale_connect_outcome = ""

        self.db.add_datastream_entry(
            3,
            self.scheduler.ale_target_callsign,
            f"[ALE START] Hunting {self.scheduler.ale_target_callsign} ({norm_mode}) across "
            f"{', '.join(c['band'] for c in self.scheduler.ale_plan)} "
            f"(PSK spots: {enriched['psk_spots_count']})",
        )
        await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())
        self._ale_task = asyncio.create_task(self._run_ale_hunt_loop())
        res["ale"] = self.scheduler.get_ale_status_dict()
        return res

    async def skip_ale_band(self) -> dict[str, Any]:
        if not self.scheduler.ale_active:
            raise ValueError("No ALE hunt is currently active.")
        self._ale_skip_event.set()
        if self.modem.state.link_state == "CONNECTING" or self._connecting_callsign:
            await self.abort_session()
        return self.scheduler.get_ale_status_dict()

    async def stop_ale_hunt(
        self,
        *,
        restore_freq: bool | None = None,
        reason: str = "Stopped by operator",
    ) -> dict[str, Any]:
        was_active = self.scheduler.ale_active or self._ale_task is not None
        should_restore = self.scheduler.ale_restore_start_freq if restore_freq is None else bool(restore_freq)
        start_freq = self.scheduler.ale_start_freq_hz
        target = self.scheduler.ale_target_callsign

        await self._cancel_ale_task()
        if self.modem.state.link_state == "CONNECTING" or self._connecting_callsign:
            await self.abort_session()

        res = self.scheduler.stop_ale(phase="stopped", message=reason)
        if was_active and should_restore and start_freq > 0 and self.modem.state.link_state == "DISCONNECTED":
            if self.rig.state.frequency_hz != start_freq:
                with suppress(Exception):
                    await self.rig.set_frequency(start_freq)
                    await self.modem.set_bandwidth(500)
        if was_active:
            self.db.add_datastream_entry(3, target or self.config.callsign, f"[ALE STOP] {reason}")
            await self.emit_event("ale_finished", {"outcome": "stopped", "ale": self.scheduler.get_ale_status_dict()})
        res["ale"] = self.scheduler.get_ale_status_dict()
        return res

    async def _ale_tune_band(self, band: str, freq_hz: int) -> None:
        cur_band = str(self.rig.state.band or "").strip().lower()
        target_band = str(band or "").strip().lower() or freq_hz_to_band(freq_hz)
        if target_band and target_band != cur_band:
            await self.rig.initialize_radio_for_varac(target_band=target_band)
            if freq_hz > 0 and self.rig.state.frequency_hz != freq_hz:
                await self.rig.set_frequency(freq_hz)
        elif freq_hz > 0 and self.rig.state.frequency_hz != freq_hz:
            await self.rig.set_frequency(freq_hz)
        await self.modem.set_bandwidth(500)
        self.scheduler.note_band_observed(target_band or self.rig.state.band)

    async def _ale_wait_events(self, events: list[asyncio.Event], timeout: float) -> str:
        """Waits for the first event to trigger or timeout, cleaning up all helper tasks."""
        if timeout <= 0:
            return "timeout"
        clamped_timeout = max(0.05, float(timeout))
        waiters: dict[asyncio.Task[bool], int] = {
            asyncio.create_task(ev.wait()): idx for idx, ev in enumerate(events)
        }
        try:
            done, pending = await asyncio.wait(
                waiters.keys(),
                timeout=clamped_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if pending:
                with suppress(Exception):
                    await asyncio.gather(*pending, return_exceptions=True)
            if not done:
                return "timeout"
            first = next(iter(done))
            return f"ev_{waiters[first]}"
        except BaseException:
            for w in waiters:
                w.cancel()
            with suppress(Exception):
                await asyncio.gather(*waiters.keys(), return_exceptions=True)
            raise

    async def _run_ale_hunt_loop(self) -> None:
        my_task = asyncio.current_task()
        target = self.scheduler.ale_target_callsign
        mode = self.scheduler.ale_mode
        allowed = self.scheduler.get_allowed_bands_set()
        start_freq = self.scheduler.ale_start_freq_hz
        locked_band: str | None = None
        locked_freq_hz: int = 0

        try:
            # --- Phase A: Passive Beacon / Activity Scan ---
            if mode in ("smart", "passive_only"):
                skip_scan = (
                    mode == "smart"
                    and bool(self.scheduler.ale_plan)
                    and bool(self.scheduler.ale_plan[0].get("fresh_local_rf"))
                )
                if not skip_scan:
                    scan_queue = [dict(c) for c in self.scheduler.ale_plan]
                    pass_num = 0
                    while self.scheduler.ale_active and scan_queue:
                        pass_num += 1
                        idx = 0
                        while self.scheduler.ale_active and idx < len(scan_queue):
                            cand = scan_queue[idx]
                            band = str(cand["band"]).lower()
                            freq_hz = int(cand["frequency_hz"])
                            dwell_sec = max(1, int(self.scheduler.ale_listen_dwell_sec or 20))

                            self.scheduler.ale_phase = "scanning"
                            self.scheduler.ale_attempt_index = idx
                            self.scheduler.ale_current_band = band
                            self.scheduler.ale_current_freq_hz = freq_hz
                            self.scheduler.ale_dwell_total_sec = dwell_sec
                            self.scheduler.ale_dwell_until_ts = time.time() + dwell_sec
                            self.scheduler.ale_last_message = (
                                f"Scanning {band} ({freq_hz / 1e6:.6f} MHz) for {target} beacon"
                                + (f" (pass {pass_num})" if mode == "passive_only" and pass_num > 1 else "")
                            )
                            self.scheduler.update_ale_candidate_status(band, "listening", f"Scanning ({dwell_sec}s)")
                            await self._ale_tune_band(band, freq_hz)
                            await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())

                            if self.scheduler.ale_probe_pathfinder and not self.config.ptt_disabled:
                                try:
                                    await self.transmit_pathfinder(target, operator_initiated=False)
                                except Exception as exc:
                                    logger.debug("[ALE] Path Finder probe failed on %s: %s", band, exc)

                            self._ale_skip_event.clear()
                            self._ale_signal_event.clear()
                            self._ale_signal_payload = None

                            deadline = time.time() + dwell_sec
                            max_busy_deadline = deadline + 8.0
                            triggered_signal: dict[str, Any] | None = None
                            was_skipped = False
                            interrupted_incoming = False

                            while self.scheduler.ale_active:
                                now = time.time()
                                if now >= deadline:
                                    if self.modem.state.busy and now < max_busy_deadline:
                                        self.scheduler.ale_dwell_until_ts = min(max_busy_deadline, now + 2.0)
                                    else:
                                        break
                                slice_wait = max(0.05, min(1.0, max(0.05, deadline - now)))
                                self.scheduler.ale_dwell_until_ts = max(now, deadline)
                                res_ev = await self._ale_wait_events(
                                    [self._ale_signal_event, self._ale_skip_event, self._ale_connect_outcome_event],
                                    slice_wait,
                                )
                                if res_ev == "ev_0":
                                    triggered_signal = dict(self._ale_signal_payload or {})
                                    self._ale_signal_event.clear()
                                    break
                                if res_ev == "ev_1":
                                    was_skipped = True
                                    self._ale_skip_event.clear()
                                    break
                                if res_ev == "ev_2":
                                    if self._ale_connect_outcome == "incoming_other":
                                        interrupted_incoming = True
                                        break
                                    if self._ale_connect_outcome == "connected":
                                        self.scheduler.update_ale_candidate_status(band, "connected", "Connected!")
                                        self.scheduler.stop_ale(phase="connected", message=f"ALE connected to {target} on {band}")
                                        await self.emit_event(
                                            "ale_finished",
                                            {"outcome": "connected", "band": band, "ale": self.scheduler.get_ale_status_dict()},
                                        )
                                        return

                            self.scheduler.ale_dwell_until_ts = 0.0
                            if interrupted_incoming:
                                self.scheduler.stop_ale(
                                    phase="stopped",
                                    message="ALE paused — incoming connection from another station",
                                )
                                await self.emit_event(
                                    "ale_finished",
                                    {"outcome": "interrupted_incoming", "ale": self.scheduler.get_ale_status_dict()},
                                )
                                return

                            if triggered_signal:
                                sig_kind = str(triggered_signal.get("kind") or "BEACON")
                                sig_band = str(triggered_signal.get("band") or band).strip().lower() or band
                                try:
                                    sig_snr = int(triggered_signal.get("snr") if triggered_signal.get("snr") is not None else 0)
                                except (TypeError, ValueError):
                                    sig_snr = 0
                                try:
                                    sig_slot = int(triggered_signal.get("slot") if triggered_signal.get("slot") is not None else 0)
                                except (TypeError, ValueError):
                                    sig_slot = 0
                                raw_sig_freq = triggered_signal.get("frequency_hz")
                                try:
                                    sig_freq_fallback = int(raw_sig_freq) if raw_sig_freq is not None else freq_hz
                                except (TypeError, ValueError):
                                    sig_freq_fallback = freq_hz
                                if sig_freq_fallback <= 0:
                                    sig_freq_fallback = freq_hz

                                # Relay Path Finder report pointing to another allowed band -> pivot immediately!
                                if sig_kind == "PATHFINDER_RESP" and not triggered_signal.get("direct") and sig_band != band:
                                    if (not allowed) or (sig_band in allowed):
                                        pf_freq = BAND_CALLING_FREQ_MAP.get(sig_band) or sig_freq_fallback
                                        self.scheduler.update_ale_candidate_status(
                                            band,
                                            "scanned",
                                            f"PF relay pointed to {sig_band}",
                                        )
                                        pivoted = {
                                            "band": sig_band,
                                            "frequency_hz": pf_freq,
                                            "allowed": True,
                                            "status": "pending",
                                            "reason": f"Path Finder relay ({sig_snr:+d} dB)",
                                        }
                                        scan_queue = [c for c in scan_queue if c["band"] != sig_band]
                                        scan_queue.insert(idx + 1, pivoted)
                                        idx += 1
                                        continue

                                step_hz = self.config.sat_slot_step_hz if sig_band in ("2m", "70cm") else self.config.hf_slot_step_hz
                                sig_freq = (
                                    BAND_CALLING_FREQ_MAP.get(sig_band, freq_hz) + (sig_slot * step_hz)
                                    if sig_slot != 0
                                    else sig_freq_fallback
                                )
                                locked_band = sig_band
                                locked_freq_hz = sig_freq
                                detail_txt = f"{sig_kind} heard ({sig_snr:+d} dB)" + (f" Slot {sig_slot:+d}" if sig_slot else "")
                                self.scheduler.update_ale_candidate_status(sig_band, "beacon_heard", detail_txt)
                                self.db.add_datastream_entry(
                                    3,
                                    target,
                                    f"[ALE BEACON LOCK] Heard {target} {detail_txt} on {sig_band} ({sig_freq / 1e6:.6f} MHz)",
                                )
                                if mode == "passive_only":
                                    if sig_freq != self.rig.state.frequency_hz:
                                        await self._ale_tune_band(sig_band, sig_freq)
                                    self.scheduler.stop_ale(
                                        phase="beacon_found",
                                        message=f"Heard {target} {detail_txt} on {sig_band} ({sig_freq / 1e6:.6f} MHz)!",
                                    )
                                    await self.emit_event(
                                        "ale_finished",
                                        {
                                            "outcome": "beacon_found",
                                            "band": sig_band,
                                            "frequency_hz": sig_freq,
                                            "snr": sig_snr,
                                            "slot": sig_slot,
                                            "ale": self.scheduler.get_ale_status_dict(),
                                        },
                                    )
                                    return
                                # Smart mode -> jump immediately to active call on locked band!
                                break

                            self.scheduler.update_ale_candidate_status(
                                band,
                                "skipped" if was_skipped else "scanned",
                                "Skipped" if was_skipped else "No beacon heard",
                            )
                            idx += 1

                        if locked_band or mode != "passive_only":
                            break

            if mode == "passive_only" or not self.scheduler.ale_active:
                return

            # --- Phase B: Sequential Active Multi-Band Calling ---
            call_order = [dict(c) for c in self.scheduler.ale_plan]
            if locked_band:
                existing = [c for c in call_order if str(c["band"]).lower() == locked_band]
                others = [c for c in call_order if str(c["band"]).lower() != locked_band]
                lead = existing[0] if existing else {"band": locked_band, "frequency_hz": locked_freq_hz}
                lead["frequency_hz"] = locked_freq_hz or int(lead["frequency_hz"])
                call_order = [lead, *others]
                self.scheduler.ale_plan = list(call_order)

            for idx, cand in enumerate(call_order):
                if not self.scheduler.ale_active:
                    return
                band = str(cand["band"]).lower()
                freq_hz = int(cand["frequency_hz"])
                self.scheduler.ale_phase = "calling"
                self.scheduler.ale_attempt_index = idx
                self.scheduler.ale_current_band = band
                self.scheduler.ale_current_freq_hz = freq_hz
                self.scheduler.ale_dwell_until_ts = 0.0
                self.scheduler.ale_last_message = (
                    f"Calling {target} on {band} ({freq_hz / 1e6:.6f} MHz) — attempt {idx + 1}/{len(call_order)}"
                )
                self.scheduler.update_ale_candidate_status(band, "calling", f"Calling ({idx + 1}/{len(call_order)})")
                await self._ale_tune_band(band, freq_hz)
                await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())

                # Brief LBT quiet wait before transmitting CONNECT
                lbt_deadline = time.time() + max(0.0, float(self._ale_lbt_wait_sec))
                while self.scheduler.ale_active and self.modem.state.busy and time.time() < lbt_deadline:
                    if await self._ale_wait_events([self._ale_skip_event], 0.25) == "ev_0":
                        break

                if self._ale_skip_event.is_set():
                    self._ale_skip_event.clear()
                    self.scheduler.update_ale_candidate_status(band, "skipped", "Skipped")
                    await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())
                    continue

                self._ale_connect_outcome_event.clear()
                self._ale_connect_outcome = ""
                self._ale_skip_event.clear()
                try:
                    await self.initiate_connect(
                        target,
                        bandwidth=self.scheduler.ale_bandwidth,
                        is_ping=self.scheduler.ale_is_ping,
                        operator_initiated=False,
                    )
                except Exception as exc:
                    self.scheduler.update_ale_candidate_status(band, "no_response", f"Call error: {exc}")
                    await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())
                    continue

                res_ev = await self._ale_wait_events(
                    [self._ale_connect_outcome_event, self._ale_skip_event],
                    max(0.1, float(self._ale_connect_timeout_sec)),
                )
                if res_ev == "ev_0" and self._ale_connect_outcome == "connected":
                    self.scheduler.update_ale_candidate_status(band, "connected", "Connected!")
                    self.scheduler.stop_ale(
                        phase="connected",
                        message=f"ALE connected to {target} on {band} ({freq_hz / 1e6:.6f} MHz)!",
                    )
                    self.db.add_datastream_entry(
                        3,
                        target,
                        f"[ALE CONNECTED] Established link with {target} on {band} ({freq_hz / 1e6:.6f} MHz)",
                    )
                    await self.emit_event(
                        "ale_finished",
                        {"outcome": "connected", "band": band, "frequency_hz": freq_hz, "ale": self.scheduler.get_ale_status_dict()},
                    )
                    return

                if res_ev == "ev_0" and self._ale_connect_outcome == "incoming_other":
                    self.scheduler.stop_ale(phase="stopped", message="ALE paused — incoming connection from another station")
                    await self.emit_event(
                        "ale_finished",
                        {"outcome": "interrupted_incoming", "ale": self.scheduler.get_ale_status_dict()},
                    )
                    return

                was_skipped = res_ev == "ev_1"
                if was_skipped:
                    self._ale_skip_event.clear()
                if self.modem.state.link_state == "CONNECTING" or self._connecting_callsign:
                    await self.abort_session()
                self.scheduler.update_ale_candidate_status(
                    band,
                    "skipped" if was_skipped else "no_response",
                    "Skipped" if was_skipped else ("No response" if res_ev == "ev_0" else "Timed out"),
                )
                await self.emit_event("ale_update", self.scheduler.get_ale_status_dict())

                if idx + 1 < len(call_order) and self.scheduler.ale_active:
                    await self._ale_wait_events([self._ale_skip_event], max(0.0, float(self._ale_cooldown_between_calls_sec)))
                    self._ale_skip_event.clear()

            # Exhausted all candidates
            msg = f"No response from {target} across {len(call_order)} band(s) ({', '.join(c['band'] for c in call_order)})"
            self.scheduler.stop_ale(phase="exhausted", message=msg)
            if self.scheduler.ale_restore_start_freq and start_freq > 0 and self.modem.state.link_state == "DISCONNECTED":
                if self.rig.state.frequency_hz != start_freq:
                    with suppress(Exception):
                        await self.rig.set_frequency(start_freq)
                        await self.modem.set_bandwidth(500)
            self.db.add_datastream_entry(3, target, f"[ALE EXHAUSTED] {msg}")
            await self.emit_event("ale_finished", {"outcome": "exhausted", "ale": self.scheduler.get_ale_status_dict()})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("[ALE] Hunt loop failed unexpectedly: %s", exc)
            self.scheduler.stop_ale(phase="stopped", message=f"ALE error: {exc}")
            await self.emit_event("ale_finished", {"outcome": "error", "error": str(exc), "ale": self.scheduler.get_ale_status_dict()})
        finally:
            if self._ale_task is my_task:
                self._ale_task = None

    # --- Subsystem 8: Alert Center (@tags & watched callsigns) ---
    def _check_alert_tags(self, source_id: int, from_call: str, to_call: str, text: str) -> None:
        combined = f"{from_call} {to_call} {text}".upper()
        for tag in self.config.alert_tags:
            t_up = tag.strip().upper()
            if t_up and t_up in combined:
                self.db.add_alert(
                    source_id=source_id,
                    from_callsign=from_call,
                    to_callsign=to_call,
                    band=self.rig.state.band,
                    frequency=self.rig.state.frequency_hz,
                    snr=self.modem.state.his_snr_last,
                    matched_tag=tag,
                    message=text,
                )

    # --- Subsystem 13: HamPlay Mini-Games ---
    async def perform_game_action(self, action: str, game_type: str = "TTT", move: str = "") -> dict[str, Any]:
        self._require_live_connected("sending a HamPlay game action")
        if self.rig.state.on_calling_freq and action == "invite":
            raise ValueError("HamPlay games are not permitted on the Calling Frequency (CF). Please QSY first.")
        act = action.lower()
        if act == "invite":
            size = 42 if game_type == "C4" else 9
            self.game_state = {"active": False, "game_type": game_type, "board": [""] * size, "my_turn": True, "status": "INVITING"}
            await self.enqueue_wire_payload(f"<P:{game_type}>")
        elif act == "accept":
            size = 42 if self.game_state["game_type"] == "C4" else 9
            self.game_state["board"] = [""] * size
            self.game_state["active"] = True
            self.game_state["my_turn"] = False
            self.game_state["status"] = "PLAYING"
            await self.enqueue_wire_payload("<PR>")
        elif act == "reject":
            self.game_state["active"] = False
            self.game_state["status"] = "IDLE"
            await self.enqueue_wire_payload("<PJ>")
        elif act == "move":
            self._apply_game_move(move, symbol="X")
            self.game_state["my_turn"] = False
            await self.enqueue_wire_payload(f"<PM:{move}>")
        elif act == "rematch":
            size = 42 if self.game_state["game_type"] == "C4" else 9
            self.game_state["board"] = [""] * size
            self.game_state["status"] = "PLAYING"
            await self.enqueue_wire_payload("<PE>")
        elif act == "abort":
            self.game_state["active"] = False
            self.game_state["status"] = "IDLE"
            await self.enqueue_wire_payload("<PA>")
        return dict(self.game_state)

    def _apply_game_move(self, move: str, symbol: str = "X") -> None:
        if not move.isdigit():
            return
        idx = int(move)
        board = self.game_state["board"]
        if 0 <= idx < len(board) and not board[idx]:
            board[idx] = symbol

    # --- File Send Wrapper ---
    async def initiate_file_send(
        self,
        filename: str,
        content_base64: str,
        offset: int = 0,
        is_inline_image: bool = False,
    ) -> dict[str, Any]:
        self._require_live_connected("sending a file")
        self._note_operator_takeover("file send")
        raw = base64.b64decode(content_base64)
        hdr, item = await asyncio.to_thread(
            self.files.prepare_outbound_file,
            filename,
            raw,
            on_calling_freq=self.rig.state.on_calling_freq,
            offset=offset,
            is_inline_image=is_inline_image,
        )
        await self._flush_deferred_awq_handshake()
        await self.enqueue_wire_payload(hdr)
        payload = {
            "filename": item.filename,
            "size": item.size,
            "offset": item.offset,
            "status": item.status,
            "wire_header": hdr,
            "is_inline_image": item.is_inline_image,
        }
        await self.emit_event("file_tx_offered", payload)
        return payload

    def get_full_status(self) -> dict[str, Any]:
        self.sync_shared_station_parameters(force=False)
        now = time.time()
        cq_wait_rem = max(0, int(self.cq_slot_wait_until - now)) if self.cq_slot_wait_until > now else 0
        cf_warn_rem = max(0, int(self.cf_qso_warn_until - now)) if self.cf_qso_warn_until > now else 0
        beacon_interval_sec = (
            max(60.0, float(self.config.beacon_interval_min) * 60.0)
            if int(self.config.beacon_interval_min or 0) > 0
            else 0.0
        )
        if self.config.beacon_enabled and not self.config.ptt_disabled and beacon_interval_sec > 0:
            next_beacon_in_sec = max(0, int(round((self._last_beacon_ts + beacon_interval_sec) - now)))
        else:
            next_beacon_in_sec = 0
        return {
            "station": {
                "callsign": self.config.callsign,
                "full_callsign": self.config.full_callsign,
                "locator": self.config.locator,
                "name": self.config.name,
                "qth": self.config.qth,
                "ui_mode": self.config.ui_mode,
                "datastream_view": self.config.datastream_view,
                "away_enabled": self.config.away_enabled,
                "away_auto_qsy": self.config.away_auto_qsy,
                "auto_accept_qsy": self.config.auto_accept_qsy,
                "auto_away_enabled": self.config.auto_away_enabled,
                "auto_away_timeout_sec": self.config.auto_away_timeout_sec,
                "away_mode_source": self._away_mode_source,
                "idle_seconds": max(0, int(now - self._last_ui_activity_ts)),
                "previous_chats_preload_count": self.config.previous_chats_preload_count,
                "datastream_ttl_days": self.config.datastream_ttl_days,
                "cqframe_ttl_days": self.config.cqframe_ttl_days,
                "ptt_disabled": self.config.ptt_disabled,
                "beacon_enabled": self.config.beacon_enabled,
                "beacon_interval_min": self.config.beacon_interval_min,
                "last_beacon_tx_ts": self._last_beacon_tx_ts,
                "next_beacon_in_sec": next_beacon_in_sec,
                "bbs_enabled": self.config.bbs_enabled,
                "vmail_auto_deliver_enabled": self.config.vmail_auto_deliver_enabled,
                "vmail_auto_pickup_enabled": self.config.vmail_auto_pickup_enabled,
                "vmail_auto_park_enabled": self.config.vmail_auto_park_enabled,
                "vmail_auto_watch_minutes": self.config.vmail_auto_watch_minutes,
                "vmail_auto_watch_follow_spots": self.config.vmail_auto_watch_follow_spots,
                "vmail_auto_deliver_email_gw": self.config.vmail_auto_deliver_email_gw,
                "email_gateway_enabled": self.config.email_gateway_enabled,
                "ai_gateway_enabled": self.config.ai_gateway_enabled,
                "ai_model_name": self.config.ai_model_name,
                "grid_buster_log_enabled": self.config.grid_buster_log_enabled,
                "grid_buster_auto_log_on_disconnect": self.config.grid_buster_auto_log_on_disconnect,
                "grid_buster_interlock_enabled": self.config.grid_buster_interlock_enabled,
                "grid_buster_interlock_fail_closed": self.config.grid_buster_interlock_fail_closed,
                "grid_buster_interlock_lease_ttl_sec": self.config.grid_buster_interlock_lease_ttl_sec,
                "carto_api_key": self.config.carto_api_key,
                "tls_enabled": self.config.tls_enabled,
                "tls_certfile": self.config.tls_certfile,
                "tls_keyfile": self.config.tls_keyfile,
                "canned_messages": self.config.canned_messages,
                "gestures": self.config.gestures,
            },
            "tls": {
                "active": bool(ACTIVE_TLS_STATE["active"]),
                "active_certfile": ACTIVE_TLS_STATE["certfile"],
                "active_keyfile": ACTIVE_TLS_STATE["keyfile"],
                "error": ACTIVE_TLS_STATE["error"],
                "configured_enabled": self.config.tls_enabled,
                "configured_certfile": self.config.tls_certfile,
                "configured_keyfile": self.config.tls_keyfile,
                "restart_required": is_tls_restart_required(
                    self.config.tls_enabled,
                    self.config.tls_certfile,
                    self.config.tls_keyfile,
                ),
            },
            "database": {
                **self.db.db_config.public_dict(),
                "active_backend": self.db.dialect,
                "active_prefix": self.db.table_prefix,
                "shared_tables": sorted(self.db.shared_tables),
                "sqlite_path": self.db.db_path,
                "migration_in_progress": self._db_migration_in_progress,
            },
            "s3": self.object_store.status_dict(),
            "rig": self.rig.get_status_dict(),
            "modem": self.modem.get_status_dict(),
            "interlock": self.get_interlock_status_dict(),
            "session": {
                "qso_guid": self.current_qso_guid,
                "partner": self.partner_profile,
                "partner_is_typing": self.partner_is_typing,
                "partner_selecting_file": self.partner_selecting_file,
                "my_snr_report": self.my_snr_report,
                "verbose_snr_active": self.verbose_snr_active,
                "verbose_snr_pending_invite": self.verbose_snr_pending_invite,
                "pending_qsy_offer_hz": self.pending_qsy_offer_hz,
                "pending_qsy_offer_direction": self.pending_qsy_offer_direction,
                "qsy_state": dict(self.qsy_state),
                "awaiting_remote_greeting": bool(
                    self.outgoing_connection
                    and not self.outgoing_ping
                    and not self.outgoing_handshake_sent
                    and not self._deferred_awq_handshake
                    and self.modem.state.link_state == "CONNECTED"
                ),
                "cq_slot_wait_remaining_sec": cq_wait_rem,
                "cf_qso_warning_remaining_sec": cf_warn_rem,
            },
            "vmail_counts": self.vmail.get_folder_counts(),
            "vmail_auto": self.vmail_auto.get_status_dict(),
            "chat_counts": self.db.get_unread_chat_summary(),
            "queue": self.get_queue_status(),
            "scheduler": self.scheduler.get_status_dict(),
            "game": dict(self.game_state),
        }
