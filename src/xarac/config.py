"""Configuration management for XarAC."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_AI_MODEL_NAME = "qwen3.5:0.8b"
DEFAULT_CARTO_SECRET_DIRS: tuple[str, ...] = (
    "/run/secrets/map",
    "/run/secrets/carto",
    "/run/secrets/db",
    "/run/secrets",
)


def read_carto_api_key_from_env_or_files(
    *,
    secret_dirs: tuple[str, ...] = DEFAULT_CARTO_SECRET_DIRS,
) -> str:
    """Loads `CARTO_API_KEY` from env, explicit `CARTO_API_KEY_FILE`, or mounted Kubernetes secret files."""
    env_val = os.environ.get("CARTO_API_KEY", "").strip()
    if env_val:
        return env_val
    explicit_file = os.environ.get("CARTO_API_KEY_FILE", "").strip()
    if explicit_file:
        try:
            candidate = Path(explicit_file)
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except OSError as exc:
            logger.warning("Failed reading CARTO basemap configuration file '%s': %s", explicit_file, exc)
    for directory in secret_dirs:
        candidate = Path(directory) / "CARTO_API_KEY"
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except OSError:
            continue
    return ""

# Declarative infrastructure fields that K8s ConfigMaps may pin over persisted MySQL `parameter` rows
# when `XARAC_RUNTIME_ENV_OVERRIDE=true` is set, while preserving all operator/station preferences in DB.
RUNTIME_ENV_OVERRIDE_MAP: dict[str, str] = {
    "data_dir": "XARAC_DATA_DIR",
    "xara_host": "XARA_HOST",
    "xara_control_port": "XARA_CONTROL_PORT",
    "xara_data_port": "XARA_DATA_PORT",
    "xara_kiss_port": "XARA_KISS_PORT",
    "rigctld_host": "RIGCTLD_HOST",
    "rigctld_port": "RIGCTLD_PORT",
    "tls_enabled": "XARAC_TLS_ENABLED",
    "tls_certfile": "XARAC_TLS_CERTFILE",
    "tls_keyfile": "XARAC_TLS_KEYFILE",
    "grid_buster_url": "GRID_BUSTER_URL",
    "grid_buster_radio_port": "GRID_BUSTER_RADIO_PORT",
    "ai_gateway_url": "AI_GATEWAY_URL",
    "smtp_host": "SMTP_HOST",
    "smtp_port": "SMTP_PORT",
}


def is_runtime_env_override_enabled() -> bool:
    """Returns True when declarative runtime env overrides (e.g. Kubernetes ConfigMaps) are active."""
    return os.environ.get("XARAC_RUNTIME_ENV_OVERRIDE", "false").strip().lower() in ("true", "1", "yes", "on")


DEFAULT_BAND_CALLING_FREQS: list[dict[str, Any]] = [
    {"band": "160m", "calling_freq_hz": 1847000, "lower_limit_hz": 1800000, "upper_limit_hz": 2000000, "default_mode": "PKTUSB"},
    {"band": "80m", "calling_freq_hz": 3595000, "lower_limit_hz": 3500000, "upper_limit_hz": 4000000, "default_mode": "PKTUSB"},
    {"band": "60m", "calling_freq_hz": 5354000, "lower_limit_hz": 5330000, "upper_limit_hz": 5406000, "default_mode": "PKTUSB"},
    {"band": "40m", "calling_freq_hz": 7105000, "lower_limit_hz": 7000000, "upper_limit_hz": 7300000, "default_mode": "PKTUSB"},
    {"band": "30m", "calling_freq_hz": 10133000, "lower_limit_hz": 10100000, "upper_limit_hz": 10150000, "default_mode": "PKTUSB"},
    {"band": "20m", "calling_freq_hz": 14105000, "lower_limit_hz": 14000000, "upper_limit_hz": 14350000, "default_mode": "PKTUSB"},
    {"band": "17m", "calling_freq_hz": 18107000, "lower_limit_hz": 18068000, "upper_limit_hz": 18168000, "default_mode": "PKTUSB"},
    {"band": "15m", "calling_freq_hz": 21105000, "lower_limit_hz": 21000000, "upper_limit_hz": 21450000, "default_mode": "PKTUSB"},
    {"band": "12m", "calling_freq_hz": 24927000, "lower_limit_hz": 24890000, "upper_limit_hz": 24990000, "default_mode": "PKTUSB"},
    {"band": "10m", "calling_freq_hz": 28105000, "lower_limit_hz": 28000000, "upper_limit_hz": 29700000, "default_mode": "PKTUSB"},
    {"band": "6m", "calling_freq_hz": 50305000, "lower_limit_hz": 50000000, "upper_limit_hz": 54000000, "default_mode": "PKTUSB"},
    {"band": "2m", "calling_freq_hz": 145575000, "lower_limit_hz": 144000000, "upper_limit_hz": 148000000, "default_mode": "PKTFM"},
]

DEFAULT_CANNED_MESSAGES: list[dict[str, str]] = [
    {"key": "F1", "title": "Station Info", "text": "Name: <NAME>, QTH: <QTH>, Grid: <LOC>, Rig: <RIG> (<PWR>) into <ANT>"},
    {"key": "F2", "title": "Signal Report", "text": "Hi <HNAME> (<HCALL>), thank you for the QSO! Your signal is <SNR> here in <QTH> (<LOC>)."},
    {"key": "F3", "title": "Icebreaker", "text": "About me: <ICE>. Local time here is <MYDT> (<UTCT> UTC)."},
    {"key": "F4", "title": "Freq Schedule", "text": "My daily XarAC schedule: <FS>"},
    {"key": "F5", "title": "73 & Disconnect", "text": "73 <HNAME> de <CALL>, great copy and hope to catch you again soon! <DISC>"},
]

DEFAULT_GESTURES: list[dict[str, str]] = [
    {"id": "1", "emoji": "👍", "label": "Thumbs Up"},
    {"id": "2", "emoji": "❤️", "label": "Love / 88"},
    {"id": "3", "emoji": "🔥", "label": "Strong Signal"},
    {"id": "4", "emoji": "😂", "label": "Laugh"},
    {"id": "5", "emoji": "🎉", "label": "Congrats"},
    {"id": "6", "emoji": "📡", "label": "73 / Good DX"},
]


@dataclass
class StationConfig:
    callsign: str = field(default_factory=lambda: os.environ.get("XARAC_CALLSIGN", "N0CALL"))
    full_callsign: str = field(default_factory=lambda: os.environ.get("XARAC_FULL_CALLSIGN", "N0CALL"))
    locator: str = field(default_factory=lambda: os.environ.get("XARAC_LOCATOR", "FN31pr"))
    name: str = field(default_factory=lambda: os.environ.get("XARAC_NAME", "Operator"))
    qth: str = field(default_factory=lambda: os.environ.get("XARAC_QTH", "Linux Shack"))
    email: str = field(default_factory=lambda: os.environ.get("XARAC_EMAIL", "op@example.org"))
    rig: str = field(default_factory=lambda: os.environ.get("XARAC_RIG", "IC-7300"))
    power: str = field(default_factory=lambda: os.environ.get("XARAC_POWER", "50W"))
    antenna: str = field(default_factory=lambda: os.environ.get("XARAC_ANTENNA", "Dipole"))
    age: str = field(default_factory=lambda: os.environ.get("XARAC_AGE", ""))
    profession: str = field(default_factory=lambda: os.environ.get("XARAC_PROFESSION", "Engineering"))
    hobbies: str = field(default_factory=lambda: os.environ.get("XARAC_HOBBIES", "Amateur Radio, Linux"))

    # UI & Session settings
    ui_mode: str = "Advanced"  # Simple | Advanced | EmComm
    datastream_view: str = "Tabular"  # Tabular | Classic
    zero_slash: bool = False
    away_enabled: bool = False
    away_auto_qsy: bool = True  # Advertise <AWQ> and follow incoming QSY immediately when Away
    auto_accept_qsy: bool = True
    auto_away_enabled: bool = True
    auto_away_timeout_sec: int = 120
    away_message: str = "Currently away from the keyboard - feel free to leave a VMail!"
    welcome_message: str = "Welcome <HNAME> (<HCALL>) to XarAC on Linux de <CALL> (<LOC>)"
    send_welcome_on_connect: bool = True
    delay_welcome_until_qsy: bool = False
    send_welcome_when_away: bool = True
    previous_chats_preload_count: int = 10
    datastream_ttl_days: int = 14
    cqframe_ttl_days: int = 30
    vmail_job_ttl_days: int = 30
    call_id_interval_min: int = 10
    ptt_disabled: bool = False
    ignore_dcd: bool = False
    auto_respond_pathfinder: bool = False

    # xara Modem settings
    xara_host: str = field(default_factory=lambda: os.environ.get("XARA_HOST", "127.0.0.1"))
    xara_control_port: int = field(default_factory=lambda: int(os.environ.get("XARA_CONTROL_PORT", "8300")))
    xara_data_port: int = field(default_factory=lambda: int(os.environ.get("XARA_DATA_PORT", "8301")))
    xara_kiss_port: int = field(default_factory=lambda: int(os.environ.get("XARA_KISS_PORT", "8100")))
    xara_monitor_host: str = ""
    xara_monitor_port: int = 8350

    # Hamlib rigctld settings & 7-step startup conditioning profile
    rigctld_host: str = field(default_factory=lambda: os.environ.get("RIGCTLD_HOST", "127.0.0.1"))
    rigctld_port: int = field(default_factory=lambda: int(os.environ.get("RIGCTLD_PORT", "4532")))
    rigctld_init_on_startup: bool = field(
        default_factory=lambda: os.environ.get("RIGCTLD_INIT_ON_STARTUP", "true").lower() == "true"
    )
    rigctld_target_vfo: str = "VFOA"
    rigctld_disable_split: bool = True
    rigctld_default_mode: str = field(default_factory=lambda: os.environ.get("RIGCTLD_DEFAULT_MODE", "PKTUSB"))
    rigctld_default_passband_hz: int = field(
        default_factory=lambda: int(os.environ.get("RIGCTLD_DEFAULT_PASSBAND_HZ", "3000"))
    )
    rigctld_default_cf_hz: int = field(
        default_factory=lambda: int(os.environ.get("RIGCTLD_DEFAULT_CF_HZ", "14105000"))
    )
    rigctld_tune_default_cf_on_startup: bool = True
    rigctld_target_rfpower: float = 0.50
    rigctld_open_squelch: bool = True
    rigctld_disable_nb_nr: bool = True
    rigctld_auto_fix_drift_before_tx: bool = True
    rigctld_ptt_enabled: bool = field(
        default_factory=lambda: os.environ.get("RIGCTLD_PTT_ENABLED", "false").lower() == "true"
    )

    # Slot, QSY & Beacon settings
    hf_slot_step_hz: int = 750
    sat_slot_step_hz: int = 2550
    cq_slot_wait_seconds: int = 90
    cf_qso_warning_seconds: int = 120
    allowed_qsy_range_hz: int = 15000
    auto_return_cf_on_disconnect: bool = True
    beacon_enabled: bool = True
    beacon_interval_min: int = 15

    # Auto-Band & Frequency Scheduler (default OFF for hardware/amp safety)
    auto_band_enabled: bool = False
    auto_band_allowed: list[str] = field(default_factory=lambda: ["20m", "15m", "10m"])
    auto_band_cooldown_sec: int = 120
    auto_band_psk_poll_sec: int = 60
    schedule_entries: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"utc_time": "14:00", "band": "20m", "frequency_hz": 14105000, "mode": "PKTUSB", "send_beacon": True},
            {"utc_time": "02:00", "band": "40m", "frequency_hz": 7105000, "mode": "PKTUSB", "send_beacon": True},
        ]
    )
    scanner_frequencies_hz: list[int] = field(default_factory=lambda: [14105000, 21105000, 28105000])

    # File Transfer, BBS & Gateways
    data_dir: str = field(
        default_factory=lambda: os.environ.get("XARAC_DATA_DIR", os.path.join(tempfile.gettempdir(), "xarac-data"))
    )
    incoming_file_size_limit: int = 50000
    compress_files_before_send: bool = True
    bbs_enabled: bool = True
    vmail_parking_enabled: bool = True

    # Hands-Off Two-Way VMail Automation & Respectful RF Pacing
    vmail_auto_deliver_enabled: bool = True
    vmail_auto_pickup_enabled: bool = True
    vmail_auto_park_enabled: bool = True
    vmail_auto_watch_minutes: int = 120
    vmail_auto_watch_follow_spots: bool = True
    vmail_auto_deliver_email_gw: bool = True
    vmail_auto_pickup_cooldown_sec: int = 900
    vmail_auto_pickup_idle_disconnect_sec: int = 15
    vmail_auto_min_tx_interval_sec: int = 60
    vmail_auto_max_tx_per_hour: int = 8
    vmail_auto_pf_cooldown_sec: int = 1800
    vmail_auto_max_direct_attempts: int = 3
    vmail_auto_max_relay_attempts: int = 3
    email_gateway_enabled: bool = field(
        default_factory=lambda: os.environ.get("EMAIL_GATEWAY_ENABLED", "false").lower() == "true"
    )
    smtp_host: str = field(default_factory=lambda: os.environ.get("SMTP_HOST", "localhost"))
    smtp_port: int = field(default_factory=lambda: int(os.environ.get("SMTP_PORT", "25")))
    smtp_from: str = field(default_factory=lambda: os.environ.get("SMTP_FROM", ""))
    smtp_use_tls: bool = field(
        default_factory=lambda: os.environ.get("SMTP_USE_TLS", "false").lower() == "true"
    )
    ai_gateway_enabled: bool = field(
        default_factory=lambda: os.environ.get("AI_GATEWAY_ENABLED", "false").lower() == "true"
    )
    ai_gateway_url: str = field(
        default_factory=lambda: os.environ.get("AI_GATEWAY_URL", "http://localhost:11434")
    )
    ai_model_name: str = field(
        default_factory=lambda: os.environ.get("AI_MODEL_NAME", DEFAULT_AI_MODEL_NAME)
    )
    ai_max_response_chars: int = field(
        default_factory=lambda: int(os.environ.get("AI_MAX_RESPONSE_CHARS", "380"))
    )
    ai_gateway_verify_ssl: bool = field(
        default_factory=lambda: os.environ.get("AI_GATEWAY_VERIFY_SSL", "true").lower() == "true"
    )
    cluster_enabled: bool = False
    cluster_instance_name: str = "RIG-1"

    # Privacy & Peeking permissions
    allow_last_heard_peeking: bool = True
    allow_schedule_peeking: bool = True
    allow_vmail_peeking: bool = True
    allow_emcomm_peeking: bool = True
    allow_info_inquire: bool = True

    # Grid Buster Integration (TX Interlock, Wavelog QSO Logging & PSKReporter VarAC Spots)
    grid_buster_url: str = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_URL", "http://localhost:3000")
    )
    grid_buster_radio_port: int = field(
        default_factory=lambda: int(os.environ.get("GRID_BUSTER_RADIO_PORT", "2238"))
    )
    grid_buster_log_enabled: bool = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_LOG_ENABLED", "true").lower() == "true"
    )
    grid_buster_auto_log_on_disconnect: bool = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_AUTO_LOG_ON_DISCONNECT", "false").lower() == "true"
    )
    grid_buster_verify_ssl: bool = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_VERIFY_SSL", "false").lower() == "true"
    )
    grid_buster_interlock_enabled: bool = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_INTERLOCK_ENABLED", "false").lower() == "true"
    )
    grid_buster_interlock_fail_closed: bool = field(
        default_factory=lambda: os.environ.get("GRID_BUSTER_INTERLOCK_FAIL_CLOSED", "false").lower() == "true"
    )
    grid_buster_interlock_lease_ttl_sec: int = field(
        default_factory=lambda: int(os.environ.get("GRID_BUSTER_INTERLOCK_LEASE_TTL_SEC", "60"))
    )
    carto_api_key: str = field(default_factory=read_carto_api_key_from_env_or_files)
    tls_enabled: bool = field(
        default_factory=lambda: os.environ.get("XARAC_TLS_ENABLED", "false").lower() == "true"
    )
    tls_certfile: str = field(
        default_factory=lambda: os.environ.get("XARAC_TLS_CERTFILE", "").strip()
    )
    tls_keyfile: str = field(
        default_factory=lambda: os.environ.get("XARAC_TLS_KEYFILE", "").strip()
    )
    gps_locator: str = ""

    # Canned messages, gestures & alert tags
    canned_messages: list[dict[str, str]] = field(default_factory=lambda: list(DEFAULT_CANNED_MESSAGES))
    gestures: list[dict[str, str]] = field(default_factory=lambda: list(DEFAULT_GESTURES))
    alert_tags: list[str] = field(default_factory=lambda: ["@EMCOMM", "@ARES", "@NET"])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def apply_runtime_env_overrides(self, *, carto_fallback: str | None = None) -> list[str]:
        """Re-applies explicitly set infrastructure env vars when `XARAC_RUNTIME_ENV_OVERRIDE=true`."""
        if not is_runtime_env_override_enabled():
            return []
        overrides: dict[str, Any] = {}
        for attr_name, env_name in RUNTIME_ENV_OVERRIDE_MAP.items():
            if env_name in os.environ:
                overrides[attr_name] = os.environ[env_name]
        if not self.carto_api_key.strip():
            fallback_carto = (
                carto_fallback.strip()
                if carto_fallback is not None
                else read_carto_api_key_from_env_or_files()
            )
            if fallback_carto:
                overrides["carto_api_key"] = fallback_carto
        if not overrides:
            return []
        self.update_from_dict(overrides)
        return sorted(overrides.keys())

    def update_from_dict(self, updates: dict[str, Any]) -> list[str]:
        """Updates config fields with type coercion and returns any coercion error messages."""
        errors: list[str] = []
        for key, value in updates.items():
            if not hasattr(self, key) or value is None:
                continue
            current = getattr(self, key)
            try:
                if isinstance(current, bool):
                    if isinstance(value, bool):
                        coerced: Any = value
                    elif isinstance(value, str):
                        coerced = value.strip().lower() in ("true", "1", "yes", "on")
                    else:
                        coerced = bool(value)
                elif isinstance(current, int):
                    coerced = int(float(value))
                    if key.endswith("_port") and not (1 <= coerced <= 65535):
                        raise ValueError(f"Port {coerced} must be between 1 and 65535")
                    if key == "auto_away_timeout_sec" and coerced < 1:
                        raise ValueError("auto_away_timeout_sec must be at least 1 second")
                    if key == "beacon_interval_min" and not (1 <= coerced <= 1440):
                        raise ValueError("beacon_interval_min must be between 1 and 1440 minutes")
                    if key in ("datastream_ttl_days", "cqframe_ttl_days", "vmail_job_ttl_days") and coerced < 0:
                        raise ValueError(f"{key} must be 0 or greater")
                    if key == "vmail_auto_watch_minutes" and not (5 <= coerced <= 1440):
                        raise ValueError("vmail_auto_watch_minutes must be between 5 and 1440")
                    if key == "vmail_auto_pickup_cooldown_sec" and not (60 <= coerced <= 7200):
                        raise ValueError("vmail_auto_pickup_cooldown_sec must be between 60 and 7200")
                    if key == "vmail_auto_pickup_idle_disconnect_sec" and not (5 <= coerced <= 60):
                        raise ValueError("vmail_auto_pickup_idle_disconnect_sec must be between 5 and 60")
                    if key == "vmail_auto_min_tx_interval_sec" and not (15 <= coerced <= 600):
                        raise ValueError("vmail_auto_min_tx_interval_sec must be between 15 and 600")
                    if key == "vmail_auto_max_tx_per_hour" and not (1 <= coerced <= 30):
                        raise ValueError("vmail_auto_max_tx_per_hour must be between 1 and 30")
                    if key == "vmail_auto_pf_cooldown_sec" and not (300 <= coerced <= 7200):
                        raise ValueError("vmail_auto_pf_cooldown_sec must be between 300 and 7200")
                    if key == "vmail_auto_max_direct_attempts" and not (1 <= coerced <= 6):
                        raise ValueError("vmail_auto_max_direct_attempts must be between 1 and 6")
                    if key == "vmail_auto_max_relay_attempts" and not (1 <= coerced <= 5):
                        raise ValueError("vmail_auto_max_relay_attempts must be between 1 and 5")
                    if key == "grid_buster_interlock_lease_ttl_sec" and not (15 <= coerced <= 300):
                        raise ValueError("grid_buster_interlock_lease_ttl_sec must be between 15 and 300 seconds")
                elif isinstance(current, float):
                    coerced = float(value)
                    if key == "rigctld_target_rfpower" and not (0.0 <= coerced <= 1.0):
                        raise ValueError(f"RF power {coerced} must be between 0.0 and 1.0")
                elif isinstance(current, list):
                    if isinstance(value, list):
                        coerced = value
                    elif isinstance(value, str):
                        s = value.strip()
                        if s.startswith("["):
                            coerced = json.loads(s)
                        else:
                            coerced = [item.strip() for item in s.split(",") if item.strip()]
                    else:
                        coerced = list(value)
                elif isinstance(current, str):
                    coerced = (
                        str(value).strip()
                        if key in ("carto_api_key", "tls_certfile", "tls_keyfile")
                        else str(value)
                    )
                else:
                    coerced = value
                setattr(self, key, coerced)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                msg = f"Failed to coerce '{key}' ({value!r}) to {type(current).__name__}: {exc}"
                logger.warning(msg)
                errors.append(msg)
        return errors
