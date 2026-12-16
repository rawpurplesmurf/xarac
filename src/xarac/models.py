"""Pydantic models for the XarAC REST API and WebSocket events."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


class ConnectRequest(BaseModel):
    callsign: str = Field(..., min_length=2, max_length=24)
    via: str = ""
    bandwidth: int = 2300
    is_ping: bool = False


class ChatSendRequest(BaseModel):
    text: str = Field(..., min_length=1)
    reply_on_chat_id: str | None = None


class ChatReactionRequest(BaseModel):
    chat_id: str
    reaction_id: str


class TranslateRequest(BaseModel):
    text: str
    target_lang: str = "en"


class FileSendRequest(BaseModel):
    filename: str
    content_base64: str
    offset: int = 0
    is_inline_image: bool = False


class FileSizeGateResponse(BaseModel):
    accept: bool


class ImageShrinkPreviewRequest(BaseModel):
    filename: str = "image.jpg"
    content_base64: str
    max_width: int = 320
    max_height: int = 240
    quality: int = 60


class BbsGetRequest(BaseModel):
    filename: str


class BbsUploadRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1)
    overwrite: bool = True


class InquireRequest(BaseModel):
    inquiry_type: str
    target_callsign: str = ""


class VerboseSnrResponse(BaseModel):
    accept: bool


class VfoTuneRequest(BaseModel):
    frequency_hz: int | None = None
    band: str | None = None
    slot: int | None = None
    mode: str | None = None
    passband_hz: int | None = None


class SlotSnifferRequest(BaseModel):
    active: bool
    target_freq_hz: int | None = None
    slot: int | None = None


class QsyRequestModel(BaseModel):
    target_freq_hz: int | None = None
    slot: int | None = None
    direction: str = "freq"  # up | down | freq | slot


class QsyResponseModel(BaseModel):
    accept: bool


class SchedulerUpdateRequest(BaseModel):
    schedule_entries: list[dict[str, Any]] = Field(default_factory=list)
    scanner_frequencies_hz: list[int] = Field(default_factory=list)
    scan_interval_sec: int = 15
    busy_hold_sec: int = 30
    send_beacon_on_step: bool = False
    auto_band_allowed: list[str] | None = None
    auto_band_cooldown_sec: int | None = None


class ScannerControlRequest(BaseModel):
    active: bool


class AleStartRequest(BaseModel):
    callsign: str = Field(..., min_length=2, max_length=24)
    lookback_days: int = Field(default=14, ge=1, le=365)
    bandwidth: int = 2300
    mode: str = "smart"  # smart | call_direct | passive_only
    listen_dwell_sec: int | None = Field(default=None, ge=5, le=300)
    max_bands: int = Field(default=4, ge=1, le=12)
    is_ping: bool = False
    probe_pathfinder: bool = False
    restore_start_freq: bool = True


class KissCqRequest(BaseModel):
    cq_type: str = "CQ"  # CQ | CQ EMCOMM | CQ CONTEST | CQ PLAY
    bandwidth: int = 2300
    slot: int = 0
    auto_select_slot: bool = False
    free_text: str = ""


class KissBroadcastRequest(BaseModel):
    to_callsign: str = "ALL"
    via_callsign: str = ""
    message: str


class VMailComposeRequest(BaseModel):
    to_callsign: str = ""
    via_callsign: str = ""
    recipient_email: str = ""
    subject: str = "(No Subject)"
    msg: str
    folder_id: int = 3  # 3=Outbox, 4=Parking, 5=Drafts
    attachment_name: str = ""
    attachment_base64: str = ""
    is_raw_email: bool = False
    auto_deliver: bool | None = None


class VMailUpdateRequest(BaseModel):
    to_callsign: str | None = None
    via_callsign: str | None = None
    recipient_email: str | None = None
    subject: str | None = None
    msg: str | None = None
    folder_id: int | None = None
    is_raw_email: bool | None = None
    auto_deliver: bool | None = None


class VMailAutoStartRequest(BaseModel):
    watch_minutes: int | None = Field(default=None, ge=5, le=1440)
    auto_park: bool | None = None


class VMailParkNowRequest(BaseModel):
    relay_callsign: str = ""


class VMailReadRequest(BaseModel):
    is_read: bool = True


class PathFinderRequest(BaseModel):
    target_callsign: str


class QsoLogRequest(BaseModel):
    callsign: str
    frequency: int = 14105000
    band: str = "20m"
    bandwidth: int = 2300
    snr_sent: str = "+00"
    snr_received: str = "+00"
    name: str = ""
    qth: str = ""
    locator: str = ""
    comments: str = ""


class QslGenerateRequest(BaseModel):
    qso_guid: str | None = None
    callsign: str
    band: str = "20m"
    frequency_hz: int = 14105000
    mode: str = "VARA HF"
    snr_sent: str = "+02"
    snr_rcvd: str = "+00"
    comments: str = "TNX FB XarAC QSO 73!"
    send_inline_in_chat: bool = False


class GameActionRequest(BaseModel):
    action: str  # invite | accept | reject | move | rematch | abort
    game_type: str = "TTT"  # TTT | C4
    move: str = ""


class AiTestRequest(BaseModel):
    prompt: str = Field(default="Give a brief 1-sentence HF propagation greeting.", min_length=1, max_length=500)


class VmailEmailRelayRequest(BaseModel):
    guid: str = Field(..., min_length=1)


class UiActivityRequest(BaseModel):
    source: str = "ui"


class PruneRequest(BaseModel):
    datastream_ttl_days: int | None = None
    cqframe_ttl_days: int | None = None


class TlsValidateRequest(BaseModel):
    tls_certfile: str = ""
    tls_keyfile: str = ""


class DatabaseTestRequest(BaseModel):
    mysql_host: str = ""
    mysql_port: int = Field(default=3306, ge=1, le=65535)
    mysql_database: str = ""
    mysql_prefix: str = ""
    mysql_user: str = ""
    mysql_password: str = ""
    mysql_ssl: bool = False
    mysql_shared_vmail: bool = False
    use_saved_password: bool = True


class DatabaseMigrateRequest(BaseModel):
    target_backend: str = Field(..., pattern="^(sqlite|mysql)$")
    mode: str = Field(default="migrate", pattern="^(migrate|attach)$")
    mysql_host: str = ""
    mysql_port: int = Field(default=3306, ge=1, le=65535)
    mysql_database: str = ""
    mysql_prefix: str = ""
    mysql_user: str = ""
    mysql_password: str = ""
    mysql_ssl: bool = False
    mysql_shared_vmail: bool = False
    use_saved_password: bool = True
