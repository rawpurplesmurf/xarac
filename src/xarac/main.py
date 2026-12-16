"""FastAPI application entrypoint, REST API (/api/*), WebSocket hub (/ws/events), and Static Web SPA."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from xarac import __version__
from xarac.models import (
    AiTestRequest,
    AleStartRequest,
    BbsGetRequest,
    BbsUploadRequest,
    ChatReactionRequest,
    ChatSendRequest,
    ConnectRequest,
    DatabaseMigrateRequest,
    DatabaseTestRequest,
    FileSendRequest,
    FileSizeGateResponse,
    GameActionRequest,
    ImageShrinkPreviewRequest,
    InquireRequest,
    KissBroadcastRequest,
    KissCqRequest,
    PathFinderRequest,
    PruneRequest,
    QslGenerateRequest,
    QsoLogRequest,
    QsyRequestModel,
    QsyResponseModel,
    ScannerControlRequest,
    SchedulerUpdateRequest,
    SlotSnifferRequest,
    TlsValidateRequest,
    TranslateRequest,
    UiActivityRequest,
    VerboseSnrResponse,
    VfoTuneRequest,
    VMailAutoStartRequest,
    VMailComposeRequest,
    VmailEmailRelayRequest,
    VMailParkNowRequest,
    VMailReadRequest,
    VMailUpdateRequest,
)
from xarac.session_engine import InterlockBlockedError, XaracSessionEngine
from xarac.tls_config import resolve_and_validate_tls


class WebSocketHub:
    def __init__(self) -> None:
        self.clients: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.clients:
            self.clients.remove(ws)

    async def broadcast(self, message: dict[str, Any]) -> None:
        stale: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_json(message)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)


def _configure_logging() -> None:
    """Ensure `xarac.*` INFO logs emit idempotently without breaking propagation."""
    pkg_logger = logging.getLogger("xarac")
    if pkg_logger.level == logging.NOTSET or pkg_logger.level > logging.INFO:
        pkg_logger.setLevel(logging.INFO)
    if not pkg_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s: %(message)s"))
        pkg_logger.addHandler(handler)
    pkg_logger.propagate = True


_configure_logging()
logger = logging.getLogger(__name__)
ws_hub = WebSocketHub()
engine = XaracSessionEngine(event_broadcaster=ws_hub.broadcast)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await engine.startup()
    yield
    await engine.shutdown()


app = FastAPI(
    title="XarAC — Linux Web Amateur Radio Digital Console",
    version=__version__,
    lifespan=lifespan,
)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "service": "xarac", "version": __version__}


# --- Status & Configuration ---
@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    return engine.get_full_status()


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    engine.sync_shared_station_parameters(force=False)
    return engine.config.to_dict()


@app.put("/api/config")
async def update_config(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return await engine.apply_config_updates(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/connections/reconnect")
async def reconnect_connections() -> dict[str, Any]:
    return await engine.reconnect_backends()


# --- Session, Chat & Dual Queue ---
@app.post("/api/session/connect")
async def session_connect(req: ConnectRequest) -> dict[str, Any]:
    try:
        return await engine.initiate_connect(req.callsign, via=req.via, bandwidth=req.bandwidth, is_ping=req.is_ping)
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/session/disconnect")
async def session_disconnect() -> dict[str, Any]:
    return await engine.disconnect_session()


@app.post("/api/session/abort")
async def session_abort() -> dict[str, Any]:
    return await engine.abort_session()


@app.get("/api/chat/datastream")
async def get_datastream(
    callsign: str = "",
    limit: int = 200,
    search: str = "",
    entry_type: int | None = None,
) -> list[dict[str, Any]]:
    if callsign:
        return engine.db.get_previous_chats(callsign, limit=limit)
    return engine.db.query_datastream(limit=limit, search=search, entry_type=entry_type)


@app.post("/api/datastream/prune")
async def prune_datastream(req: PruneRequest | None = None) -> dict[str, Any]:
    return engine.prune_expired_storage(
        datastream_ttl_days=None if req is None else req.datastream_ttl_days,
        cqframe_ttl_days=None if req is None else req.cqframe_ttl_days,
    )


@app.get("/api/station/conversations")
async def get_station_conversations() -> list[dict[str, Any]]:
    active = (
        engine.partner_profile.get("callsign") or engine.modem.state.connected_callsign or ""
        if engine.modem.state.link_state == "CONNECTED"
        else ""
    )
    return engine.db.get_station_conversations(connected_callsign=str(active))


@app.get("/api/station/messages")
async def get_station_messages(
    partner: str = "",
    category: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    return engine.db.get_station_messages(partner_callsign=partner, category=category, limit=limit)


@app.post("/api/station/conversations/{callsign}/read")
async def mark_station_conversation_read(callsign: str) -> dict[str, Any]:
    updated = await asyncio.to_thread(engine.db.mark_conversation_read, callsign)
    counts = await asyncio.to_thread(engine.db.get_unread_chat_summary)
    if updated:
        await engine.emit_event("station_read", {"partner_callsign": callsign.upper(), "chat_counts": counts})
    return {"partner_callsign": callsign.upper(), "updated": updated, "chat_counts": counts}


@app.delete("/api/station/conversations/{callsign:path}")
async def delete_station_conversation(callsign: str) -> dict[str, Any]:
    clean_partner = (callsign or "").strip().upper()
    if not clean_partner:
        raise HTTPException(status_code=400, detail="Partner callsign is required")
    deleted = await asyncio.to_thread(engine.db.delete_station_conversation, clean_partner)
    if deleted <= 0:
        raise HTTPException(status_code=404, detail=f"Conversation '{clean_partner}' not found")
    counts = await asyncio.to_thread(engine.db.get_unread_chat_summary)
    try:
        await asyncio.wait_for(
            engine.emit_event(
                "station_conversation_deleted",
                {"partner_callsign": clean_partner, "deleted": deleted, "chat_counts": counts},
            ),
            timeout=5.0,
        )
    except asyncio.TimeoutError:
        logger.warning("WebSocket broadcast timed out for conversation deletion (%s)", clean_partner)
    except Exception as exc:
        logger.error("Failed to broadcast conversation deletion (%s): %s", clean_partner, exc)
    return {"partner_callsign": clean_partner, "deleted": deleted, "chat_counts": counts}


@app.post("/api/station/mark-all-read")
async def mark_all_station_conversations_read() -> dict[str, Any]:
    updated = engine.db.mark_all_conversations_read()
    counts = engine.db.get_unread_chat_summary()
    if updated:
        await engine.emit_event("station_read", {"partner_callsign": "*", "chat_counts": counts})
    return {"updated": updated, "chat_counts": counts}


@app.post("/api/station/activity")
async def record_station_activity(req: UiActivityRequest | None = None) -> dict[str, Any]:
    src = "ui" if req is None else req.source
    return await engine.record_ui_activity(source=src)


@app.post("/api/chat/send")
async def chat_send(req: ChatSendRequest) -> dict[str, Any]:
    try:
        return await engine.send_chat_message(req.text, reply_on_chat_id=req.reply_on_chat_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/chat/react")
async def chat_react(req: ChatReactionRequest) -> dict[str, Any]:
    try:
        return await engine.send_reaction(req.chat_id, req.reaction_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/chat/typing")
async def chat_typing() -> dict[str, bool]:
    sent = await engine.send_typing_indicator()
    return {"sent": bool(sent)}


@app.post("/api/chat/clear-watermark")
async def chat_clear_watermark() -> dict[str, bool]:
    try:
        await engine.send_clear_watermark()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"cleared": True}


@app.post("/api/chat/queue/clear-sending")
async def queue_clear_sending() -> dict[str, Any]:
    return await engine.clear_currently_sending()


@app.post("/api/chat/queue/clear-pending")
async def queue_clear_pending() -> dict[str, Any]:
    return engine.clear_in_queue()


@app.post("/api/chat/queue/pop-edit")
async def queue_pop_edit() -> dict[str, Any]:
    return engine.pop_in_queue_for_edit()


@app.post("/api/chat/translate")
async def chat_translate(req: TranslateRequest) -> dict[str, str]:
    return engine.integrations.translate_text(req.text, target_lang=req.target_lang)


# --- File Transfer, Image Shrinker & BBS ---
@app.post("/api/files/selecting")
async def files_selecting() -> dict[str, bool]:
    await engine.enqueue_wire_payload("<SFI>")
    return {"sent": True}


@app.post("/api/files/send")
async def files_send(req: FileSendRequest) -> dict[str, Any]:
    try:
        return await engine.initiate_file_send(
            req.filename,
            req.content_base64,
            offset=req.offset,
            is_inline_image=req.is_inline_image,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/files/respond-size-gate")
async def files_respond_size_gate(req: FileSizeGateResponse) -> dict[str, str]:
    tag = engine.files.respond_size_gate(req.accept)
    if tag == "<SFRD>" and engine.files.active_rx is not None:
        engine.reassembler.start_incoming_file(
            engine.files.active_rx.size,
            engine.files.active_rx.offset,
            base64_framed=engine.files.active_rx.base64_framed,
        )
    await engine.send_wire_text(tag)
    return {"wire_tag": tag}


@app.post("/api/files/abort")
async def files_abort() -> dict[str, str]:
    engine.reassembler.stop_incoming_file()
    tag = engine.files.abort_all()
    await engine.send_wire_text(tag)
    return {"wire_tag": tag}


@app.post("/api/images/preview-shrink")
async def images_preview_shrink(req: ImageShrinkPreviewRequest) -> dict[str, Any]:
    return engine.files.preview_shrunk_image(
        req.filename,
        req.content_base64,
        max_width=req.max_width,
        max_height=req.max_height,
        quality=req.quality,
        current_bitrate_bps=engine.modem.state.bitrate_bps,
    )


@app.post("/api/images/send-shrunk")
async def images_send_shrunk(req: ImageShrinkPreviewRequest) -> dict[str, Any]:
    preview = engine.files.preview_shrunk_image(
        req.filename,
        req.content_base64,
        max_width=req.max_width,
        max_height=req.max_height,
        quality=req.quality,
        current_bitrate_bps=engine.modem.state.bitrate_bps,
    )
    try:
        return await engine.initiate_file_send(
            preview["filename"],
            preview["shrunk_base64"],
            offset=0,
            is_inline_image=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/files/gallery")
async def files_gallery() -> dict[str, Any]:
    return {"history": engine.files.history}


@app.get("/api/files/download/{filename}")
async def files_download(filename: str, inline: bool = False) -> FileResponse:
    from xarac.file_transfer import is_safe_inline_raster_image

    found = await asyncio.to_thread(engine.files.get_saved_file_path, filename)
    if not found:
        raise HTTPException(status_code=404, detail="File not found")
    safe, full = found
    allow_inline = bool(inline and is_safe_inline_raster_image(safe))
    disposition = "inline" if allow_inline else "attachment"
    return FileResponse(
        full,
        filename=safe,
        content_disposition_type=disposition,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/bbs/local")
async def bbs_local() -> dict[str, Any]:
    return {
        "bbs_enabled": engine.config.bbs_enabled,
        "bbs_dir": engine.files.bbs_dir,
        "local_files": engine.files.list_local_bbs_files(),
        "remote_catalog": engine.files.remote_bbs_catalog,
    }


@app.post("/api/bbs/local/upload")
async def bbs_local_upload(req: BbsUploadRequest) -> dict[str, Any]:
    raw_b64 = req.content_base64.strip()
    if raw_b64.startswith("data:") and ";base64," in raw_b64:
        raw_b64 = raw_b64.split(";base64,", 1)[1]
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 file content") from exc
    try:
        item = engine.files.save_local_bbs_file(req.filename, raw, overwrite=req.overwrite)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"uploaded": True, "file": item, "local_files": engine.files.list_local_bbs_files()}


@app.get("/api/bbs/local/download/{filename}")
async def bbs_local_download(filename: str) -> FileResponse:
    resolved = engine.files.get_local_bbs_file_path(filename)
    if resolved is None:
        raise HTTPException(status_code=404, detail="BBS file not found")
    safe_name, full_path = resolved
    return FileResponse(full_path, filename=safe_name)


@app.delete("/api/bbs/local/{filename}")
async def bbs_local_delete(filename: str) -> dict[str, Any]:
    deleted = engine.files.delete_local_bbs_file(filename)
    if not deleted:
        raise HTTPException(status_code=404, detail="BBS file not found")
    return {"deleted": True, "filename": filename, "local_files": engine.files.list_local_bbs_files()}


@app.post("/api/bbs/remote-list")
async def bbs_remote_list() -> dict[str, str]:
    try:
        return await engine.request_remote_bbs_list()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/bbs/remote-get")
async def bbs_remote_get(req: BbsGetRequest) -> dict[str, str]:
    try:
        return await engine.request_remote_bbs_get(req.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- Remote Inquire / Peeking ---
@app.post("/api/inquire/send")
async def inquire_send(req: InquireRequest) -> dict[str, Any]:
    try:
        return await engine.send_remote_inquiry(req.inquiry_type, target_callsign=req.target_callsign)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/inquire/verbose-snr-respond")
async def inquire_verbose_snr_respond(req: VerboseSnrResponse) -> dict[str, Any]:
    return await engine.respond_verbose_snr(req.accept)


# --- Radio Conditioning, VFO, Slots, Sniffer, QSY, Scheduler/Scanner & ALE ---
@app.post("/api/rig/initialize")
async def rig_initialize(band: str | None = None) -> dict[str, Any]:
    return await engine.rig.initialize_radio_for_varac(target_band=band)


@app.post("/api/rig/restore")
async def rig_restore() -> dict[str, Any]:
    return await engine.rig.restore_initial_state()


@app.post("/api/rig/vfo")
async def rig_vfo(req: VfoTuneRequest) -> dict[str, Any]:
    if req.slot is not None:
        await engine.rig.set_slot(req.slot, band=req.band)
    elif req.frequency_hz is not None:
        await engine.rig.set_frequency(req.frequency_hz)
    elif req.band is not None:
        await engine.rig.initialize_radio_for_varac(target_band=req.band)
    if engine.rig.state.on_calling_freq:
        await engine.modem.set_bandwidth(500)
    engine.note_manual_tune()
    return engine.rig.get_status_dict()


@app.post("/api/rig/sniffer")
async def rig_sniffer(req: SlotSnifferRequest) -> dict[str, Any]:
    return await engine.rig.set_slot_sniffer(req.active, target_freq_hz=req.target_freq_hz, slot=req.slot)


@app.post("/api/qsy/request")
async def qsy_request(req: QsyRequestModel) -> dict[str, Any]:
    try:
        return await engine.request_qsy(target_freq_hz=req.target_freq_hz, slot=req.slot, direction=req.direction)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/qsy/respond")
async def qsy_respond(req: QsyResponseModel) -> dict[str, Any]:
    try:
        return await engine.respond_qsy(req.accept)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/scheduler")
async def get_scheduler() -> dict[str, Any]:
    return engine.scheduler.get_status_dict()


@app.put("/api/scheduler")
async def put_scheduler(req: SchedulerUpdateRequest) -> dict[str, Any]:
    res = engine.scheduler.update_scheduler(
        req.schedule_entries,
        req.scanner_frequencies_hz,
        scan_interval_sec=req.scan_interval_sec,
        busy_hold_sec=req.busy_hold_sec,
        send_beacon_on_step=req.send_beacon_on_step,
        auto_band_allowed=req.auto_band_allowed,
        auto_band_cooldown_sec=req.auto_band_cooldown_sec,
    )
    await engine.persist_scheduler_config()
    return res


@app.get("/api/psk/spots")
async def get_psk_spots(refresh: int = 0) -> dict[str, Any]:
    if refresh:
        return await engine.refresh_psk_spots()
    return engine.scheduler.get_psk_status_dict()


@app.post("/api/scanner/control")
async def scanner_control(req: ScannerControlRequest) -> dict[str, Any]:
    return engine.scheduler.set_scanner_active(req.active)


@app.get("/api/ale/candidates/{callsign}")
async def ale_candidates(callsign: str, lookback_days: int = 14, refresh: int = 0) -> dict[str, Any]:
    return await engine.get_ale_candidates_enriched(
        callsign,
        lookback_days=lookback_days,
        refresh_psk=bool(refresh),
    )


@app.post("/api/ale/start")
async def ale_start(req: AleStartRequest) -> dict[str, Any]:
    try:
        return await engine.start_ale_hunt(
            callsign=req.callsign,
            lookback_days=req.lookback_days,
            bandwidth=req.bandwidth,
            mode=req.mode,
            listen_dwell_sec=req.listen_dwell_sec,
            max_bands=req.max_bands,
            is_ping=req.is_ping,
            probe_pathfinder=req.probe_pathfinder,
            restore_start_freq=req.restore_start_freq,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/ale/skip")
async def ale_skip() -> dict[str, Any]:
    try:
        return await engine.skip_ale_band()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/ale/stop")
async def ale_stop() -> dict[str, Any]:
    return await engine.stop_ale_hunt()


# --- KISS, VMail, Path Finder & EmComm ---
@app.get("/api/kiss/heard")
async def kiss_heard(limit: int = 100) -> dict[str, Any]:
    cqframes = engine.db.query_all("SELECT * FROM cqframe ORDER BY id DESC LIMIT ?", (limit,))
    broadcasts = engine.db.query_all("SELECT * FROM broadcast ORDER BY id DESC LIMIT ?", (limit,))
    return {"cqframes": cqframes, "broadcasts": broadcasts}


@app.post("/api/kiss/cq")
async def kiss_cq(req: KissCqRequest) -> dict[str, Any]:
    try:
        return await engine.transmit_cq(
            cq_type=req.cq_type,
            bandwidth=req.bandwidth,
            slot=req.slot,
            auto_select_slot=req.auto_select_slot,
            free_text=req.free_text,
        )
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/kiss/beacon")
async def kiss_beacon() -> dict[str, Any]:
    try:
        return await engine.transmit_beacon()
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/kiss/broadcast")
async def kiss_broadcast(req: KissBroadcastRequest) -> dict[str, Any]:
    try:
        return await engine.transmit_broadcast(req.to_callsign, req.message, via_callsign=req.via_callsign)
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/kiss/emcomm-checkin")
async def kiss_emcomm_checkin() -> dict[str, Any]:
    try:
        return await engine.transmit_emcomm_checkin()
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/vmail")
async def get_vmails(folder_id: int | None = None) -> list[dict[str, Any]]:
    return engine.vmail.list_vmails(folder_id=folder_id)


@app.post("/api/vmail")
async def create_vmail(req: VMailComposeRequest) -> dict[str, Any]:
    try:
        row = engine.vmail.compose_vmail(
            to_callsign=req.to_callsign,
            subject=req.subject,
            msg=req.msg,
            via_callsign=req.via_callsign,
            recipient_email=req.recipient_email,
            folder_id=req.folder_id,
            attachment_name=req.attachment_name,
            attachment_base64=req.attachment_base64,
            is_raw_email=req.is_raw_email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    should_enroll = engine.config.vmail_auto_deliver_enabled if req.auto_deliver is None else bool(req.auto_deliver)
    if should_enroll and int(row.get("folder_id") or 0) == 3:
        await engine.vmail_auto.enroll_outbox_vmail(row, force=bool(req.auto_deliver))
    return row


@app.post("/api/vmail/mark-all-read")
async def mark_all_vmails_read() -> dict[str, Any]:
    updated = engine.vmail.mark_all_inbox_read()
    return {"updated": updated, "vmail_counts": engine.vmail.get_folder_counts()}


@app.put("/api/vmail/{guid}")
async def update_vmail(guid: str, req: VMailUpdateRequest) -> dict[str, Any]:
    try:
        updated = engine.vmail.update_vmail(
            guid,
            to_callsign=req.to_callsign,
            via_callsign=req.via_callsign,
            recipient_email=req.recipient_email,
            subject=req.subject,
            msg=req.msg,
            folder_id=req.folder_id,
            is_raw_email=req.is_raw_email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="VMail not found")
    if int(updated.get("folder_id") or 0) == 3:
        should_enroll = engine.config.vmail_auto_deliver_enabled if req.auto_deliver is None else bool(req.auto_deliver)
        if should_enroll:
            await engine.vmail_auto.enroll_outbox_vmail(updated, force=bool(req.auto_deliver))
    else:
        await engine.vmail_auto.cancel_job(guid, reason="Moved out of Outbox")
    return updated


@app.post("/api/vmail/{guid}/read")
async def mark_vmail_read(guid: str, req: VMailReadRequest | None = None) -> dict[str, Any]:
    is_read = True if req is None else bool(req.is_read)
    found = engine.vmail.mark_vmail_read(guid, is_read=is_read)
    if not found:
        raise HTTPException(status_code=404, detail="VMail not found")
    return {"guid": guid, "read": is_read, "vmail_counts": engine.vmail.get_folder_counts()}


@app.delete("/api/vmail/{guid}")
async def delete_vmail(guid: str) -> dict[str, bool]:
    return {"deleted": engine.vmail.delete_vmail(guid)}


@app.get("/api/vmail/templates")
async def get_vmail_templates() -> list[dict[str, str]]:
    return engine.vmail.load_templates()


@app.get("/api/vmail/relay-notifications")
async def get_vmail_relay_notifications() -> list[dict[str, Any]]:
    return engine.db.query_all("SELECT * FROM vmail_relay_notification ORDER BY id DESC LIMIT 50")


@app.post("/api/vmail/pathfinder")
async def vmail_pathfinder(req: PathFinderRequest) -> dict[str, Any]:
    try:
        return await engine.transmit_pathfinder(req.target_callsign, operator_initiated=True)
    except InterlockBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/vmail/pathfinder")
async def get_vmail_pathfinder_results() -> dict[str, Any]:
    history = engine.db.get_pathfinder_reports(limit=100)
    return {"results": engine.vmail.pathfinder_results, "history": history}


@app.get("/api/vmail/pathfinder/history")
async def get_vmail_pathfinder_history(
    target: str = "",
    relay: str = "",
    max_age_hours: int = 168,
    limit: int = 100,
) -> dict[str, Any]:
    rows = engine.db.get_pathfinder_reports(
        target_callsign=target,
        relay_callsign=relay,
        max_age_hours=max_age_hours,
        limit=limit,
    )
    return {"reports": rows, "count": len(rows)}


@app.get("/api/vmail/auto-deliver/status")
async def get_vmail_auto_deliver_status() -> dict[str, Any]:
    return engine.vmail_auto.get_status_dict()


@app.post("/api/vmail/auto-deliver/{guid}/start")
async def start_vmail_auto_deliver(guid: str, req: VMailAutoStartRequest | None = None) -> dict[str, Any]:
    vmail = engine.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,))
    if not vmail:
        raise HTTPException(status_code=404, detail="VMail not found")
    if int(vmail.get("folder_id") or 0) != 3:
        raise HTTPException(status_code=400, detail="Only Outbox VMails can be enrolled in Auto-Deliver.")
    job = await engine.vmail_auto.enroll_outbox_vmail(
        vmail,
        force=True,
        watch_minutes=None if req is None else req.watch_minutes,
        auto_park=None if req is None else req.auto_park,
    )
    if job is None:
        raise HTTPException(status_code=400, detail="VMail has no valid target callsign, relay, or recipient email.")
    return {"job": job, "status": engine.vmail_auto.get_status_dict()}


@app.post("/api/vmail/auto-deliver/{guid}/park-now")
async def park_vmail_now(guid: str, req: VMailParkNowRequest | None = None) -> dict[str, Any]:
    try:
        job = await engine.vmail_auto.park_now(
            guid,
            relay_callsign="" if req is None else req.relay_callsign,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job": job, "status": engine.vmail_auto.get_status_dict()}


@app.post("/api/vmail/auto-deliver/{guid}/cancel")
async def cancel_vmail_auto_deliver(guid: str) -> dict[str, Any]:
    job = await engine.vmail_auto.cancel_job(guid)
    if job is None:
        raise HTTPException(status_code=404, detail="No delivery job found for this VMail")
    return {"job": job, "status": engine.vmail_auto.get_status_dict()}


@app.get("/api/vmail/relay-candidates/{callsign}")
async def get_vmail_relay_candidates(callsign: str, refresh_psk: int = 1) -> dict[str, Any]:
    return await engine.vmail_auto.get_relay_candidates(callsign, refresh_psk=bool(refresh_psk))


@app.post("/api/vmail/push-active")
async def push_active_vmails() -> dict[str, Any]:
    try:
        return await engine.push_waiting_vmails_in_active_session()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- Alerts, History, Analytics, QSL, Map, Cluster & Games ---
@app.get("/api/alerts")
async def get_alerts(archived: int = 0) -> list[dict[str, Any]]:
    return engine.db.query_all("SELECT * FROM alert WHERE is_archived = ? ORDER BY id DESC LIMIT 100", (archived,))


@app.post("/api/alerts/{guid}/archive")
async def archive_alert(guid: str) -> dict[str, bool]:
    engine.db.execute("UPDATE alert SET is_archived = 1 WHERE guid = ?", (guid,))
    return {"archived": True}


@app.get("/api/history/{callsign}")
async def get_callsign_history(callsign: str) -> dict[str, Any]:
    return engine.analytics.get_callsign_history_dossier(callsign)


ALLOWED_CONTACT_FIELDS: frozenset[str] = frozenset(
    {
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
)


@app.put("/api/contact/{callsign}")
async def update_contact_info(callsign: str, payload: dict[str, Any]) -> dict[str, Any]:
    filtered_payload = {k: v for k, v in payload.items() if k in ALLOWED_CONTACT_FIELDS}
    return engine.db.upsert_contact(callsign, **filtered_payload)


@app.get("/api/qso")
async def get_qsos(limit: int = 100) -> list[dict[str, Any]]:
    return engine.db.query_all("SELECT * FROM qso ORDER BY id DESC LIMIT ?", (limit,))


@app.post("/api/qso")
async def log_manual_qso(req: QsoLogRequest) -> dict[str, Any]:
    guid = engine.db.create_qso(
        callsign=req.callsign,
        my_callsign=engine.config.callsign,
        frequency=req.frequency,
        band=req.band,
        bandwidth=req.bandwidth,
        my_power=engine.config.power,
        my_rig=engine.config.rig,
        my_antenna=engine.config.antenna,
    )
    qso = engine.db.finalize_qso(
        guid,
        snr_sent=req.snr_sent,
        snr_received=req.snr_received,
        name=req.name,
        qth=req.qth,
        locator=req.locator,
        comments=req.comments,
    )
    gb_sync = await engine.integrations.push_qso_to_grid_buster(qso)
    return {**qso, "grid_buster_sync": gb_sync}


@app.get("/api/qso/{guid}/snr-chart")
async def get_qso_snr_chart(guid: str) -> dict[str, Any]:
    return engine.analytics.get_qso_snr_chart(guid)


@app.get("/api/qso/export-adif", response_class=PlainTextResponse)
async def export_qso_adif() -> str:
    return engine.integrations.export_all_adif()


@app.get("/api/analytics/path-analyzer")
async def get_path_analyzer(callsign: str = "", band: str = "", locator_prefix: str = "") -> list[dict[str, Any]]:
    return engine.analytics.run_path_analyzer(callsign=callsign, band=band, locator_prefix=locator_prefix)


@app.get("/api/analytics/stats")
async def get_analytics_stats() -> dict[str, Any]:
    return engine.analytics.get_statistics_dashboard()


@app.post("/api/qsl/generate")
async def generate_qsl(req: QslGenerateRequest) -> dict[str, Any]:
    card = await asyncio.to_thread(
        engine.analytics.generate_qsl_card,
        callsign=req.callsign,
        band=req.band,
        frequency_hz=req.frequency_hz,
        mode=req.mode,
        snr_sent=req.snr_sent,
        snr_rcvd=req.snr_rcvd,
        comments=req.comments,
    )
    return card


@app.get("/api/qsl/list")
async def list_qsl_cards(limit: int = 30) -> dict[str, Any]:
    cards = await asyncio.to_thread(engine.analytics.list_qsl_cards, limit=limit)
    return {"cards": cards}


@app.get("/api/qsl/download/{filename}")
async def download_qsl_card(filename: str) -> FileResponse:
    found = await asyncio.to_thread(engine.analytics.get_qsl_file_path, filename)
    if not found:
        raise HTTPException(status_code=404, detail="QSL card not found")
    safe, full = found
    return FileResponse(
        full,
        filename=safe,
        content_disposition_type="attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@app.get("/api/map/stations")
async def get_map_stations(band: str = "") -> list[dict[str, Any]]:
    return engine.analytics.get_map_stations(band=band)


@app.get("/api/map/data")
async def get_map_data(band: str = "") -> dict[str, Any]:
    engine.sync_shared_station_parameters(force=False)
    data = engine.analytics.get_map_data(band=band, psk_spots=engine.scheduler.psk_spots)
    return {**data, "carto_api_key": engine.config.carto_api_key}


@app.get("/api/cluster/status")
async def get_cluster_status() -> dict[str, Any]:
    instances = engine.db.query_all("SELECT * FROM instance")
    connected = engine.db.query_all("SELECT * FROM cluster_connected_stations")
    return {"instances": instances, "connected_stations": connected}


@app.post("/api/cluster/query-remote")
async def cluster_query_remote() -> dict[str, str]:
    await engine.enqueue_wire_payload("<CCR>")
    return {"wire_tag": "<CCR>"}


@app.post("/api/games/action")
async def games_action(req: GameActionRequest) -> dict[str, Any]:
    try:
        return await engine.perform_game_action(req.action, game_type=req.game_type, move=req.move)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/integrations/test-smtp")
async def integrations_test_smtp() -> dict[str, Any]:
    return await engine.integrations.test_smtp_relay()


@app.post("/api/integrations/test-ai")
async def integrations_test_ai(req: AiTestRequest) -> dict[str, Any]:
    return await engine.integrations.query_ai_gateway(req.prompt, from_callsign=engine.config.callsign, force=True)


@app.get("/api/integrations/interlock")
async def integrations_interlock_status(refresh: bool = False) -> dict[str, Any]:
    if refresh:
        return await engine.refresh_tx_interlock_status(operator_initiated=False)
    return engine.get_interlock_status_dict()


@app.post("/api/integrations/test-interlock")
async def integrations_test_interlock() -> dict[str, Any]:
    return await engine.test_grid_buster_interlock()


@app.post("/api/tls/validate")
async def validate_tls_cert(req: TlsValidateRequest) -> dict[str, Any]:
    return resolve_and_validate_tls(req.tls_certfile, req.tls_keyfile)


@app.get("/api/database/status")
async def get_database_status() -> dict[str, Any]:
    return await asyncio.to_thread(engine.get_database_status)


@app.post("/api/database/test")
async def test_database_connection(req: DatabaseTestRequest) -> dict[str, Any]:
    return await asyncio.to_thread(
        engine.test_database_connection,
        mysql_host=req.mysql_host,
        mysql_port=req.mysql_port,
        mysql_database=req.mysql_database,
        mysql_prefix=req.mysql_prefix,
        mysql_user=req.mysql_user,
        mysql_password=req.mysql_password,
        mysql_ssl=req.mysql_ssl,
        mysql_shared_vmail=req.mysql_shared_vmail,
        use_saved_password=req.use_saved_password,
    )


@app.post("/api/database/migrate")
async def migrate_database(req: DatabaseMigrateRequest) -> dict[str, Any]:
    try:
        return await engine.migrate_database_storage(
            target_backend=req.target_backend,
            mode=req.mode,
            mysql_host=req.mysql_host,
            mysql_port=req.mysql_port,
            mysql_database=req.mysql_database,
            mysql_prefix=req.mysql_prefix,
            mysql_user=req.mysql_user,
            mysql_password=req.mysql_password,
            mysql_ssl=req.mysql_ssl,
            mysql_shared_vmail=req.mysql_shared_vmail,
            use_saved_password=req.use_saved_password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        msg = str(exc)
        status_code = 409 if ("Cannot migrate" in msg or "already in progress" in msg) else 500
        raise HTTPException(status_code=status_code, detail=msg) from exc
    except Exception as exc:
        logger.error("Database migration failed: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/vmail/relay-email")
async def vmail_relay_email(req: VmailEmailRelayRequest) -> dict[str, Any]:
    row = engine.db.query_one("SELECT * FROM vmail WHERE guid = ?", (req.guid,))
    if not row:
        raise HTTPException(status_code=404, detail="VMail not found")
    recip = str(row.get("recipient_email") or "").strip()
    if not recip:
        raise HTTPException(status_code=400, detail="VMail has no recipient_email")
    res = await engine.integrations.send_vmail_email(
        from_callsign=str(row.get("from_callsign") or engine.config.callsign),
        recipient_email=recip,
        subject=str(row.get("subject") or "(No Subject)"),
        body=str(row.get("msg") or ""),
        is_raw_email=bool(row.get("is_raw_email")),
    )
    if res.get("sent"):
        engine.vmail.mark_vmail_delivered(req.guid)
    return res


@app.websocket("/ws/events")
async def websocket_events(ws: WebSocket) -> None:
    await ws_hub.connect(ws)
    try:
        await ws.send_json({"type": "initial_status", "data": engine.get_full_status()})
        while True:
            msg = await ws.receive_json()
            if isinstance(msg, dict):
                if msg.get("action") == "ping":
                    await ws.send_json({"type": "pong"})
                elif msg.get("action") == "ui_activity" or msg.get("type") == "ui_activity":
                    res = await engine.record_ui_activity(source=str(msg.get("source") or "ws"))
                    await ws.send_json({"type": "ui_activity_ack", "data": res})
    except WebSocketDisconnect:
        ws_hub.disconnect(ws)


# Mount static UI assets
_UI_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "ui"))
if os.path.isdir(_UI_DIR):  # pragma: no cover
    app.mount("/", StaticFiles(directory=_UI_DIR, html=True), name="ui")
