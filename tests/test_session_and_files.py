"""Unit tests for XaracSessionEngine, FileTransferAndBbsEngine, and VMailEngine."""

from __future__ import annotations

import asyncio
import base64
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.kiss_engine import (
    build_beacon_frame,
    build_broadcast_frame,
    build_cq_frame,
    build_emcomm_checkin_frame,
    build_pathfinder_request_frame,
    build_pathfinder_response_frame,
    build_vmail_relay_notification_frame,
)
from xarac.session_engine import XaracSessionEngine


@pytest.mark.asyncio
async def test_session_handshake_chat_queue_qsy_inquire_and_games() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K1ABC",
            full_callsign="K1ABC",
            locator="FN42ab",
            data_dir=tmpdir,
            ui_mode="EmComm",
            ai_gateway_enabled=True,
            auto_accept_qsy=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        events: list[dict] = []

        async def broadcaster(ev: dict) -> None:
            events.append(ev)

        eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
        eng.integrations.query_ai_gateway = AsyncMock(
            return_value={"ok": True, "reply": "QTH is Newington, CT.", "wire_error": ""}
        )  # type: ignore[method-assign]

        # Simulate connection established on Calling Frequency
        await eng.initiate_connect("W1AW", bandwidth=2300, is_ping=False)
        await eng.modem.handle_control_line("SN -3")
        await eng.modem.handle_control_line("CONNECTED K1ABC W1AW 500")
        assert eng.current_qso_guid != ""

        # Queue management: first message goes to currently_sending, second to in_queue
        await eng.send_chat_message("First message <CALL>")
        await eng.send_chat_message("Second queued message")
        assert len(eng.in_queue) >= 1
        popped = eng.pop_in_queue_for_edit()
        assert popped["edited_text"] != ""
        await eng.send_chat_message("Third message")
        eng.clear_in_queue()
        assert eng.in_queue == []
        await eng.clear_currently_sending()
        assert eng.currently_sending == ""

        # Incoming wire stream processing: handshake, profile, chat, AI query, reaction, inquiries
        incoming = (
            "de<FC:W1AW><R+04><S:BV><Q><VER:V16.1.0;VARA HF v4.8.9><VER>"
            "<N:Hiram><QTH:Newington><LOC:FN31pr><RIG:K4><PWR:100W><ANT:Yagi>"
            "&IT&<SFI><C:id=c1|Hello @ARES de W1AW><C:id=c2|AI:What is your QTH?>"
            "&Lc1:1F44D<SR><VSI><INFO><LOCR><GPSR><LHR><LHC:W1AW><FSR><VRP><LCR><EGA><CCR>"
            "<QSYF>14106500</QSYF><MAB><CWM><AWAY>"
        )
        await eng.handle_modem_data_bytes(incoming.encode("utf-8"))
        assert eng.partner_profile["name"] == "Hiram"
        assert eng.partner_profile["locator"] == "FN31pr"
        assert eng.partner_profile.get("distance_km", 0) > 0
        assert eng.verbose_snr_pending_invite is True
        assert eng.pending_qsy_offer_hz == 14106500

        # Accept QSY -> moves off Calling Frequency to 14.1065 MHz (Slot 2)
        qsy_res = await eng.respond_qsy(True)
        assert qsy_res["accepted"] is True
        assert eng.rig.state.on_calling_freq is False

        # Request outbound QSY (defaults to signed decahertz <Q:N>; <QF:...> when not 10 Hz-aligned)
        assert StationConfig().away_auto_qsy is True
        assert eng._qsy_post_ptt_settle_sec == 6.0
        assert eng._qsy_idle_settle_timeout_sec == 15.0
        assert eng._qsy_confirm_deadband_sec == 1.0
        assert eng._qsy_incoming_peer_jump_timeout_sec == 14.0
        assert eng._qsy_buffer_wait_timeout_sec == 60.0
        assert eng._qsy_fallback_timeout_sec == 35.0
        qsy_slot3 = await eng.request_qsy(slot=3)
        assert qsy_slot3["wire"] == "<Q:75>"
        assert qsy_slot3["auto_qsy"] is False
        assert qsy_slot3["retune_pending"] is False
        await eng.handle_modem_data_bytes(b"<QSYR>")
        assert eng.rig.state.slot == 3
        qsy_arb = await eng.request_qsy(target_freq_hz=14106000)
        assert qsy_arb["wire"] == "<Q:-125>"
        qsy_odd = await eng.request_qsy(target_freq_hz=14106005)
        assert qsy_odd["wire"] == "<QF:14106005>"
        qsy_hz = await eng.request_qsy(target_freq_hz=14106000, direction="hz")
        assert qsy_hz["wire"] == "<Q:-1250>"
        qsy_qf = await eng.request_qsy(slot=1, direction="qf")
        assert qsy_qf["wire"] == "<QF:14105750>"
        qsy_legacy = await eng.request_qsy(slot=1, direction="legacy")
        assert qsy_legacy["wire"] == "<QSYF>14105750</QSYF>"
        qsy_slot = await eng.request_qsy(slot=1, direction="slot")
        assert qsy_slot["wire"] == "<Q:+1>"
        assert qsy_slot["direction"] == "slot"
        assert eng.pending_qsy_offer_hz == 14105750

        # Remote Inquiries & Verbose SNR response
        await eng.respond_verbose_snr(True)
        assert eng.verbose_snr_active is True
        await eng.send_remote_inquiry("info")
        await eng.send_remote_inquiry("verbose_snr_stop")
        assert eng.verbose_snr_active is False

        # Reactions, Typing, Clear Watermark
        await eng.send_reaction("c1", "1F44D")
        await eng.send_typing_indicator()
        await eng.send_clear_watermark()

        # HamPlay Games (now off Calling Frequency)
        g_inv = await eng.perform_game_action("invite", game_type="TTT")
        assert g_inv["status"] == "INVITING"
        await eng.handle_modem_data_bytes(b"<PR>")
        assert eng.game_state["active"] is True
        await eng.perform_game_action("move", move="4")
        assert eng.game_state["board"][4] == "X"
        await eng.handle_modem_data_bytes(b"<PM:0><PE>")
        await eng.perform_game_action("abort")
        assert eng.game_state["active"] is False

        # Disconnect finalizes QSO, clears pending QSY offer, and returns to Calling Frequency
        await eng.disconnect_session()
        assert eng.current_qso_guid == ""
        assert eng.pending_qsy_offer_hz is None
        assert eng.rig.state.on_calling_freq is True
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_file_transfer_size_gate_image_shrinker_bbs_and_vmail() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K1ABC",
            locator="FN42ab",
            data_dir=tmpdir,
            incoming_file_size_limit=50,  # Small threshold to test Incoming File Size Gate
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)

        # Calling Frequency restriction must block outbound file transfer
        assert eng.rig.state.on_calling_freq is True
        with pytest.raises(ValueError, match="Calling Frequency"):
            await eng.initiate_file_send("test.txt", base64.b64encode(b"hello").decode("ascii"))

        # Move to Slot 1 so file transfer is permitted
        await eng.rig.set_slot(1)
        payload = base64.b64encode(b"Hello File Transfer over VARA! " * 4).decode("ascii")
        send_info = await eng.initiate_file_send("report.txt", payload)
        assert send_info["filename"] == "report.txt"
        # Peer responds <SFRD> -> chunks stream out -> peer responds <SFOK>
        await eng.handle_modem_data_bytes(b"<SFRD><SFOK>")
        assert len(eng.files.history) == 1
        assert eng.files.history[0]["status"] == "COMPLETED"

        # Incoming file larger than 50B triggers Size Gate
        await eng.handle_modem_data_bytes(b"<SF:photo.jpg,60,0>")
        assert eng.files.active_rx is not None
        assert eng.files.active_rx.status == "SIZE_GATE"
        tag = eng.files.respond_size_gate(True)
        assert tag == "<SFRD>"
        eng.reassembler.start_incoming_file(60, 0)
        await eng.handle_modem_data_bytes(b"<SFB>" + (b"A" * 60))
        assert eng.files.active_rx is None

        # Image Shrinker preview
        raw_img = base64.b64encode(b"\x89PNG\r\n" + b"X" * 2000).decode("ascii")
        shrunk = eng.files.preview_shrunk_image("map.png", raw_img, max_width=200, max_height=150, quality=50)
        assert shrunk["shrunk_size_bytes"] < shrunk["original_size_bytes"]

        # Local & Remote BBS
        bbs_sample = os.path.join(eng.files.bbs_dir, "bulletin.txt")
        with open(bbs_sample, "wb") as f:
            f.write(b"ARES Bulletin #1")
        await eng.handle_modem_data_bytes(b"<BLR><BL:remote.txt|42|2026-11-12><BG:bulletin.txt><BG:../secret>")
        assert len(eng.files.remote_bbs_catalog) == 1

        # VMail templates, compose, incoming <VM:...><VMB:...><VME>, Relay Notification & Path Finder
        templates = eng.vmail.load_templates()
        assert len(templates) >= 5
        vm = eng.vmail.compose_vmail(
            to_callsign="W1AW",
            subject="ICS-213 Check",
            msg="All stations operational",
            via_callsign="K1REL",
            attachment_name="note.txt",
            attachment_base64=base64.b64encode(b"attachment").decode("ascii"),
        )
        assert vm["to_callsign"] == "W1AW"
        frames = eng.vmail.build_outbound_vmail_wire_frames(vm)
        assert len(frames) == 1
        assert frames[0].startswith("<SM><SBJ:ICS-213 Check><MSG:All stations operational>")
        park_frames = eng.vmail.build_outbound_vmail_wire_frames(vm, is_park=True)
        assert park_frames[0].startswith("<SM><TME:")
        assert "><TO:W1AW><FRM:K1ABC><SBJ:ICS-213 Check><MSG:All stations operational>" in park_frames[0]
        eng.vmail.mark_vmail_delivered(vm["guid"])

        # Incoming VMail over data stream
        await eng.handle_modem_data_bytes(b"<VM:guid-99,W1AW,K1ABC,Hello VMail><VMB:Body text here><VME>")
        inbox = eng.vmail.list_vmails(folder_id=1)
        assert any(m["guid"] == "guid-99" for m in inbox)

        # Unconnected KISS frames: CQ, Beacon, Broadcast, Relay Notify, PathFinder, EmComm
        await eng.transmit_cq(cq_type="CQ", bandwidth=2300, slot=2)
        await eng.transmit_beacon()
        await eng.transmit_broadcast("ALL", "Test Broadcast")
        await eng.transmit_emcomm_checkin()

        # Compose another VMail for W1AW so hearing W1AW's beacon triggers Relay Notification
        vm_waiting = eng.vmail.compose_vmail(to_callsign="W1AW", subject="Waiting", msg="Test")
        await eng.handle_modem_kiss_frame(build_beacon_frame("W1AW", "FN31pr"))
        await eng.handle_modem_kiss_frame(build_cq_frame("W1AW", "FN31pr", slot=1))
        await eng.handle_modem_kiss_frame(build_broadcast_frame("W1AW", "ALL", "Emergency @EMCOMM traffic"))
        await eng.handle_modem_kiss_frame(build_vmail_relay_notification_frame("W1AW", "K1ABC", count=2))
        eng.vmail.build_pathfinder_query("W1AW")
        await eng.handle_modem_kiss_frame(build_pathfinder_request_frame("K2XYZ", "W1AW"))
        await eng.handle_modem_kiss_frame(build_pathfinder_request_frame("K2XYZ", "K1ABC"))
        # Relay reply addressed to us (~56F0 -> +6 dB, 20m, 0h) + direct target reply («R-04»)
        from xarac.kiss_engine import build_pathfinder_direct_response_frame

        await eng.handle_modem_kiss_frame(
            build_pathfinder_response_frame("K2XYZ", "K1ABC", "W1AW", snr=6, band="20m", last_seen="2026-11-12T12:00:00Z")
        )
        await eng.handle_modem_kiss_frame(build_pathfinder_direct_response_frame("W1AW", "K1ABC", snr=-4))
        # Overheard reply addressed to another station must NOT pollute our own pathfinder_results list
        await eng.handle_modem_kiss_frame(
            build_pathfinder_response_frame("AD0BF", "AE7GE", "N3MEL", snr=2, band="20m", last_seen="2026-11-26T21:00:00Z", age_hours=5)
        )
        # Also verify VarAC v16.1.0 '~' Path Finder response parsing (compact ~NNBH & legacy ~CALL|+SNR)
        compact_entry = eng.vmail.handle_incoming_pathfinder_response("K5CG", "~34F1")
        assert compact_entry["relay_callsign"] == "K5CG"
        assert compact_entry["target_callsign"] == "W1AW"
        assert compact_entry["snr"] == -16
        assert compact_entry["band"] == "20m"
        assert compact_entry["age_hours"] == 1
        assert compact_entry["direct"] is False
        tilde_entry = eng.vmail.handle_incoming_pathfinder_response("W0TRM", "~KL7QR|+05")
        assert tilde_entry["relay_callsign"] == "W0TRM"
        assert tilde_entry["target_callsign"] == "KL7QR"
        assert tilde_entry["snr"] == 5
        await eng.handle_modem_kiss_frame(build_emcomm_checkin_frame("W1AW"))
        assert len(eng.vmail.pathfinder_results) == 4
        assert any(r["relay_callsign"] == "W1AW" and r["direct"] is True and r["snr"] == -4 for r in eng.vmail.pathfinder_results)
        assert not any(r["relay_callsign"] == "AD0BF" for r in eng.vmail.pathfinder_results)

        # Verify automatic outbound VMail delivery (<VM:...>/<VMP:...> -> <VMA> -> <VMB:...><VME> -> <VMOK>)
        vm_out = eng.vmail.compose_vmail(
            to_callsign="W1AW",
            subject="Live Outbound Test",
            msg="Delivering VMail during QSO",
        )
        vm_park = eng.vmail.compose_vmail(
            to_callsign="KH7BR",
            via_callsign="W1AW",
            subject="Parked Relay Test",
            msg="Please relay to KH7BR",
        )
        await eng.modem.handle_control_line("CONNECTED K1ABC W1AW 500")
        assert eng.active_vmail_tx is None
        # Remote station sends its greeting first (VarAC v16.1.0 turn order) -> triggers compact handshake + VMail
        await eng.handle_modem_data_bytes(b"6 de<FC:W1AW> <R+05> <Q>")
        assert eng.active_vmail_tx is not None
        assert eng.active_vmail_tx[0]["guid"] == vm_waiting["guid"]
        # Peer confirms single-frame <SM> VMail delivery with <SMR> for first message, then second message
        await eng.handle_modem_data_bytes(b"<SMR>")
        assert eng.active_vmail_tx is not None
        assert eng.active_vmail_tx[0]["guid"] == vm_out["guid"]
        await eng.handle_modem_data_bytes(b"<SMR>")
        sent_list = eng.vmail.list_vmails(folder_id=2)
        assert any(m["guid"] == vm_waiting["guid"] for m in sent_list)
        assert any(m["guid"] == vm_out["guid"] for m in sent_list)

        # Peer advertises <S:V> (VMail parking allowed), queueing parked VMail via W1AW
        await eng.handle_modem_data_bytes(b"<S:BV>")
        assert eng.active_vmail_tx is not None
        assert eng.active_vmail_tx[0]["guid"] == vm_park["guid"]
        assert eng.active_vmail_tx[1] is True
        await eng.handle_modem_data_bytes(b"<SMR>")
        sent_after_park = eng.vmail.list_vmails(folder_id=2)
        assert any(m["guid"] == vm_park["guid"] for m in sent_after_park)

        push_res = await eng.push_waiting_vmails_in_active_session()
        assert push_res["queued"] == 0
        db.close()


@pytest.mark.asyncio
async def test_ping_turn_order_plain_text_and_qso_station_metadata() -> None:
    """Verifies outgoing/incoming Ping (-T) turn order, DataStream logging, and QSO rig/power metadata."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            rig="IC-705",
            power="5W",
            antenna="End-Fed",
            data_dir=tmpdir,
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        events: list[dict] = []

        async def broadcaster(ev: dict) -> None:
            events.append(ev)

        eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)

        # 1. Outgoing Ping (-T): caller must NOT transmit on CONNECTED (wait for remote SNR report first)
        await eng.initiate_connect("K0LLE", bandwidth=500, is_ping=True)
        await eng.modem.handle_control_line("CONNECTED K7NGS K0LLE-T 500")
        await asyncio.sleep(0)
        assert eng.outgoing_ping is True
        assert eng.incoming_ping is False
        assert eng.currently_sending == ""
        assert eng.in_queue == []
        assert eng._ping_timeout_task is not None and not eng._ping_timeout_task.done()

        # QSO record must capture configured rig/power/antenna rather than hardcoded defaults
        qso_rows = db.query_all("SELECT * FROM qso WHERE guid = ?", (eng.current_qso_guid,))
        assert len(qso_rows) == 1
        assert qso_rows[0]["my_rig"] == "IC-705"
        assert qso_rows[0]["my_power"] == "5W"
        assert qso_rows[0]["my_antenna"] == "End-Fed"
        assert qso_rows[0]["is_ping"] == 1

        # Remote responder sends its SNR report and plain-text greeting -> caller logs result and replies once
        await eng.modem.handle_control_line("SN -4.2")
        await eng.handle_modem_data_bytes(b"Welcome to K0LLE de<FC:K0LLE> <R-05> <S:BV><AWAY>")
        # Duplicate SNR frames must NOT trigger a second Ping reply
        await eng.handle_modem_data_bytes(b"<R-04>")
        await asyncio.sleep(0)
        assert eng.my_snr_report == "-04"
        assert eng.ping_reply_sent is True
        assert eng.disconnect_after_tx_empty is True
        assert eng._ping_timeout_task is None
        assert "<R-04>" in eng.currently_sending
        assert "<END>" not in eng.currently_sending
        assert eng.in_queue == []
        assert sum(1 for ev in events if ev["type"] == "ping_result") == 1
        assert any(ev["type"] == "ping_result" and ev["data"]["my_snr"] == "-05" for ev in events)

        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream ORDER BY id ASC")]
        assert any("[PING RESULT] K0LLE -> My SNR: -05 dB | His SNR: -04 dB" in e for e in ds_entries)
        assert any("[AWAY] K0LLE is in Away / Unattended mode" in e for e in ds_entries)
        assert not any("Welcome to K0LLE" in e for e in ds_entries)
        st_entries = [r["body"] for r in db.get_station_messages(partner_callsign="K0LLE")]
        assert any("Welcome to K0LLE" in b for b in st_entries)

        # Non-zero BUFFER updates must NOT disconnect or clear currently_sending; BUFFER 0 must trigger DISCONNECT
        await eng.modem.handle_control_line("BUFFER 26")
        assert eng.disconnect_after_tx_empty is True
        assert eng.currently_sending != ""
        assert "DISCONNECT" not in eng.modem.state.sent_commands

        await eng.modem.handle_control_line("BUFFER 0")
        assert eng.disconnect_after_tx_empty is False
        assert eng.currently_sending == ""
        assert "DISCONNECT" in eng.modem.state.sent_commands
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Incoming Ping (-T): responder transmits SNR reply immediately, never queues Welcome/profile, and disconnects on BUFFEREMPTY
        eng.modem.state.sent_commands.clear()
        await eng.modem.handle_control_line("SN +3.1")
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS-T 500")
        await asyncio.sleep(0)
        assert eng.incoming_ping is True
        assert eng.outgoing_ping is False
        assert "<R+03>" in eng.currently_sending
        assert "<N:" not in eng.currently_sending
        assert eng.in_queue == []
        assert not any("Welcome" in msg for msg in eng.in_queue)
        assert eng.disconnect_after_tx_empty is True
        await eng.modem.handle_control_line("BUFFEREMPTY")
        assert "DISCONNECT" in eng.modem.state.sent_commands
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Standard VARA BUFFER 0 must also advance the 2-stage outgoing queue (currently_sending -> in_queue)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"6 de<FC:W1AW> <R+05> <Q>")
        await eng.send_chat_message("Queued msg 1")
        await eng.send_chat_message("Queued msg 2")
        assert len(eng.in_queue) >= 2
        prev_sending = eng.currently_sending
        await eng.modem.handle_control_line("BUFFER 42")
        assert eng.currently_sending == prev_sending
        await eng.modem.handle_control_line("BUFFER 0")
        assert eng.currently_sending != prev_sending
        assert eng.currently_sending != ""
        await eng.modem.handle_control_line("DISCONNECTED")
        db.close()


@pytest.mark.asyncio
async def test_outgoing_connect_turn_order_compact_handshake_and_fallback() -> None:
    """Verifies normal outgoing connects wait for responder greeting, send compact handshake once, and fall back on timeout."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            name="Dan",
            qth="Newington, CT",
            rig="IC-705",
            power="5W",
            data_dir=tmpdir,
            auto_accept_qsy=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)

        # 1. Outgoing connect must wait quietly on CONNECTED (no immediate TX, no profile dump, no Welcome)
        await eng.initiate_connect("K6RKY", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS K6RKY 500")
        await asyncio.sleep(0)
        assert eng.outgoing_connection is True
        assert eng.outgoing_handshake_sent is False
        assert eng.currently_sending == ""
        assert eng.in_queue == []
        assert eng._outgoing_handshake_timeout_task is not None

        # Remote responder sends VarAC v16.1.0 length-framed greeting and live SN
        # Even concurrent greeting + fallback invocations must send the compact handshake strictly once
        sent_wire: list[str] = []
        orig_send_data = eng.modem.send_data

        async def capture_send_data(payload: bytes | str) -> int:
            if isinstance(payload, str):
                sent_wire.append(payload)
            return await orig_send_data(payload)

        eng.modem.send_data = capture_send_data  # type: ignore[method-assign]
        await eng.modem.handle_control_line("SN +9.1")
        # Pure `5 <AWQ>` on CF defers the outgoing handshake off CF so `<Q:N>` goes first (5/5 Windows captures)
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._deferred_awq_handshake is True
        assert eng.outgoing_handshake_sent is False
        assert eng._outgoing_handshake_timeout_task is None
        assert eng.currently_sending == ""
        assert eng.in_queue == []
        assert eng.partner_profile.get("away") is True
        assert eng.partner_profile.get("away_auto_qsy") is True
        assert eng.partner_profile.get("last_frame_length") == "5"

        # Concurrent flush via non-QSY inquiry + direct handshake call acquires `_handshake_lock`
        # and sends the handshake strictly once while atomically clearing `_deferred_awq_handshake`.
        _, direct_sent = await asyncio.gather(
            eng.send_remote_inquiry("snr"),
            eng._send_outgoing_handshake_once("K6RKY", eng.current_qso_guid),
        )
        assert direct_sent in (True, False)
        assert await eng._flush_deferred_awq_handshake() is False
        assert eng._deferred_awq_handshake is False
        assert eng.outgoing_handshake_sent is True
        assert eng.currently_sending == "<Q>"
        assert sent_wire.count("3 <Q>") == 1
        assert any("<R+09>" in m and "<N:" not in m and "<RIG:" not in m and "<Q>" not in m for m in eng.in_queue)
        assert "<SR>" in eng.in_queue
        await eng.handle_modem_data_bytes(b"3 <Q><GPS:DM79><VER:V16.1.0;VARA HF v4.8.9><LHE:W1AW|20m|-5|now><VRP:K6RKY:Hi:PARKED><INFOJ><Q:75><QSYR:14105750><QSYJ>")
        await asyncio.sleep(0)
        assert eng.partner_profile.get("last_frame_length") == "3"
        assert "<TL>" in eng.in_queue
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream ORDER BY id ASC")]
        assert any("[AWAY + AUTO-QSY] K6RKY" in e for e in ds_entries)
        assert any("[PEEK VMAIL] K6RKY" in e for e in ds_entries)
        assert any("[REJECTED] K6RKY" in e for e in ds_entries)
        assert not any(e in ("5", "3") for e in ds_entries)
        eng.modem.send_data = orig_send_data  # type: ignore[method-assign]
        await eng.modem.handle_control_line("DISCONNECTED")

        # 1b. Pure `5 <AWQ>` on CF with waiting VMail defers CF handshake, auto-proposes QSY Slot +1,
        # and delivers the waiting VMail cleanly once on the working slot
        eng.vmail.compose_vmail(to_callsign="K6RKY", subject="Test", msg="Body")
        await eng.initiate_connect("K6RKY", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS K6RKY 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._deferred_awq_handshake is True
        assert eng.outgoing_handshake_sent is False
        assert eng.pending_qsy_offer_hz == 14105750
        assert eng.pending_qsy_offer_direction == "outgoing"
        assert eng.currently_sending == "<Q:75>"
        # Attempting to accept your own outgoing QSY proposal raises ValueError
        with pytest.raises(ValueError, match="outgoing QSY"):
            await eng.respond_qsy(True)
        # Once partner accepts / we retune off CF, handshake flushes and VMail queues on Slot +1
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.outgoing_handshake_sent is True
        assert "<Q>" not in eng.in_queue
        assert any(m.startswith("de K7NGS <R") for m in eng.in_queue)
        assert not any("<VW>" in m or "<VMR>" in m for m in eng.in_queue)
        assert any("<SM><SBJ:Test><MSG:Body>" in m for m in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")
        for row in eng.vmail.list_vmails():
            eng.vmail.delete_vmail(row["guid"])

        # 1b-pre. Manual QSY proposed BEFORE `5 <AWQ>` arrives defers CF handshake AND auto-retunes when `5 <AWQ>` arrives
        eng.modem.state.control_connected = True
        eng._qsy_ptt_start_grace_sec = 0.0
        eng._qsy_post_ptt_settle_sec = 0.02
        eng._qsy_idle_settle_timeout_sec = 0.05
        eng._qsy_post_retune_settle_sec = 0.01
        eng._qsy_fallback_timeout_sec = 0.0
        await eng.initiate_connect("KK6QMS", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS KK6QMS 500")
        await eng.request_qsy(direction="up")
        assert eng._deferred_awq_handshake is True
        assert eng._outgoing_handshake_timeout_task is None
        assert eng.pending_qsy_offer_direction == "outgoing"
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._qsy_retune_task is not None
        await eng.modem.handle_control_line("BUFFER 0")
        await eng._qsy_retune_task
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.outgoing_handshake_sent is True
        eng.modem.state.control_connected = False
        await eng.modem.handle_control_line("DISCONNECTED")

        # 1c. Remote BBS list/get on CF flushes a deferred `<AWQ>` handshake before `<BLR>`/`<BG:...>`
        await eng.initiate_connect("K6RKY", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS K6RKY 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._deferred_awq_handshake is True
        await eng.request_remote_bbs_list()
        assert eng._deferred_awq_handshake is False
        assert eng.currently_sending == "<Q>"
        assert "<BLR>" in eng.in_queue
        await eng.request_remote_bbs_get("Welcome.txt")
        assert "<BG:Welcome.txt>" in eng.in_queue
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Fallback timeout fires if silent peer sends nothing on outgoing connect
        eng._outgoing_handshake_timeout_sec = 0.05
        await eng.initiate_connect("W0TRM", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W0TRM 500")
        fallback_task = eng._outgoing_handshake_timeout_task
        assert fallback_task is not None
        await fallback_task
        assert eng.outgoing_handshake_sent is True
        assert eng.currently_sending == "<Q>"
        assert any(m.startswith("de K7NGS <R") and "<N:" not in m for m in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Incoming normal connect responds with compact handshake + standalone `<Q>` + Welcome
        await eng.modem.handle_control_line("SN +4.0")
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        assert eng.outgoing_connection is False
        assert "<R+04>" in eng.currently_sending
        assert "<Q>" not in eng.currently_sending
        assert "<N:" not in eng.currently_sending
        assert "<Q>" in eng.in_queue
        assert any("Welcome W1AW" in msg for msg in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 4. Incoming normal connect while Away + Auto-QSY sends standalone `5 <AWQ>`
        cfg.away_enabled = True
        cfg.away_auto_qsy = True
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        assert eng.currently_sending == "<AWQ>"
        assert eng.outgoing_handshake_sent is True
        cfg.away_enabled = False
        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()



@pytest.mark.asyncio
async def test_outgoing_ping_snr_timeout_and_early_end() -> None:
    """Verifies outgoing Ping disconnects cleanly on missing SNR timeout or early remote <END>."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir)
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        events: list[dict] = []

        async def broadcaster(ev: dict) -> None:
            events.append(ev)

        eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
        eng._ping_snr_timeout_sec = 0.05

        # 1. Missing SNR report -> timeout fires and sends DISCONNECT
        await eng.initiate_connect("K0LLE", bandwidth=500, is_ping=True)
        await eng.modem.handle_control_line("CONNECTED K7NGS K0LLE-T 500")
        timeout_task = eng._ping_timeout_task
        assert timeout_task is not None
        await timeout_task
        assert "DISCONNECT" in eng.modem.state.sent_commands
        assert eng._ping_timeout_task is None
        assert any(ev["type"] == "ping_timeout" and ev["data"]["callsign"] == "K0LLE" for ev in events)
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream ORDER BY id ASC")]
        assert any("[PING RESULT] Timeout — no SNR report received from K0LLE" in e for e in ds_entries)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Remote sends <END> before any SNR report -> disconnects immediately and cancels timer
        eng.modem.state.sent_commands.clear()
        eng._ping_snr_timeout_sec = 10.0
        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=True)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW-T 500")
        early_task = eng._ping_timeout_task
        assert early_task is not None
        await eng.handle_modem_data_bytes(b"<END>")
        await asyncio.sleep(0)
        assert "DISCONNECT" in eng.modem.state.sent_commands
        assert early_task.cancelled() or early_task.done()
        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()



def test_configure_logging_is_idempotent_and_preserves_propagation() -> None:
    import logging
    from xarac.main import _configure_logging

    pkg_logger = logging.getLogger("xarac")
    _configure_logging()
    handler_count = len(pkg_logger.handlers)
    _configure_logging()
    assert handler_count >= 1
    assert len(pkg_logger.handlers) == handler_count
    assert pkg_logger.level <= logging.INFO
    assert pkg_logger.propagate is True


@pytest.mark.asyncio
async def test_qsy_handover_ptt_buffer_timing_and_fallback() -> None:
    """Verifies caller/responder QSY waits for PTT/BUFFER clear, preserves BW500, and falls back on silence."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir, auto_accept_qsy=False)
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        events: list[dict] = []

        async def broadcaster(ev: dict) -> None:
            events.append(ev)

        eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
        # Simulate live connected xara sockets with fast test timers
        eng.modem.state.control_connected = True
        eng.modem.state.data_connected = True
        eng._qsy_ptt_start_grace_sec = 0.25
        eng._qsy_ptt_wait_timeout_sec = 2.0
        eng._qsy_post_ptt_settle_sec = 0.02
        eng._qsy_idle_settle_timeout_sec = 0.5
        eng._qsy_post_retune_settle_sec = 0.02
        eng._qsy_confirm_deadband_sec = 0.0
        eng._qsy_buffer_wait_timeout_sec = 2.0
        eng._qsy_fallback_timeout_sec = 0.15

        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"3 <Q>de<FC:W1AW> <R+05>")
        # On Calling Frequency, send standalone `3 <Q>` followed by compact `de K7NGS <R±XX>`
        assert eng.currently_sending == "<Q>"
        assert any(m.startswith("de K7NGS <R") for m in eng.in_queue)
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        eng.modem.state.sent_commands.clear()

        # 1. Interactive (non-AWQ) caller sends direction="up" from CF -> emits decahertz <Q:75> (+750 Hz) and waits for <QSYR>
        qsy_req = await eng.request_qsy(direction="up")
        assert qsy_req["wire"] == "<Q:75>"
        assert qsy_req["pending_qsy_offer_hz"] == 14105750
        assert qsy_req["auto_qsy"] is False
        assert qsy_req["retune_pending"] is False
        await eng.modem.handle_control_line("BUFFER 0")
        assert eng._qsy_retune_task is None

        # Remote accepts with 6 <QSYR>; xara keys PTT ON ~10ms later to transmit c50 ACK
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        retune_task = eng._qsy_retune_task
        assert retune_task is not None
        assert eng.rig.state.frequency_hz == 14105000  # Must NOT retune immediately

        await asyncio.sleep(0.01)
        await eng.modem.handle_control_line("PTT ON")
        await asyncio.sleep(0.05)
        assert eng.rig.state.frequency_hz == 14105000  # Must stay on CF while c50 ACK transmits

        await eng.modem.handle_control_line("PTT OFF")
        await retune_task
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.slot == 1
        assert "BW2300" not in eng.modem.state.sent_commands
        assert eng.modem.state.bandwidth_hz == 500
        # Must send authentic VarAC v16.1.0 <TL> (Test Link) post-QSY probe on the new slot
        assert eng.currently_sending == "<TL>"

        # Post-QSY activity (SN from remote ACK on new slot) must cancel the fallback timer
        fb_task = eng._qsy_fallback_task
        assert fb_task is not None and not fb_task.done()
        await eng.modem.handle_control_line("SN +2.0")
        await eng.modem.handle_control_line("BUFFER 0")  # drains <TL>
        await asyncio.sleep(0.2)
        assert fb_task.cancelled() or fb_task.done()
        assert eng.rig.state.frequency_hz == 14105750

        # 2. If NO post-QSY activity arrives on the new slot, fallback timer restores pre-QSY frequency
        qsy_req2 = await eng.request_qsy(direction="up")
        assert qsy_req2["wire"] == "<Q:75>"
        assert qsy_req2["pending_qsy_offer_hz"] == 14106500
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        assert eng._qsy_retune_task is not None
        await eng.modem.handle_control_line("PTT ON")
        await eng.modem.handle_control_line("PTT OFF")
        await eng._qsy_retune_task
        assert eng.rig.state.frequency_hz == 14106500

        fb_task2 = eng._qsy_fallback_task
        assert fb_task2 is not None
        await fb_task2
        assert eng.rig.state.frequency_hz == 14105750
        assert any(
            ev["type"] == "qsy_fallback" and ev["data"]["restored_frequency_hz"] == 14105750
            for ev in events
        )
        await eng.modem.handle_control_line("BUFFER 0")

        # 3. Responder path: incoming 7 <Q:150> (+1500 Hz -> 14107250), respond_qsy(True) enqueues <QSYR> and waits for BUFFER 0 + PTT OFF
        await eng.handle_modem_data_bytes(b"7 <Q:150>")
        assert eng.pending_qsy_offer_hz == 14107250
        resp = await eng.respond_qsy(True)
        assert resp["accepted"] is True
        assert resp["retune_pending"] is True
        assert eng.currently_sending == "<QSYR>"
        assert eng.rig.state.frequency_hz == 14105750  # Must wait for <QSYR> TX + ACK

        await eng.modem.handle_control_line("PTT ON")
        await eng.modem.handle_control_line("PTT OFF")
        await asyncio.sleep(0.03)
        assert eng.rig.state.frequency_hz == 14105750  # Still waiting for BUFFER 0

        await eng.modem.handle_control_line("BUFFER 0")
        assert eng._qsy_retune_task is not None
        await eng._qsy_retune_task
        assert eng.rig.state.frequency_hz == 14107250
        assert "BW2300" not in eng.modem.state.sent_commands
        assert eng.modem.state.bandwidth_hz == 500
        # Cancel fallback via incoming <SQ> service inquiry on new slot (and verify <S:...> reply) + <TL> test link
        await eng.handle_modem_data_bytes(b"4 <SQ>4 <TL>")
        await asyncio.sleep(0)
        assert eng._qsy_fallback_task is None
        assert eng.currently_sending.startswith("<S:")
        await eng.modem.handle_control_line("BUFFER 0")

        # Incoming <QSYU> / <QSYD> step requests propose +750 Hz / -750 Hz, and explicit qsyu/qsyd/qsyi directions emit them
        await eng.handle_modem_data_bytes(b"6 <QSYU>")
        assert eng.pending_qsy_offer_hz == 14108000
        eng.pending_qsy_offer_hz = None
        await eng.handle_modem_data_bytes(b"6 <QSYD>")
        assert eng.pending_qsy_offer_hz == 14106500
        qsyu_res = await eng.request_qsy(direction="qsyu")
        assert qsyu_res["wire"] == "<QSYU>"
        assert qsyu_res["pending_qsy_offer_hz"] == 14108000
        qsyd_res = await eng.request_qsy(direction="qsyd")
        assert qsyd_res["wire"] == "<QSYD>"
        assert qsyd_res["pending_qsy_offer_hz"] == 14106500
        qsyi_res = await eng.request_qsy(slot=2, direction="qsyi")
        assert qsyi_res["wire"] == "<QSYI:14106500>"
        for _ in range(3):
            await eng.modem.handle_control_line("BUFFER 0")

        # 4. Graceful disconnect_session() on a live off-CF slot keeps the working frequency until xara emits DISCONNECTED
        eng.modem.state.sent_commands.clear()
        await eng.disconnect_session()
        disc_fb = eng._disconnect_fallback_task
        assert disc_fb is not None and not disc_fb.done()
        assert "DISCONNECT" in eng.modem.state.sent_commands
        assert "BW500" not in eng.modem.state.sent_commands
        assert eng.rig.state.frequency_hz == 14107250  # Must hold working slot while `<END>` + QRT drain
        await eng.modem.handle_control_line("DISCONNECTED")
        await asyncio.sleep(0)
        assert disc_fb.cancelled() or disc_fb.done()
        assert eng.rig.state.frequency_hz == 14105000
        assert "BW500" in eng.modem.state.sent_commands

        # 4b. If modem never emits DISCONNECTED, bounded fallback timer sends ABORT and restores CF
        eng._disconnect_fallback_timeout_sec = 0.05
        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.rig.set_frequency(14105750)
        eng.modem.state.sent_commands.clear()
        await eng.disconnect_session()
        fb_timeout_task = eng._disconnect_fallback_task
        assert fb_timeout_task is not None
        assert eng.rig.state.frequency_hz == 14105750
        await fb_timeout_task
        assert "ABORT" in eng.modem.state.sent_commands
        assert "BW500" in eng.modem.state.sent_commands
        assert eng.modem.state.link_state == "DISCONNECTED"
        assert eng.rig.state.frequency_hz == 14105000
        eng._disconnect_fallback_timeout_sec = 45.0

        # 4c. Live disconnected chat send raises ValueError (no bogus datastream row) and typing is a quiet no-op
        before_rows = len(db.query_all("SELECT id FROM datastream"))
        with pytest.raises(ValueError, match="Not connected to a station"):
            await eng.send_chat_message("Hello while disconnected")
        assert len(db.query_all("SELECT id FROM datastream")) == before_rows
        eng.modem.state.tx_buffer_bytes = 0
        await eng.send_typing_indicator()
        assert eng.modem.state.tx_buffer_bytes == 0

        # 5. Disconnecting while a deferred retune is waiting cancels cleanly and returns to CF
        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"3 <Q>de<FC:W1AW> <R+05>")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.request_qsy(slot=4)
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        await eng.modem.handle_control_line("PTT ON")
        pending_task = eng._qsy_retune_task
        assert pending_task is not None
        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.modem.handle_control_line("PTT OFF")
        await asyncio.sleep(0)
        assert pending_task.cancelled() or pending_task.done()
        assert eng.rig.state.frequency_hz == 14105000
        assert "BW500" in eng.modem.state.sent_commands
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_qsy_holds_calling_freq_through_vara_idle_sent_ptt_retries() -> None:
    """Verifies QSY holds the pre-QSY VFO across VARA c50/c21 PTT retries until a continuous quiet window passes."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir)
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)
        eng.modem.state.control_connected = True
        eng.modem.state.data_connected = True
        eng._qsy_ptt_start_grace_sec = 0.15
        eng._qsy_ptt_wait_timeout_sec = 1.0
        eng._qsy_post_ptt_settle_sec = 0.12
        eng._qsy_idle_settle_timeout_sec = 1.5
        eng._qsy_post_retune_settle_sec = 0.01
        eng._qsy_fallback_timeout_sec = 5.0

        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"3 <Q>de<FC:W1AW> <R+05>")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")

        await eng.request_qsy(direction="up")
        await eng.modem.handle_control_line("BUFFER 0")

        # Peer sends 6 <QSYR>; xara transmits first c50 ACK, remote misses it, so xara retries c50 at +0.05s (< 0.12s quiet)
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        retune_task = eng._qsy_retune_task
        assert retune_task is not None

        await eng.modem.handle_control_line("PTT ON")
        await asyncio.sleep(0.02)
        await eng.modem.handle_control_line("PTT OFF")
        await asyncio.sleep(0.05)
        assert eng.rig.state.frequency_hz == 14105000  # Still inside quiet window

        # Second c50 retry interrupts the quiet window -> must stay on 14105000 until second retry completes + full quiet window
        await eng.modem.handle_control_line("PTT ON")
        await asyncio.sleep(0.04)
        assert eng.rig.state.frequency_hz == 14105000
        await eng.modem.handle_control_line("PTT OFF")
        await asyncio.sleep(0.05)
        assert eng.rig.state.frequency_hz == 14105000  # Still waiting for full 0.12s quiet window

        # Permanent connected-mode BUSY ON (standard xara behavior) must NOT stall retune;
        # genuine incoming RX activity (SN / BITRATE RX) MUST hold 14105000 until quiet passes
        await eng.modem.handle_control_line("BUSY ON")
        await eng.modem.handle_control_line("SN +1.5")
        await asyncio.sleep(0.05)
        assert eng.rig.state.frequency_hz == 14105000  # Still inside 0.12s quiet window after SN
        await eng.modem.handle_control_line("BITRATE (5) 177 bps RX")
        await asyncio.sleep(0.05)
        assert eng.rig.state.frequency_hz == 14105000  # Reset quiet window on RX BITRATE

        # No further retries or RX (even while BUSY ON remains permanently True) -> retunes cleanly to 14105750 and sends <TL>
        await asyncio.wait_for(retune_task, timeout=0.6)
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.slot == 1
        assert eng.currently_sending == "<TL>"

        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_qsy_awq_auto_retune_decahertz_rejection_and_responder() -> None:
    """Verifies VarAC v16.1.0 <AWQ> immediate post-BUFFER-0 retune, <TL> probe, <QJO> abort, and <AWQ> responder."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir, auto_accept_qsy=False)
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)
        assert eng._qsy_post_ptt_settle_sec == pytest.approx(6.0)
        assert eng._qsy_idle_settle_timeout_sec == pytest.approx(15.0)
        eng.modem.state.control_connected = True
        eng.modem.state.data_connected = True
        eng._qsy_ptt_start_grace_sec = 0.05
        eng._qsy_ptt_wait_timeout_sec = 1.0
        eng._qsy_post_ptt_settle_sec = 0.06
        eng._qsy_idle_settle_timeout_sec = 1.0
        eng._qsy_post_retune_settle_sec = 0.01
        eng._qsy_confirm_deadband_sec = 0.0
        eng._qsy_buffer_wait_timeout_sec = 0.5
        eng._qsy_fallback_timeout_sec = 5.0

        # 1. Caller connecting to `<AWQ>` peer defers CF handshake so `<Q:75>` goes first, then auto-retunes & sends `<TL>` + deferred handshake
        await eng.initiate_connect("KH7JF", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS KH7JF 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._deferred_awq_handshake is True
        assert eng.currently_sending == ""
        assert eng.in_queue == []

        qsy_req = await eng.request_qsy(slot=1)
        assert qsy_req["wire"] == "<Q:75>"
        assert qsy_req["auto_qsy"] is True
        assert qsy_req["retune_pending"] is True
        assert eng.currently_sending == "<Q:75>"  # Very first caller frame on CF (matches 5/5 Windows captures)
        assert eng.in_queue == []
        retune_task = eng._qsy_retune_task
        assert retune_task is not None
        assert eng.rig.state.frequency_hz == 14105000  # Waiting for BUFFER 0

        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("PTT ON")
        await asyncio.sleep(0.02)
        assert eng.rig.state.frequency_hz == 14105000  # Still holding CF during c21 PTT
        await eng.modem.handle_control_line("PTT OFF")
        await retune_task
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.slot == 1
        assert eng.pending_qsy_offer_hz is None
        assert eng.currently_sending == "<TL>"
        assert eng._deferred_awq_handshake is False
        assert eng.outgoing_handshake_sent is True
        assert "<Q>" not in eng.in_queue
        assert eng.in_queue[0].startswith("de K7NGS <R")

        # Remote peer sends 6 <QSYR> ON the new working slot -> confirms QSY & cancels fallback timer without re-retuning
        fb_task = eng._qsy_fallback_task
        assert fb_task is not None and not fb_task.done()
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        await asyncio.sleep(0)
        assert fb_task.cancelled() or fb_task.done()
        assert eng._qsy_retune_task is None
        assert eng.rig.state.frequency_hz == 14105750
        await eng.modem.handle_control_line("BUFFER 0")  # drains <TL>
        await eng.modem.handle_control_line("BUFFER 0")  # drains de K7NGS <R±XX>

        # 2. If <AWQ> peer replies 5 <QJO> during the quiet window, pending auto-retune aborts cleanly
        qsy_neg = await eng.request_qsy(slot=-1)
        assert qsy_neg["wire"] == "<Q:-150>"  # 14104250 - 14105750 = -1500 Hz = -150 decahertz
        reject_task = eng._qsy_retune_task
        assert reject_task is not None
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUSY ON")
        await eng.handle_modem_data_bytes(b"5 <QJO>")
        await eng.modem.handle_control_line("BUSY OFF")
        await asyncio.sleep(0)
        assert reject_task.cancelled() or reject_task.done()
        assert eng.rig.state.frequency_hz == 14105750

        # 3. Early <QSYR> arriving on CF while <AWQ> retune task is already running logs confirmation without double-scheduling
        qsy_s4 = await eng.request_qsy(slot=4)
        assert qsy_s4["wire"] == "<Q:225>"  # 14108000 - 14105750 = +2250 Hz
        early_task = eng._qsy_retune_task
        assert early_task is not None
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        assert eng._qsy_retune_task is early_task
        await eng.modem.handle_control_line("BUFFER 0")
        await early_task
        assert eng.rig.state.frequency_hz == 14108000
        await eng.modem.handle_control_line("BUFFER 0")

        # 4. If BUFFER 0 never arrives before timeout, <AWQ> auto-retune aborts cleanly and clears stale pending_qsy_offer_hz
        eng._qsy_buffer_wait_timeout_sec = 0.04
        await eng.request_qsy(slot=1)
        timeout_task = eng._qsy_retune_task
        assert timeout_task is not None
        await timeout_task
        assert eng.rig.state.frequency_hz == 14108000
        assert eng.pending_qsy_offer_hz is None
        await eng.modem.handle_control_line("BUFFER 0")

        # 4b. Queued handshake frame ahead of <Q:N> resets per-frame BUFFER 0 budget when it drains
        eng._qsy_buffer_wait_timeout_sec = 0.08
        await eng.enqueue_wire_payload("de<FC:K7NGS> <R-08> <S:ABEV>")
        await eng.request_qsy(slot=1)
        queued_task = eng._qsy_retune_task
        assert queued_task is not None
        await asyncio.sleep(0.05)  # Handshake takes >50% of per-frame budget
        await eng.modem.handle_control_line("BUFFER 0")  # Advances to <Q:-225>, resetting timer!
        await asyncio.sleep(0.05)  # Total 0.10s > 0.08s single-frame budget, but < 0.08s since <Q:-225> started
        await eng.modem.handle_control_line("BUFFER 0")  # Drains <Q:-225>
        await queued_task
        assert eng.rig.state.frequency_hz == 14105750
        await eng.modem.handle_control_line("DISCONNECTED")

        # 5. Responder in Away + Auto-QSY mode auto-accepts incoming 7 <Q:300> (+3000 Hz) and sends <QSYR> on new slot
        cfg.away_enabled = True
        cfg.away_auto_qsy = True
        eng._qsy_buffer_wait_timeout_sec = 0.5
        await eng.modem.handle_control_line("CONNECTED K6IXY K7NGS 500")
        assert eng.currently_sending == "<AWQ>"
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"7 <Q:300>")
        resp_task = eng._qsy_retune_task
        assert resp_task is not None
        await eng.modem.handle_control_line("PTT ON")
        await eng.modem.handle_control_line("PTT OFF")
        await resp_task
        assert eng.rig.state.frequency_hz == 14108000
        assert eng.rig.state.slot == 4
        assert eng.currently_sending == "<QSYR>"
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"4 <TL>")
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream ORDER BY id ASC")]
        assert any("[QSY CONFIRMED]" in e for e in ds_entries)
        assert any("[TEST LINK] K6IXY" in e for e in ds_entries)

        # Offline immediate auto-QSY responder path (control_connected=False)
        await eng.modem.handle_control_line("DISCONNECTED")
        eng.modem.state.control_connected = False
        eng.modem.state.data_connected = False
        await eng.modem.handle_control_line("CONNECTED AK6ST K7NGS 500")
        eng.currently_sending = ""
        await eng.handle_modem_data_bytes(b"7 <Q:-75>")
        assert eng.rig.state.frequency_hz == 14104250
        assert eng.currently_sending == "<QSYR>"
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_file_vmail_bbs_and_session_edge_cases() -> None:
    """Covers edge cases across FileTransferAndBbsEngine, VMailEngine, and XaracSessionEngine."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            data_dir=tmpdir,
            bbs_enabled=False,
            allow_info_inquire=False,
            allow_last_heard_peeking=False,
            allow_emcomm_peeking=False,
            allow_vmail_peeking=False,
            auto_accept_qsy=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)

        # 1. FileTransfer & BBS edge cases
        assert eng.files.build_sfb_chunks() == []
        assert eng.files.complete_outbound() == {}
        assert eng.files.respond_size_gate(False) == "<SFAB>"
        assert eng.files.append_incoming_chunk(b"abc") == (False, "", None)
        eng.files.handle_incoming_offer("big.bin", 100000)
        assert eng.files.respond_size_gate(False) == "<SFAB>"
        assert eng.files.active_rx is None
        eng.files.handle_incoming_offer("part.bin", 10)
        assert eng.files.append_incoming_chunk(b"1234")[0] is False
        assert eng.files.build_bbs_list_wire_response() == "<BLJ>"
        assert eng.files.handle_bbs_get_request("missing.txt")[0] is False
        cfg.bbs_enabled = True
        assert eng.files.handle_bbs_get_request("missing.txt")[0] is False
        assert eng.files.parse_remote_bbs_list(";a.txt|12|2026-11-25;") == [
            {"filename": "a.txt", "size": 12, "modified": "2026-11-25"}
        ]
        # Windows VarAC v16.1.0 `\r\n`-delimited `filename|YYYY-MM-DD|size` BBS catalogs (live-captured from N5YYF)
        n5yyf_catalog = eng.files.parse_remote_bbs_list(
            "VarAC Academy Is more than a cert.txt|2026-02-18|3847\r\nWelcome.txt|2026-02-14|44\r\n"
        )
        assert n5yyf_catalog == [
            {"filename": "VarAC Academy Is more than a cert.txt", "size": 3847, "modified": "2026-02-18"},
            {"filename": "Welcome.txt", "size": 44, "modified": "2026-02-14"},
        ]
        assert eng.files.build_bbs_list_wire_response() == "<BL:No file>"
        eng.files.save_local_bbs_file("Welcome Note.txt", b"Hello from K7NGS BBS!\n")
        bbs_wire = eng.files.build_bbs_list_wire_response()
        assert bbs_wire.startswith("<BL:Welcome Note.txt|") and "|22\r\n>" in bbs_wire

        # End-to-end Windows VarAC v16.1.0 `<SF:name.VarAC_gzip|size|md5>` + length-prefixed Base64 `<SFB>` RX + MD5 mismatch
        import gzip
        import hashlib

        plain_welcome = b"Welcome to N5YYF VarAC BBS in New Mexico 73!"
        gz_welcome = gzip.compress(plain_welcome, compresslevel=6)
        gz_md5 = hashlib.md5(gz_welcome, usedforsecurity=False).hexdigest().upper()
        sf_hdr = f"<SF:Welcome.txt.VarAC_gzip|{len(gz_welcome)}|{gz_md5}>"
        sf_hdr_framed = f"{len(sf_hdr)} {sf_hdr}".encode("ascii")
        sfb_body = "<SFB>" + base64.b64encode(gz_welcome).decode("ascii")
        sfb_framed = f"{len(sfb_body)} {sfb_body}".encode("ascii")
        await eng.modem.handle_control_line("CONNECTED K7NGS N5YYF 500")
        await eng.handle_modem_data_bytes(sf_hdr_framed)
        assert eng.files.active_rx is not None
        assert eng.files.active_rx.filename == "Welcome.txt"
        assert eng.files.active_rx.base64_framed is True
        # Split `<SFB>` payload across 2 packets like real 500 Hz HF frames
        await eng.handle_modem_data_bytes(sfb_framed[:30])
        assert eng.files.active_rx is not None
        await eng.handle_modem_data_bytes(sfb_framed[30:])
        assert eng.files.active_rx is None
        saved_welcome = os.path.join(eng.files.files_dir, "Welcome.txt")
        assert os.path.isfile(saved_welcome)
        with open(saved_welcome, "rb") as f:
            assert f.read() == plain_welcome
        # Bad MD5 rejects with <SFFA> and bad gzip rejects with <SFFA>
        bad_hdr = f"<SF:bad.txt.VarAC_gzip|{len(gz_welcome)}|00000000000000000000000000000000>"
        await eng.handle_modem_data_bytes(f"{len(bad_hdr)} {bad_hdr}".encode("ascii"))
        await eng.handle_modem_data_bytes(sfb_framed)
        assert eng.files.active_rx is None
        assert eng.files.history[-1]["status"] == "ERROR"
        corrupt_hdr = "<SF:corrupt.txt.VarAC_gzip|8|AABBCCDD>"
        await eng.handle_modem_data_bytes(f"{len(corrupt_hdr)} {corrupt_hdr}".encode("ascii"))
        bad_gz_body = "<SFB>" + base64.b64encode(b"NOT_GZIP").decode("ascii")
        await eng.handle_modem_data_bytes(f"{len(bad_gz_body)} {bad_gz_body}".encode("ascii"))
        assert eng.files.history[-1]["status"] == "ERROR"
        await eng.modem.handle_control_line("DISCONNECTED")

        # Windows VarAC v16.1.0 empty-BBS sentinels (<BL:No file>) must resolve to an empty catalog,
        # while valid piped entries whose filenames contain sentinel words are preserved.
        assert eng.files.parse_remote_bbs_list("No file") == []
        assert eng.files.parse_remote_bbs_list("NO FILES; ") == []
        assert eng.files.parse_remote_bbs_list("empty|100|2026-11-26;empty.txt|200|2026-11-26") == [
            {"filename": "empty", "size": 100, "modified": "2026-11-26"},
            {"filename": "empty.txt", "size": 200, "modified": "2026-11-26"},
        ]

        # Live disconnected DATA socket must never leak stale payloads into the next connection
        eng.modem.state.data_connected = True
        eng.modem.state.link_state = "DISCONNECTED"
        eng.currently_sending = ""
        eng.in_queue.clear()
        await eng.enqueue_wire_payload("<BLR>")
        assert eng.currently_sending == ""
        assert await eng.send_wire_text("<BLR>") == 0
        eng.modem.state.data_connected = False

        # <IE> idle-timeout marker logs cleanly to DataStream
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"4 <IE>")
        ie_rows = db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%IDLE TIMEOUT%'")
        assert len(ie_rows) == 1
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. VMail edge cases (<EG><TO:...>, <RA>, parking deletion, throttle, pathfinder miss, <VRPJ>, <VRP:>)
        vm_email = eng.vmail.compose_vmail(
            to_callsign="W1AW",
            subject="Email GW",
            msg="Hello email",
            recipient_email="test@example.org",
            is_raw_email=True,
        )
        frames = eng.vmail.build_outbound_vmail_wire_frames(vm_email)
        assert frames[0].startswith("<SM><TME:")
        assert "><TO:TEST@EXAMPLE.ORG><SBJ:Email GW><MSG:Hello email><EG><RA>" in frames[0]
        eng.vmail.mark_vmail_delivered("nonexistent-guid")

        parked = eng.vmail.receive_incoming_vmail("park-1,W1AW,K2XYZ,Parked Subj", "Body", is_park=True)
        assert parked["folder_id"] == 4
        eng.vmail.mark_vmail_delivered("park-1")
        assert eng.vmail.list_vmails(folder_id=4) == []

        assert eng.vmail.check_and_build_relay_notification("NOBODY") is None
        # Email-GW-only VMail does not emit KISS <SMP> relay notification
        assert eng.vmail.check_and_build_relay_notification("W1AW", throttle_sec=1200) is None
        eng.vmail.compose_vmail(to_callsign="W1AW", subject="Direct VMail", msg="For W1AW")
        assert eng.vmail.check_and_build_relay_notification("W1AW", throttle_sec=1200) is not None
        assert eng.vmail.check_and_build_relay_notification("W1AW", throttle_sec=1200) is None
        assert eng.vmail.handle_incoming_pathfinder_query("K1REQ", "NOONE") is None

        assert eng.vmail.build_vmail_peek_response("K7NGS") == "<VRPJ>"
        cfg.allow_vmail_peeking = True
        peek_resp = eng.vmail.build_vmail_peek_response("K7NGS")
        assert peek_resp.startswith("<VRP:") and "Email GW:PARKED" in peek_resp

        # 3. SessionEngine edge cases: blocked contact, privacy rejects, QSY collision/OOR, C4, CQ wait expiry
        db.upsert_contact("BLOCK1", is_blocked=1)
        await eng.modem.handle_control_line("CONNECTED BLOCK1 K7NGS 500")
        assert "DISCONNECT" in eng.modem.state.sent_commands
        await eng.modem.handle_control_line("DISCONNECTED")

        # Privacy rejections (<INFOJ>, <LHJ>, <LCJ>), QSY out-of-range (<QJO>), decahertz offset (+150 = +1500 Hz), <SMR>/<SMJ>
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        await eng.handle_modem_data_bytes(b"<INFO><LHR><LHC:NOONE><LCR><Q:+50000><Q:150><SM><SMJ>")
        assert eng.pending_qsy_offer_hz == 14106500
        # Double-QSY collision guard (K7NGS < W1AW skips incoming offer within 10s)
        await eng.request_qsy(direction="down")
        assert eng.pending_qsy_offer_hz == 14104250
        await eng._handle_incoming_qsy_request(14105750, "W1AW")
        assert eng.pending_qsy_offer_hz == 14104250

        # Respond verbose SNR decline & Connect-4 game lifecycle
        await eng.respond_verbose_snr(False)
        assert eng.verbose_snr_active is False
        await eng.rig.set_slot(1)
        c4 = await eng.perform_game_action("invite", game_type="C4")
        assert len(c4["board"]) == 42
        await eng.perform_game_action("accept", game_type="C4")
        await eng.perform_game_action("rematch", game_type="C4")
        await eng.perform_game_action("reject", game_type="C4")

        # Fallback timer safely handles fallback_hz=None without raising
        eng._qsy_fallback_timeout_sec = 0.01
        await eng._wait_for_qsy_fallback(
            target_hz=14105750,
            fallback_hz=None,
            partner_call="W1AW",
            expected_qso_guid=eng.current_qso_guid,
        )

        # Disconnect & CQ slot wait expiry returns to CF during telemetry tick
        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.rig.set_slot(2)
        eng.cq_slot_wait_until = 1.0  # already elapsed
        await eng._telemetry_tick_once()
        assert eng.rig.state.on_calling_freq is True

        # apply_config_updates CF change & invalid error, plus reconnect_backends
        await eng.apply_config_updates({"rigctld_default_cf_hz": 7105000})
        assert eng.rig.state.frequency_hz == 7105000
        with pytest.raises(ValueError):
            await eng.apply_config_updates({"rigctld_port": "invalid"})
        rec = await eng.reconnect_backends()
        assert "status" in rec

        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_autoband_psk_email_gateway_and_ai_gateway_in_session_engine() -> None:
    """Verifies live Auto-Band safety interlocks, Multi-Band Scanner tick, Postfix VMail relay, and AI Gateway."""
    import httpx

    class _FakeResp:
        def __init__(self, status_code: int, json_data: dict) -> None:
            self.status_code = status_code
            self._data = json_data
            self.text = "OK"

        def json(self) -> dict:
            return self._data

    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            email="n0call@example.org",
            data_dir=tmpdir,
            grid_buster_url="http://gb.test",
            grid_buster_log_enabled=False,
            auto_band_enabled=False,
            auto_band_allowed=["20m", "15m"],
            auto_band_cooldown_sec=30,
            email_gateway_enabled=False,
            smtp_host="postfix.test",
            smtp_port=25,
            ai_gateway_enabled=False,
            ai_gateway_url="http://ai.test:43411",
            ai_model_name="qwen3.5:0.8b",
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        eng = XaracSessionEngine(config=cfg, db=db)

        # 1. Auto-Band OFF never changes band even with strong 15m PSKReporter VarAC spots
        eng.scheduler.update_psk_corridor_data(
            {
                "ok": True,
                "my_grid": "CN86",
                "summary": {
                    "40m": {"count": 15, "avg_distance": 3500, "wanted_count": 4},
                    "15m": {"count": 6, "avg_distance": 3200, "wanted_count": 2},
                    "20m": {"count": 0, "avg_distance": 0, "wanted_count": 0},
                },
                "spots": [],
            }
        )
        eng._last_psk_poll_ts = 9_999_999_999.0
        await eng._telemetry_tick_once()
        assert eng.rig.state.band == "20m"

        # 2. Enable Auto-Band -> switches cleanly to 15m (never 40m since 40m is not in auto_band_allowed!)
        cfg.auto_band_enabled = True
        eng._last_qso_or_manual_tune_ts = 0.0
        eng._last_autoband_eval_ts = 0.0
        await eng._telemetry_tick_once()
        assert eng.rig.state.band == "15m"
        assert eng.rig.state.frequency_hz == 21105000

        # 3. Multi-Band Scanner steps through allowed frequencies when active & idle
        eng.scheduler.update_scheduler([], [14105000, 7105000, 21105000], scan_interval_sec=5, busy_hold_sec=5, send_beacon_on_step=True)
        eng.scheduler.set_scanner_active(True)
        eng._last_scanner_step_ts = 0.0
        eng._busy_hold_until_ts = 0.0
        await eng._telemetry_tick_once()
        assert eng.rig.state.frequency_hz == 14105000
        eng.scheduler.set_scanner_active(False)

        # 4. Inbound Email Gateway & AI Gateway when disabled -> <EJ> and <AIJ>
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        sent_payloads: list[str] = []
        orig_send_wire = eng.send_wire_text

        async def cap_wire(payload: str) -> int:
            sent_payloads.append(payload)
            return await orig_send_wire(payload)

        eng.send_wire_text = cap_wire  # type: ignore[method-assign]
        await eng.handle_modem_data_bytes(b"<EG><EGA><C:id=1|AI: Status?>")
        for _ in range(5):
            await eng.modem.handle_control_line("BUFFER 0")
        assert any("<EJ>" in p for p in sent_payloads)
        assert any("<AIJ>" in p for p in sent_payloads)

        # 5. Enable Postfix Email Gateway & AI Gateway -> <ER>, <EG:email>, SMTP delivery, <AIL> + AI reply
        cfg.email_gateway_enabled = True
        cfg.ai_gateway_enabled = True
        sent_payloads.clear()
        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp
        fake_smtp.ehlo.return_value = (250, b"postfix.test")

        async def fake_ai_post(_self, _url: str, **_kw):
            return _FakeResp(200, {"choices": [{"message": {"content": "<think>plan</think>20m conditions look great!"}}]})

        with patch("smtplib.SMTP", return_value=fake_smtp), patch.object(httpx.AsyncClient, "post", new=fake_ai_post):
            await eng.handle_modem_data_bytes(
                b"<EG><EGA><VM:vm-smtp-1,W1AW,K7NGS,Net Report><RE:op@example.org><RA><VMB:All stations green><VME><EF>"
            )
            fake_smtp.send_message.assert_called_once()
            await eng.handle_modem_data_bytes(b"AI: How is 20m?")
            assert any("20m conditions look great!" in m for m in [eng.currently_sending, *eng.in_queue, *sent_payloads])

        # 6. Local BBS save/delete/size limit checks
        saved = eng.files.save_local_bbs_file("net_plan.txt", b"Net starts at 0200 UTC")
        assert saved["filename"] == "net_plan.txt"
        assert eng.files.get_local_bbs_file_path("net_plan.txt") is not None
        with pytest.raises(ValueError):
            eng.files.save_local_bbs_file("empty.txt", b"")
        with pytest.raises(ValueError):
            eng.files.save_local_bbs_file("big.bin", b"x" * 64, max_size_bytes=32)
        assert eng.files.delete_local_bbs_file("net_plan.txt") is True

        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()



@pytest.mark.asyncio
async def test_outgoing_handshake_rx_grace_wrong_event_and_offline_wavelog_guard() -> None:
    """Verifies extended handshake deferral during active RX, WRONG connect recovery, and offline Wavelog guard."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            data_dir=tmpdir,
            grid_buster_url="http://gb.test",
            grid_buster_log_enabled=True,
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        events: list[dict] = []

        async def broadcaster(ev: dict) -> None:
            events.append(ev)

        eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
        assert eng._outgoing_handshake_timeout_sec == 30.0

        # 1. WRONG during CONNECTING reverts link_state, clears outgoing_ping, logs warning, emits modem_wrong
        await eng.initiate_connect("N8CMB", bandwidth=500, is_ping=True)
        assert eng.modem.state.link_state == "CONNECTING"
        assert eng.outgoing_ping is True
        await eng.modem.handle_control_line("WRONG")
        assert eng.modem.state.link_state == "DISCONNECTED"
        assert eng.outgoing_ping is False
        assert any(e["type"] == "modem_wrong" for e in events)
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream ORDER BY id ASC")]
        assert any("WRONG" in e for e in ds_entries)

        # 2. Outgoing handshake timeout defers while partner RX is active (BUSY ON / recent SN)
        eng._outgoing_handshake_timeout_sec = 0.04
        eng._outgoing_handshake_rx_grace_sec = 0.25
        eng._outgoing_handshake_rx_recent_sec = 0.5
        await eng.initiate_connect("N8CMB", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS N8CMB 500")
        await eng.modem.handle_control_line("BUSY ON")
        await eng.modem.handle_control_line("SN +4.1")
        # Wait past primary timeout (0.04s) while partner is actively transmitting its opening frame
        await asyncio.sleep(0.08)
        assert eng.outgoing_handshake_sent is False
        # Partner finishes its opening frame -> our compact handshake sends cleanly without premature Break
        await eng.modem.handle_control_line("BUSY OFF")
        await eng.handle_modem_data_bytes(b"3 <Q>")
        assert eng.outgoing_handshake_sent is True
        assert eng._outgoing_handshake_timeout_task is None

        # 3. Auto-log on disconnect: OFF by default, and even when enabled requires live modem + non-Away + two-way chat
        with patch.object(eng.integrations, "push_qso_to_grid_buster", new_callable=AsyncMock) as mock_push:
            # 3a. Offline/simulated session never auto-pushes
            eng.modem.state.control_connected = False
            await eng.modem.handle_control_line("DISCONNECTED")
            mock_push.assert_not_awaited()

            # 3b. Default (grid_buster_auto_log_on_disconnect=False) never auto-pushes even on live disconnect
            assert eng.config.grid_buster_auto_log_on_disconnect is False
            eng.modem.state.control_connected = True
            await eng.modem.handle_control_line("CONNECTED K7NGS WB5KUO 500")
            await eng.send_chat_message("Hi WB5KUO")
            await eng.handle_modem_data_bytes(b"<C:id=r1|Hi K7NGS>")
            await eng.modem.handle_control_line("DISCONNECTED")
            mock_push.assert_not_awaited()

            # 3c. Even with auto-log enabled, zero-chat (VMail/BBS/aborted) and Away sessions NEVER auto-push
            eng.config.grid_buster_auto_log_on_disconnect = True
            await eng.modem.handle_control_line("CONNECTED K7NGS KK6QMS 500")
            await eng.modem.handle_control_line("DISCONNECTED")
            mock_push.assert_not_awaited()

            await eng.modem.handle_control_line("CONNECTED K7NGS KK6QMS 500")
            await eng.handle_modem_data_bytes(b"5 <AWQ>")
            await eng.send_chat_message("Automated test")
            await eng.handle_modem_data_bytes(b"<C:id=r2|Away reply>")
            await eng.modem.handle_control_line("DISCONNECTED")
            mock_push.assert_not_awaited()

            # 3d. Explicit auto-log ON + live modem + neither Away + two-way chat DOES auto-push once
            eng.config.away_enabled = False
            await eng.modem.handle_control_line("CONNECTED K7NGS WB5KUO 500")
            await eng.send_chat_message("Hello WB5KUO de K7NGS")
            await eng.handle_modem_data_bytes(b"<C:id=r3|Hello Dan!>")
            await eng.modem.handle_control_line("DISCONNECTED")
            mock_push.assert_awaited_once()
            eng.config.grid_buster_auto_log_on_disconnect = False

        # 4. If channel stays BUSY on connect_station, initiate_connect resets state cleanly and propagates ValueError
        eng.modem.connect_lbt_timeout_sec = 0.03
        await eng.modem.handle_control_line("BUSY ON")
        with pytest.raises(ValueError, match="Channel remained BUSY"):
            await eng.initiate_connect("WB5KUO", bandwidth=500, is_ping=True)
        assert eng.outgoing_ping is False
        assert eng.outgoing_connection is False
        assert eng.current_qso_guid == ""
        assert eng.modem.state.link_state == "DISCONNECTED"

        # 5. Grace-period expiry clears _last_rx_activity_ts and sends fallback handshake cleanly
        eng._outgoing_handshake_timeout_sec = 0.02
        eng._outgoing_handshake_rx_grace_sec = 0.04
        eng._outgoing_handshake_rx_recent_sec = 5.0
        await eng.modem.handle_control_line("BUSY OFF")
        await eng.modem.handle_control_line("CONNECTED K7NGS KE4ZV 500")
        await eng.modem.handle_control_line("SN +2.0")
        grace_task = eng._outgoing_handshake_timeout_task
        assert grace_task is not None
        await grace_task
        assert eng._last_rx_activity_ts == 0.0
        assert eng.outgoing_handshake_sent is True
        await eng.modem.handle_control_line("DISCONNECTED")

        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_live_varac_sm_vmail_rx_tx_and_info_profile_interop() -> None:
    """Verifies real VarAC v16.1.0 <SM><SBJ:...><MSG:...> VMail RX/TX and <INFO> profile interop."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            name="Dan",
            qth="Newington, CT",
            email="n0call@winlink.org",
            rig="IC-705",
            power="80w",
            antenna="Polish Cobweb",
            age="",
            profession="Engineering",
            hobbies="Amateur Radio, Linux",
            data_dir=tmpdir,
            allow_info_inquire=True,
            vmail_parking_enabled=True,
            email_gateway_enabled=False,
        )
        db = XaracDatabase(f"{tmpdir}/VarAC.db")
        eng = XaracSessionEngine(cfg, db)
        sent_data: list[str] = []

        async def _fake_send_data(payload: str | bytes) -> int:
            raw = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
            sent_data.append(raw)
            return len(raw)

        eng.modem.send_data = _fake_send_data  # type: ignore[method-assign]
        await eng.modem.handle_control_line("CONNECTED KK6QMS K7NGS 500")
        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()

        # 1. Exact live KK6QMS incoming VMail frame -> saved in Inbox, <SMR> sent back
        live_sm = (
            b"134 <SM><SBJ:great sig>"
            b"<MSG:Grat sig into Joshua Tree today. Your info only lists a grid square. "
            b"73 and happy holidays\r\nClifford - KK6QMS>"
        )
        await eng.handle_modem_data_bytes(live_sm)
        inbox = eng.vmail.list_vmails(folder_id=1)
        assert len(inbox) == 1
        assert inbox[0]["from_callsign"] == "KK6QMS"
        assert inbox[0]["to_callsign"] == "K7NGS"
        assert inbox[0]["subject"] == "great sig"
        assert "Joshua Tree today." in inbox[0]["msg"]
        assert "\nClifford - KK6QMS" in inbox[0]["msg"]
        assert "\r" not in inbox[0]["msg"]
        assert any("<SMR>" in frame for frame in sent_data)
        rx_ds = db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[VMAIL RX]%'")
        assert any("great sig" in r["entry"] for r in rx_ds)

        # 2. Parked VMail accepted when parking enabled, rejected with <SMJ> when disabled
        sent_data.clear()
        eng.currently_sending = ""
        await eng.handle_modem_data_bytes(b"<SM><TO:K6RKY><FRM:W1AW><VIA:K7NGS><SBJ:Relay><MSG:Hi > 10dB>")
        parked = eng.vmail.list_vmails(folder_id=4)
        assert len(parked) == 1
        assert parked[0]["from_callsign"] == "W1AW"
        assert parked[0]["to_callsign"] == "K6RKY"
        assert parked[0]["via_callsign"] == "K7NGS"
        assert parked[0]["msg"] == "Hi > 10dB"
        assert any("<SMR>" in frame for frame in sent_data)

        cfg.vmail_parking_enabled = False
        sent_data.clear()
        eng.currently_sending = ""
        await eng.handle_modem_data_bytes(b"<SM><TO:N0CALL><FRM:W1AW><SBJ:NoPark><MSG:Denied>")
        assert any("<SMJ>" in frame for frame in sent_data)
        assert len(eng.vmail.list_vmails(folder_id=4)) == 1

        # 3. Email-gateway VMail rejected with <EJ> when gateway disabled
        sent_data.clear()
        eng.currently_sending = ""
        await eng.handle_modem_data_bytes(b"<SM><RE:op@example.org><RA><SBJ:Email><MSG:Body>")
        assert any("<EJ>" in frame for frame in sent_data)

        # 4. Outbound VMail rejected by peer (<SMJ>) stays in Outbox and logs [VMAIL REJECTED]
        vm_rej = eng.vmail.compose_vmail(to_callsign="KK6QMS", subject="Reject Test", msg="Hello\nLine 2")
        sent_data.clear()
        eng.currently_sending = ""
        push_res = await eng.push_waiting_vmails_in_active_session()
        assert push_res["queued"] == 1
        assert any("<SM><SBJ:Reject Test><MSG:Hello\r\nLine 2>" in frame for frame in sent_data)
        await eng.handle_modem_data_bytes(b"<SMJ>")
        assert eng.active_vmail_tx is None
        assert any(m["guid"] == vm_rej["guid"] for m in eng.vmail.list_vmails(folder_id=3))
        assert db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[VMAIL REJECTED]%'")

        # 5. Inbound <INFO> query returns real VarAC v16.1.0 format (<NAME:...><QTH:...><LOC:...><EM:...> + RIG/PWR/ANT lines)
        sent_data.clear()
        eng.currently_sending = ""
        await eng.handle_modem_data_bytes(b"6 <INFO>")
        assert sent_data
        info_wire = sent_data[-1]
        assert "<NAME:Dan><QTH:Newington, CT><LOC:CN86RX><EM:n0call@winlink.org>" in info_wire
        assert "\r\nRIG: IC-705\r\nPWR: 80w\r\nANT: Polish Cobweb" in info_wire
        assert "<VER:" not in info_wire and "<N:" not in info_wire

        # 6. Exact live KH7JF <INFO> response populates partner_profile + contact (including RIG/PWR/ANT/AGE/PROFESSION/HOBBIES)
        live_kh7jf_info = (
            "224 <NAME:Jeff><QTH:Ewa Beach, HI><LOC:BL01XH><EM:kh7jf@icloud.com>\r\n"
            "<GPS:21°18.95671 N 158°02.19501 W>\r\n"
            "RIG: IC-718/IC-880 HF/2m Cluster\r\n"
            "PWR: 60W\r\n"
            "ANT: EFHW\r\n"
            "AGE: 63\r\n"
            "PROFESSION: Retired\r\n"
            "HOBBIES: Licensed since the late 80's."
        ).encode("utf-8")
        await eng.handle_modem_data_bytes(live_kh7jf_info)
        assert eng.partner_profile["name"] == "Jeff"
        assert eng.partner_profile["qth"] == "Ewa Beach, HI"
        assert eng.partner_profile["locator"] == "BL01XH"
        assert eng.partner_profile["rig"] == "IC-718/IC-880 HF/2m Cluster"
        assert eng.partner_profile["power"] == "60W"
        assert eng.partner_profile["antenna"] == "EFHW"
        assert eng.partner_profile["age"] == "63"
        assert eng.partner_profile["profession"] == "Retired"
        assert eng.partner_profile["hobbies"] == "Licensed since the late 80's."
        contact_row = db.query_one("SELECT * FROM contact WHERE callsign = 'KK6QMS'")
        assert contact_row is not None and contact_row["rig"] == "IC-718/IC-880 HF/2m Cluster"
        assert db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[STATION INFO]%'")

        # 7. Live <SMU> urgent VMail relay notification over KISS 0x01 routes to RELAY_NOTIFY (not BROADCAST)
        from xarac.kiss_engine import encode_ax25_ui_kiss

        await eng.handle_modem_kiss_frame(encode_ax25_ui_kiss("KI5PEC", "N3MEL", "<SMU>", long_call=True))
        assert db.query_all("SELECT * FROM vmail_relay_notification WHERE from_callsign = 'KI5PEC' AND to_callsign = 'N3MEL'")
        assert db.query_all("SELECT * FROM broadcast WHERE from_callsign = 'KI5PEC'") == []

        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()



@pytest.mark.asyncio
async def test_combined_awq_greeting_defers_vmail_off_cf_outgoing_handshake_omits_away_and_live_guards() -> None:
    """Verifies Bugs #1, #2, #3: combined `<S:V>\\r\\n<AWQ>` auto-QSY before VMail, no `<AWAY>` on outgoing, and live guards."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            data_dir=tmpdir,
            away_enabled=True,
            away_auto_qsy=True,
            vmail_parking_enabled=True,
        )
        db = XaracDatabase(f"{tmpdir}/VarAC.db")
        eng = XaracSessionEngine(cfg, db)
        eng._qsy_post_ptt_settle_sec = 0.01
        eng._qsy_post_retune_settle_sec = 0.01
        eng._qsy_ptt_start_grace_sec = 0.01
        eng._qsy_fallback_timeout_sec = 0.0
        sent_data: list[str] = []

        async def _cap_data(payload: str | bytes) -> int:
            raw = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
            sent_data.append(raw)
            return len(raw)

        eng.modem.send_data = _cap_data  # type: ignore[method-assign]

        # 1. Bug #3: Live disconnected DATA socket rejects all connected-only operations cleanly
        eng.modem.state.data_connected = True
        eng.modem.state.link_state = "DISCONNECTED"
        with pytest.raises(ValueError, match="Not connected"):
            await eng.send_reaction("abc123", "👍")
        with pytest.raises(ValueError, match="Not connected"):
            await eng.send_clear_watermark()
        with pytest.raises(ValueError, match="Not connected"):
            await eng.request_remote_bbs_list()
        with pytest.raises(ValueError, match="Not connected"):
            await eng.request_remote_bbs_get("readme.txt")
        with pytest.raises(ValueError, match="Not connected"):
            await eng.send_remote_inquiry("snr")
        with pytest.raises(ValueError, match="Not connected"):
            await eng.request_qsy(slot=1)
        with pytest.raises(ValueError, match="Not connected"):
            await eng.perform_game_action("invite", game_type="TTT")
        with pytest.raises(ValueError, match="Not connected"):
            await eng.initiate_file_send("note.txt", base64.b64encode(b"hi").decode("ascii"))
        eng.modem.state.data_connected = False

        # 2. Bug #1 & #2: Outgoing connect to KK6QMS with waiting VMail receiving combined
        #    `29 de KK6QMS <R+02> <S:V>\r\n<AWQ>` MUST auto-QSY to Slot +1 FIRST without sending
        #    `<SM>` on CF, then send `<TL>`, `<Q>`, `de<FC:K7NGS>` (WITHOUT `<AWAY>`/`<AWQ>`), and `<SM>` on Slot +1!
        eng.vmail.compose_vmail(to_callsign="KK6QMS", subject="thanks!", msg="Hello Clifford!")
        await eng.modem.handle_control_line("CONNECTED K7NGS KK6QMS 500")
        assert eng.rig.state.on_calling_freq is True
        await eng.handle_modem_data_bytes(b"29 de KK6QMS <R+02> <S:V>\r\n<AWQ>")
        # Must NOT have queued <SM> on Calling Frequency; must have proposed Slot +1 (`<Q:75>`)
        assert eng.pending_qsy_offer_hz == 14105750
        assert eng.pending_qsy_offer_direction == "outgoing"
        assert eng._deferred_awq_handshake is True
        assert any("<Q:75>" in f for f in sent_data)
        assert not any("<SM>" in f for f in sent_data)

        # Simulate peer accepting QSY -> retune off CF -> `<TL>`, compact `de K7NGS <R±XX>` (no `<Q>`/`<AWAY>`/`<VW>`/`<VMR>`), `<SM>`
        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        # Drain queue so <TL>, de K7NGS <R±XX>, and <SM> all flush
        for _ in range(5):
            await eng.modem.handle_control_line("BUFFER 0")
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.on_calling_freq is False
        hs_frames = [f for f in sent_data if "de K7NGS <R" in f]
        sm_frames = [f for f in sent_data if "<SM>" in f]
        assert hs_frames and sm_frames
        assert not any(f == "3 <Q>" for f in sent_data)
        assert "<FC:" not in hs_frames[0] and "<S:" not in hs_frames[0]
        assert "<AWAY>" not in hs_frames[0] and "<AWQ>" not in hs_frames[0]
        assert "<VW>" not in hs_frames[0] and "<VMR>" not in hs_frames[0]
        # Handshake MUST precede <SM> on the wire
        assert sent_data.index(hs_frames[0]) < sent_data.index(sm_frames[0])
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Non-<AWQ> combined greeting `de W1AW <R+05> <S:V>` on CF sends `3 <Q>` + `de K7NGS <R±XX>` BEFORE `<SM>`
        sent_data.clear()
        eng.vmail.compose_vmail(to_callsign="W1AW", subject="Direct", msg="Hi Hiram")
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"de W1AW <R+05> <S:V>")
        for _ in range(5):
            await eng.modem.handle_control_line("BUFFER 0")
        hs_w1aw = [f for f in sent_data if "de K7NGS <R" in f]
        sm_w1aw = [f for f in sent_data if "<SM><SBJ:Direct>" in f]
        assert hs_w1aw and sm_w1aw
        assert any(f == "3 <Q>" for f in sent_data)
        assert "<AWAY>" not in hs_w1aw[0] and "<AWQ>" not in hs_w1aw[0]
        assert "<VW>" not in hs_w1aw[0] and "<VMR>" not in hs_w1aw[0]
        assert sent_data.index(hs_w1aw[0]) < sent_data.index(sm_w1aw[0])

        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()


def test_default_xarac_db_and_legacy_db_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """New data directories create `xarac.db`; valid legacy `VarAC.db` opens seamlessly while corrupt/unreadable ones fall back safely."""
    with tempfile.TemporaryDirectory() as fresh_dir:
        eng_fresh = XaracSessionEngine(StationConfig(data_dir=fresh_dir))
        assert eng_fresh.db.db_path.endswith("/xarac.db")
        assert os.path.exists(os.path.join(fresh_dir, "xarac.db"))
        eng_fresh.db.close()

        # Existing primary xarac.db always takes precedence on reopen
        eng_reopen = XaracSessionEngine(StationConfig(data_dir=fresh_dir))
        assert eng_reopen.db.db_path.endswith("/xarac.db")
        eng_reopen.db.close()

    with tempfile.TemporaryDirectory() as legacy_dir:
        legacy_path = os.path.join(legacy_dir, "VarAC.db")
        legacy_db = XaracDatabase(legacy_path)
        legacy_db.set_parameter("callsign", "K7NGS")
        legacy_db.close()

        eng_legacy = XaracSessionEngine(StationConfig(data_dir=legacy_dir))
        assert eng_legacy.db.db_path == legacy_path
        assert eng_legacy.config.callsign == "K7NGS"
        eng_legacy.db.close()

    # Corrupted legacy VarAC.db must not crash startup; falls back gracefully to fresh xarac.db
    with tempfile.TemporaryDirectory() as corrupt_dir:
        corrupt_path = os.path.join(corrupt_dir, "VarAC.db")
        with open(corrupt_path, "wb") as f:
            f.write(b"not a valid sqlite database payload")

        eng_corrupt = XaracSessionEngine(StationConfig(data_dir=corrupt_dir))
        assert eng_corrupt.db.db_path.endswith("/xarac.db")
        assert os.path.exists(os.path.join(corrupt_dir, "xarac.db"))
        eng_corrupt.db.close()

    # Unreadable/permission-denied legacy VarAC.db falls back gracefully to fresh xarac.db
    with tempfile.TemporaryDirectory() as perm_dir:
        perm_path = os.path.join(perm_dir, "VarAC.db")
        perm_db = XaracDatabase(perm_path)
        perm_db.close()

        monkeypatch.setattr("xarac.db_config.os.access", lambda _p, _m: False)
        eng_perm = XaracSessionEngine(StationConfig(data_dir=perm_dir))
        assert eng_perm.db.db_path.endswith("/xarac.db")
        eng_perm.db.close()


@pytest.mark.asyncio
async def test_email_gateway_vmail_without_callsign_end_to_end() -> None:
    """Composing, editing, validating, and delivering an Email Gateway VMail without a destination callsign."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            email="n0call@winlink.org",
            data_dir=tmpdir,
            auto_accept_qsy=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
        eng = XaracSessionEngine(cfg, db)
        eng._qsy_post_ptt_settle_sec = 0.01
        eng._qsy_post_retune_settle_sec = 0.01
        eng._qsy_ptt_start_grace_sec = 0.01
        eng._qsy_fallback_timeout_sec = 0.0
        sent_data: list[str] = []

        async def _cap_data(payload: str | bytes) -> int:
            raw = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
            sent_data.append(raw)
            return len(raw)

        eng.modem.send_data = _cap_data  # type: ignore[method-assign]

        # 1. Validation: missing both callsign and email, malformed email, or empty body fail cleanly
        with pytest.raises(ValueError, match="destination callsign or recipient email"):
            eng.vmail.compose_vmail(to_callsign="", recipient_email="", subject="No Dest", msg="Body")
        with pytest.raises(ValueError, match="Invalid recipient email"):
            eng.vmail.compose_vmail(to_callsign="", recipient_email="bad<SM>@example.com", subject="Bad", msg="Body")
        with pytest.raises(ValueError, match="Message body is required"):
            eng.vmail.compose_vmail(to_callsign="", recipient_email="seensaturday@gmail.com", subject="Empty", msg="  ")

        # 2. Compose & edit an email-only VMail with NO to_callsign and NO via_callsign
        row = eng.vmail.compose_vmail(
            to_callsign="",
            via_callsign="",
            recipient_email="seensaturday@gmail.com",
            subject="SEEN Saturday Check-in",
            msg="K7NGS, Dan, Newington, CT, HF.\nChecking in with XarAC.",
            folder_id=3,
        )
        assert row["to_callsign"] == ""
        assert row["recipient_email"] == "seensaturday@gmail.com"
        updated = eng.vmail.update_vmail(row["guid"], to_callsign="", recipient_email="seensaturday@gmail.com", subject="SEEN Check-in")
        assert updated is not None and updated["to_callsign"] == "" and updated["subject"] == "SEEN Check-in"

        # Must NOT trigger unsolicited KISS <SMP> relay notifications or match non-Email-GW stations
        assert eng.vmail.check_and_build_relay_notification("KK6QMS") is None
        assert eng.vmail.get_waiting_vmails_for_partner("KK6QMS", partner_allows_parking=True, partner_allows_email_gw=False) == []
        # Even when an Email GW VMail also has a direct to_callsign, never deliver it to a non-Email-GW peer
        direct_email = eng.vmail.compose_vmail(
            to_callsign="KK6QMS",
            recipient_email="direct@example.org",
            subject="Direct Email Guard",
            msg="Should require <S:E>",
            folder_id=3,
        )
        assert eng.vmail.get_waiting_vmails_for_partner("KK6QMS", partner_allows_parking=True, partner_allows_email_gw=False) == []
        assert [
            m["guid"]
            for m in eng.vmail.get_waiting_vmails_for_partner("KK6QMS", partner_allows_parking=False, partner_allows_email_gw=True)
        ] == [direct_email["guid"], row["guid"]]
        eng.vmail.delete_vmail(direct_email["guid"])
        matched = eng.vmail.get_waiting_vmails_for_partner("K9AHO", partner_allows_parking=False, partner_allows_email_gw=True)
        assert [m["guid"] for m in matched] == [row["guid"]]

        # Seed K9AHO as a heard Email Gateway (<S:E>) and KK6QMS as non-Email-GW
        db.add_cqframe(1, "K9AHO", "20m", 14105000, 500, 9, 0, "EM12TQ", "", is_email_gateway=True, vmail_parking_allowed=True)
        db.add_cqframe(1, "KK6QMS", "20m", 14105000, 500, 2, 0, "DM03sx", "", is_email_gateway=False, vmail_parking_allowed=True)

        # 3. Connect to non-Email-GW KK6QMS (<S:V> only) -> must NOT auto-QSY or send email-only VMail
        await eng.modem.handle_control_line("CONNECTED K7NGS KK6QMS 500")
        await eng.handle_modem_data_bytes(b"29 de KK6QMS <R+02> <S:V>\r\n<AWQ>")
        assert eng.pending_qsy_offer_hz is None
        assert not any("seensaturday@gmail.com" in f.lower() for f in sent_data)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 4. Connect to heard Email Gateway K9AHO (`5 <AWQ>`) -> auto-QSYs to Slot +1,
        #    then on Slot +1 when K9AHO announces `<S:VEAB>`, sends live-verified Windows VarAC Email GW framing:
        #    `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:seensaturday@gmail.com><SBJ:SEEN Check-in><MSG:...><EG>`
        sent_data.clear()
        await eng.modem.handle_control_line("CONNECTED K7NGS K9AHO 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng.pending_qsy_offer_hz == 14105750
        assert any("<Q:75>" in f for f in sent_data)

        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()
        await eng.handle_modem_data_bytes(b"6 <QSYR>")
        for _ in range(5):
            await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"24 de K9AHO <R-04> <S:VEAB>")
        for _ in range(5):
            await eng.modem.handle_control_line("BUFFER 0")
        sm_frames = [f for f in sent_data if "<TO:SEENSATURDAY@GMAIL.COM>" in f]
        assert len(sm_frames) == 1
        assert "<SM><TME:" in sm_frames[0]
        assert "><TO:SEENSATURDAY@GMAIL.COM><SBJ:SEEN Check-in><MSG:" in sm_frames[0]
        assert row["recipient_email"] == "seensaturday@gmail.com"
        assert sm_frames[0].endswith("><EG>")
        assert "<RE:" not in sm_frames[0]
        assert "<FRM:" not in sm_frames[0]

        # Authentic 2-step Email Gateway ACK: `5 <SMR>` acknowledges RF receipt while keeping
        # active_vmail_tx pending for SMTP confirmation (`<ER>`) or SMTP failure (`<EF>`);
        # duplicate `<SMR>` is idempotent (no duplicate DataStream log entry).
        await eng.handle_modem_data_bytes(b"5 <SMR>")
        assert eng.active_vmail_tx is not None
        assert eng.active_vmail_tx[0].get("_tx_state") == "pending_smtp"
        smr_logs_before = len(db.query_all("SELECT id FROM datastream WHERE entry LIKE '%awaiting SMTP delivery%'"))
        await eng.handle_modem_data_bytes(b"5 <SMR>")
        smr_logs_after = len(db.query_all("SELECT id FROM datastream WHERE entry LIKE '%awaiting SMTP delivery%'"))
        assert smr_logs_after == smr_logs_before
        assert any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=3))

        # Test <EF> delivery failure after <SMR> leaves VMail safely in Outbox and clears active_vmail_tx;
        # a late/out-of-order <ER> after <EF> is ignored idempotently without moving Outbox -> Sent.
        await eng.handle_modem_data_bytes(b"4 <EF>")
        assert eng.active_vmail_tx is None
        await eng.handle_modem_data_bytes(b"4 <ER>")
        assert eng.active_vmail_tx is None
        assert any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=3))
        assert not any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=2))

        # Test <EJ> rejection leaves VMail safely in Outbox
        push_res = await eng.push_waiting_vmails_in_active_session()
        assert push_res["queued"] == 1
        await eng.handle_modem_data_bytes(b"4 <EJ>")
        assert eng.active_vmail_tx is None
        assert any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=3))

        # Test <SMF> / <SMFP> rejection tags also clear active_vmail_tx cleanly
        push_res = await eng.push_waiting_vmails_in_active_session()
        assert push_res["queued"] == 1
        await eng.handle_modem_data_bytes(b"6 <SMFP>")
        assert eng.active_vmail_tx is None
        assert any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=3))

        # Manual push -> `5 <SMR>` + `4 <ER>` (`tag_email_delivery_succeeded`) moves email VMail Outbox -> Sent;
        # duplicate/late <EF> or <ER> after completion is ignored cleanly.
        push_res = await eng.push_waiting_vmails_in_active_session()
        assert push_res["queued"] == 1
        await eng.handle_modem_data_bytes(b"5 <SMR>")
        assert eng.active_vmail_tx is not None
        await eng.handle_modem_data_bytes(b"4 <ER>")
        assert eng.active_vmail_tx is None
        await eng.handle_modem_data_bytes(b"4 <EF>")
        assert not any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=3))
        assert any(v["guid"] == row["guid"] for v in eng.vmail.list_vmails(folder_id=2))

        # 5. Inbound live-captured Windows VarAC Email Gateway VMail (W0TRM -> WX5OKE split across 2 VARA frames)
        #    with trailing `<EG>` and comma-separated recipients: must NOT trigger SMTP or `<SMR>`/`<ER>`
        #    on chunk 1, and only relay + reply `<SMR>` then `<ER>` once chunk 2 completes the 149-byte frame.
        cfg.email_gateway_enabled = True
        cfg.smtp_host = "postfix.test"
        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()
        from xarac.protocol_tags import frame_wire_payload

        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp
        with patch("smtplib.SMTP", return_value=fake_smtp):
            await eng.handle_modem_data_bytes(
                b"149 <SM><TME:2026-11-28 17:45:51><TO:TOM@DENVERTOM.COM,SEENSATURDAY@GMAIL.COM>"
                b"<SBJ:SEEN Saturday Check-In><MSG:W0TRM, Tom, Aurora, Arapahoe, CO ("
            )
            fake_smtp.send_message.assert_not_called()
            assert eng.pending_sm_vmail_rx is None
            assert sent_data == []
            assert eng.currently_sending == ""
            assert eng.in_queue == []

            await eng.handle_modem_data_bytes(b"HF)><EG>")
            for _ in range(4):
                await eng.modem.handle_control_line("BUFFER 0")
            fake_smtp.send_message.assert_called_once()
            sent_email_obj = fake_smtp.send_message.call_args[0][0]
            assert sent_email_obj["To"] == "TOM@DENVERTOM.COM, SEENSATURDAY@GMAIL.COM"
            assert any("<SMR>" in f for f in sent_data)
            assert any("<ER>" in f for f in sent_data)
            assert next(i for i, f in enumerate(sent_data) if "<SMR>" in f) < next(
                i for i, f in enumerate(sent_data) if "<ER>" in f
            )

        # `<EGA>` replies with plain gateway email address (verified live from VO1CBL)
        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()
        await eng.handle_modem_data_bytes(b"5 <EGA>")
        for _ in range(2):
            await eng.modem.handle_control_line("BUFFER 0")
        assert any(f == frame_wire_payload("n0call@winlink.org") for f in sent_data)

        # Inbound with explicit `<RE:...>` sets Reply-To; SMTP failure replies `<SMR>` then `<EF>`
        sent_data.clear()
        eng.currently_sending = ""
        eng.in_queue.clear()
        with patch("smtplib.SMTP", side_effect=OSError("smtp down")):
            inbound_fail = frame_wire_payload(
                "<SM><TME:2026-11-28 18:00:00><TO:dest@example.org><SBJ:Fail GW><MSG:Should reply EF><EG><RE:reply@example.org>"
            ).encode("utf-8")
            await eng.handle_modem_data_bytes(inbound_fail)
            for _ in range(4):
                await eng.modem.handle_control_line("BUFFER 0")
            assert any("<SMR>" in f for f in sent_data)
            assert any("<EF>" in f for f in sent_data)

        await eng.modem.handle_control_line("DISCONNECTED")
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_connect_timeout_logging_and_kiss_fresh_snr_sync() -> None:
    """Verifies [CALLING]/[CONNECT FAILED] DataStream logs and KISS-before-SN race synchronization."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir)
        db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
        events: list[dict[str, object]] = []

        async def _capture(ev: dict[str, object]) -> None:
            events.append(ev)

        eng = XaracSessionEngine(cfg, db, event_broadcaster=_capture)
        eng.modem.state.control_connected = True
        eng.modem.kiss_snr_wait_sec = 0.25
        eng.modem.kiss_snr_fresh_sec = 0.30

        # 1. Outbound connect that times out (DISCONNECTED without CONNECTED) logs [CALLING] + [CONNECT FAILED]
        await eng.initiate_connect("KZ4XO", bandwidth=500, is_ping=False)
        assert db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[CALLING] Calling KZ4XO%'")
        await eng.modem.handle_control_line("DISCONNECTED")
        assert db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[CONNECT FAILED] No response from KZ4XO%'")
        assert any(e["type"] == "session_connect_failed" and e["data"]["callsign"] == "KZ4XO" for e in events)  # type: ignore[index]

        # 1b. Synchronous connect failure (e.g., LBT BUSY timeout) logs [CONNECT FAILED] immediately
        #     and emits session_connect_failed once without double-logging on a later DISCONNECTED
        events.clear()
        eng.modem.connect_lbt_timeout_sec = 0.02
        await eng.modem.handle_control_line("BUSY ON")
        with pytest.raises(ValueError, match="Channel remained BUSY"):
            await eng.initiate_connect("WB5KUO", bandwidth=500, is_ping=False)
        assert db.query_all("SELECT entry FROM datastream WHERE entry LIKE '%[CONNECT FAILED] WB5KUO%'")
        assert sum(1 for e in events if e["type"] == "session_connect_failed") == 1
        await eng.modem.handle_control_line("DISCONNECTED")
        assert sum(1 for e in events if e["type"] == "session_connect_failed") == 1
        await eng.modem.handle_control_line("BUSY OFF")

        # 2. KISS-before-SN race: previous station W0TRM had SN +19 dB (stale), then KZ4XO KISS beacon arrives
        #    30ms BEFORE `SN -5.8` arrives on Control -> must record `-6 dB`, NOT stale `+19 dB`!
        eng.modem.state.his_snr_last = 19
        eng.modem._last_sn_monotonic = 0.0  # Simulate >0.30s elapsed since W0TRM
        kz4xo_frame = build_beacon_frame("KZ4XO", "EM60SM", is_email_gw=True, vmail_parking=True, is_bbs=True)

        async def _delayed_sn() -> None:
            await asyncio.sleep(0.03)
            await eng.modem.handle_control_line("SN -5.8")

        sn_task = asyncio.create_task(_delayed_sn())
        await eng.handle_modem_kiss_frame(kz4xo_frame)
        await sn_task

        kz_row = db.query_one("SELECT * FROM cqframe WHERE from_callsign = 'KZ4XO' ORDER BY id DESC LIMIT 1")
        assert kz_row is not None
        assert kz_row["snr"] == -6
        assert int(kz_row["is_email_gateway"]) == 1

        await eng.shutdown()
        db.close()




def test_station_stream_migration_1620_dedup_and_ttl_pruning() -> None:
    """Verifies idempotent schema 1610->1620 migration, zero DB duplication, and TTL pruning."""
    import sqlite3
    from datetime import datetime, timedelta, timezone

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "VarAC.db")
        db0 = XaracDatabase(db_path)
        db0.close()

        now = datetime.now(timezone.utc)
        recent_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (now - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM schema_version WHERE version >= 1620")
        conn.execute("DELETE FROM station_stream")
        conn.execute("DELETE FROM datastream")
        conn.execute(
            """
            INSERT INTO qso(guid, starttime, frequency, band, bandwidth, callsign, my_callsign, created_at)
            VALUES ('qso-1', ?, 14105750, '20m', 500, 'KD6HWZ', 'K7NGS', ?)
            """,
            (recent_iso, recent_iso),
        )
        conn.execute(
            """
            INSERT INTO datastream(guid, datastream_entry_type_id, qso_guid, callsign, entry, chat_id, creation_time)
            VALUES ('g-tx-1', 1, 'qso-1', 'K7NGS', 'Hi neighbor!', 'c-tx1', ?),
                   ('g-rx-1', 2, 'qso-1', 'KD6HWZ', 'Welcome to Yelm!', 'c-rx1', ?),
                   ('g-rx-old', 2, '', 'W1AW', 'Old chat from 45d ago', 'c-old', ?),
                   ('g-file-1', 5, 'qso-1', 'KD6HWZ', 'RECEIVED FILE: info.txt (100 B)', '', ?),
                   ('g-dup-bcn', 3, '', 'KD6HWZ', '[RF BEACON] KD6HWZ CN86QV (SNR -4 dB, 20m)', 'bogus1', ?),
                   ('g-dup-cq', 3, '', 'W0TRM', '[RF CQFRAME] W0TRM (500 Hz, SNR 0 dB, 20m)', 'bogus2', ?),
                   ('g-dup-bc', 3, '', 'K7OSW', '[RF BROADCAST -> ALL] Hi', 'bogus3', ?),
                   ('g-sys-ok', 3, 'qso-1', 'KD6HWZ', 'CONNECTED TO KD6HWZ (BW: 500 FREQ: 14105000)', 'bogus4', ?),
                   ('g-sys-old', 3, '', 'W1AW', '[QSY CONFIRMED] old row', '', ?)
            """,
            (recent_iso, recent_iso, old_iso, recent_iso, recent_iso, recent_iso, recent_iso, recent_iso, old_iso),
        )
        conn.execute(
            """
            INSERT INTO cqframe(guid, cqframe_time, cqframe_type_id, from_callsign, band, frequency, bandwidth, snr, creation_time)
            VALUES ('cq-old', ?, 1, 'W1AW', '20m', 14105000, 500, -4, ?),
                   ('cq-new', ?, 1, 'KD6HWZ', '20m', 14105000, 500, 2, ?)
            """,
            (old_iso, old_iso, recent_iso, recent_iso),
        )
        conn.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign, to_callsign,
                              via_callsign, recipient_email, subject, msg, read_status)
            VALUES ('vm-in', ?, ?, 1, 'KK6QMS', 'K7NGS', '', '', 'great sig', 'Good signal in So Cal', 0),
                   ('vm-sent', ?, ?, 2, 'K7NGS', '', 'N9PMI', 'seensaturday@gmail.com', 'SEEN Check-in', 'Checking in', 1),
                   ('vm-draft', ?, ?, 5, 'K7NGS', 'W1AW', '', '', 'Draft note', 'Not sent yet', 0)
            """,
            (recent_iso, recent_iso, recent_iso, recent_iso, recent_iso, recent_iso),
        )
        conn.commit()
        conn.close()

        db = XaracDatabase(db_path)
        ver_row = db.query_one("SELECT MAX(version) AS v FROM schema_version")
        assert ver_row is not None and int(ver_row["v"]) >= 1620

        kd_msgs = db.get_station_messages(partner_callsign="KD6HWZ")
        assert len(kd_msgs) == 3
        assert [m["category"] for m in kd_msgs] == ["chat", "chat", "file"]
        assert [m["direction"] for m in kd_msgs] == ["tx", "rx", "rx"]
        assert kd_msgs[0]["sender_callsign"] == "K7NGS" and kd_msgs[0]["partner_callsign"] == "KD6HWZ"
        assert kd_msgs[1]["read_status"] == 0

        w1_msgs = db.get_station_messages(partner_callsign="W1AW")
        assert len(w1_msgs) == 1 and w1_msgs[0]["read_status"] == 1

        ds_rows = db.query_all("SELECT * FROM datastream")
        assert {r["guid"] for r in ds_rows} == {"g-sys-ok", "g-sys-old"}
        assert all(r["chat_id"] == "" for r in ds_rows)

        vm_stream = db.query_all("SELECT * FROM station_stream WHERE category IN ('vmail', 'email_gw')")
        assert {r["ref_guid"] for r in vm_stream} == {"vm-in", "vm-sent"}
        db.init_schema()
        assert len(db.query_all("SELECT * FROM station_stream WHERE category IN ('vmail', 'email_gw')")) == 2

        pruned = db.prune_expired_records(datastream_ttl_days=14, cqframe_ttl_days=30)
        assert pruned["datastream_deleted"] == 1
        assert pruned["cqframe_deleted"] == 1
        assert len(db.query_all("SELECT id FROM datastream")) == 1
        assert len(db.query_all("SELECT id FROM cqframe")) == 1
        assert len(db.get_station_messages(partner_callsign="W1AW")) == 1
        db.close()


@pytest.mark.asyncio
async def test_auto_away_idle_watchdog_plain_chat_tx_away_reply_and_no_kiss_duplication() -> None:
    """Verifies 2-min Auto-Away watchdog, activity wake, plain-text chat TX, one-shot Away auto-reply, and zero KISS datastream duplication."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            name="Dan",
            qth="Newington, CT",
            data_dir=tmpdir,
            away_enabled=False,
            away_auto_qsy=True,
            auto_away_enabled=True,
            auto_away_timeout_sec=120,
            away_message="Dan is away from the keyboard — feel free to leave a VMail!",
            send_welcome_on_connect=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
        events: list[dict[str, object]] = []

        async def _capture(ev: dict[str, object]) -> None:
            events.append(ev)

        eng = XaracSessionEngine(cfg, db, event_broadcaster=_capture)

        base_ts = eng._last_ui_activity_ts
        assert await eng.check_auto_away(now_ts=base_ts + 60) is False
        assert eng.config.away_enabled is False
        assert await eng.check_auto_away(now_ts=base_ts + 125) is True
        assert eng.config.away_enabled is True
        assert eng._away_mode_source == "auto"
        assert any(e["type"] == "away_changed" and e["data"]["away_enabled"] is True for e in events)  # type: ignore[index]

        wake = await eng.record_ui_activity(source="pointerdown")
        assert wake["woke_from_away"] is True
        assert eng.config.away_enabled is False
        assert eng._away_mode_source == ""

        assert await eng.check_auto_away(now_ts=eng._last_ui_activity_ts + 130) is True
        assert eng.config.away_enabled is True

        sent_wire: list[str] = []
        orig_send = eng.modem.send_data

        async def _cap_send(payload: bytes | str) -> int:
            if isinstance(payload, str):
                sent_wire.append(payload)
            return await orig_send(payload)

        eng.modem.send_data = _cap_send  # type: ignore[method-assign]

        events.clear()
        await eng.modem.handle_control_line("CONNECTED KD6HWZ K7NGS 500")
        assert any(
            e["type"] == "session_connected"
            and e["data"]["callsign"] == "KD6HWZ"  # type: ignore[index]
            and e["data"]["direction"] == "incoming"  # type: ignore[index]
            for e in events
        )
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <Q:75>")
        await eng.modem.handle_control_line("BUFFER 0")
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.on_calling_freq is False

        sent_wire.clear()
        await eng.handle_modem_data_bytes(b"24 Good morning Dan in Roy!")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"15 Off to work, 73")
        await eng.modem.handle_control_line("BUFFER 0")

        away_tx = [w for w in sent_wire if "Dan is away from the keyboard" in w]
        assert len(away_tx) == 1
        assert "<C:" not in away_tx[0]
        from xarac.protocol_tags import utf16_code_unit_len

        assert away_tx[0].startswith(f"{utf16_code_unit_len(cfg.away_message)} ")
        assert "—" not in StationConfig().away_message
        assert eng.db.get_unread_chat_summary()["unread"] == 2
        assert any(e["type"] == "chat_rx" for e in events)

        sent_wire.clear()
        await eng.send_chat_message("Catch you later!")
        await eng.modem.handle_control_line("BUFFER 0")
        assert sent_wire[-1] == "16 Catch you later!"
        await eng.send_chat_message("Replying specifically", reply_on_chat_id="abc12345")
        await eng.modem.handle_control_line("BUFFER 0")
        assert "<C:id=" in sent_wire[-1] and ",re=abc12345|Replying specifically>" in sent_wire[-1]

        await eng.modem.handle_control_line("DISCONNECTED")
        assert any(e["type"] == "session_disconnected" and e["data"]["callsign"] == "KD6HWZ" for e in events)  # type: ignore[index]
        assert eng.db.get_unread_chat_summary()["unread"] == 2

        sent_wire.clear()
        await eng.modem.handle_control_line("CONNECTED KK6QMS K7NGS 500")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <Q:75>")
        await eng.modem.handle_control_line("BUFFER 0")
        sent_wire.clear()
        await eng.handle_modem_data_bytes(b"40 <SM><SBJ:Test><MSG:Automated VMail body>")
        await eng.modem.handle_control_line("BUFFER 0")
        assert any("<SMR>" in w for w in sent_wire)
        assert not any("Dan is away from the keyboard" in w for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")

        ds_before = len(db.query_all("SELECT id FROM datastream"))
        await eng.handle_modem_kiss_frame(build_beacon_frame("W0TRM", "DM79", is_email_gw=True))
        await eng.handle_modem_kiss_frame(build_broadcast_frame("K7OSW", "ALL", "Hello band"))
        await eng.modem.handle_control_line("CQFRAME K7OSW-9 500")
        assert len(db.query_all("SELECT id FROM datastream")) == ds_before
        assert len(db.query_all("SELECT id FROM cqframe WHERE from_callsign IN ('W0TRM', 'K7OSW-9')")) == 2
        assert len(db.query_all("SELECT id FROM broadcast WHERE from_callsign = 'K7OSW'")) == 1

        eng.modem.send_data = orig_send  # type: ignore[method-assign]
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_typing_indicator_throttle_and_leaked_binary_rx_guard(tmp_path) -> None:
    """Verifies &IT& 15s/idle throttle and dropping leaked CF binary KISS frames on :8301."""
    cfg = StationConfig(
        callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        away_enabled=True,
        away_auto_qsy=False,
        away_message="Dan is away — leave a VMail!",
        send_welcome_on_connect=False,
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    events: list[dict[str, object]] = []

    async def capture(ev: dict[str, object]) -> None:
        events.append(ev)

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=capture)
    sent_wire: list[str] = []
    orig_send = eng.modem.send_data

    async def spy_send(payload: str | bytes) -> int:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        sent_wire.append(text)
        return len(text.encode("utf-8"))

    eng.modem.send_data = spy_send  # type: ignore[method-assign]
    eng.modem.state.data_connected = True

    try:
        # 1. Disconnected typing call is a quiet no-op
        assert await eng.send_typing_indicator() is False
        assert sent_wire == []

        await eng.modem.handle_control_line("CONNECTED K7SPY K7NGS 500")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        sent_wire.clear()

        # 2. First idle keystroke sends a single `4 &IT&`; rapid keystrokes are throttled
        assert await eng.send_typing_indicator() is True
        assert await eng.send_typing_indicator() is False
        assert await eng.send_typing_indicator() is False
        assert sent_wire == ["4 &IT&"]

        # 3. Busy TX buffer skips `&IT&` even after cooldown expires
        eng._last_typing_tx_ts = 0.0
        eng.modem.state.tx_buffer_bytes = 32
        assert await eng.send_typing_indicator() is False
        assert len(sent_wire) == 1

        # 4. Sending a chat message resets cooldown; once TX drains, `&IT&` is allowed once again
        eng.modem.state.tx_buffer_bytes = 0
        await eng.send_chat_message("Good afternoon from Washington")
        assert await eng.send_typing_indicator() is False  # currently_sending still occupied
        await eng.modem.handle_control_line("BUFFER 0")
        assert await eng.send_typing_indicator() is True
        assert sent_wire[-1] == "4 &IT&"

        # 5. Leaked 19-byte CF KISS Generic (0x21) beacon binary payload on :8301 is dropped cleanly
        sent_wire.clear()
        events.clear()
        leaked_k7spy_beacon = bytes(
            [0x21, 0x64, 0xFE, 0x5C, 0x49, 0xFF, 0xFE, 0xD5, 0xA3, 0x2E, 0x63, 0x7A, 0x34, 0xFF, 0x20, 0x40, 0xFF, 0x02, 0x0F]
        )
        await eng.handle_modem_data_bytes(leaked_k7spy_beacon)
        # Also test trailing incomplete UTF-8 lead byte (0xE4) doesn't poison next valid frame
        await eng.handle_modem_data_bytes(leaked_k7spy_beacon + b"\xe4")
        assert eng.reassembler.last_utf8_arr == b""

        chat_rows = db.query_all("SELECT * FROM station_stream WHERE partner_callsign = 'K7SPY' AND direction = 'rx'")
        assert chat_rows == []
        assert not any(e["type"] == "chat_rx" for e in events)
        assert not any("Dan is away" in w for w in sent_wire)
        dropped_logs = db.query_all("SELECT * FROM datastream WHERE entry LIKE '%[MODEM RX DROPPED]%'")
        assert len(dropped_logs) == 2

        # 6. Legitimate UTF-8 + emoji chat immediately after is still decoded and recorded cleanly
        from xarac.protocol_tags import frame_wire_payload

        valid_chat = "Good afternoon! 📡"
        await eng.handle_modem_data_bytes(frame_wire_payload(valid_chat).encode("utf-8"))
        chat_rows = db.query_all("SELECT * FROM station_stream WHERE partner_callsign = 'K7SPY' AND direction = 'rx'")
        assert len(chat_rows) == 1
        assert chat_rows[0]["body"] == valid_chat
        assert any("Dan is away" in w for w in sent_wire)

        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        eng.modem.send_data = orig_send  # type: ignore[method-assign]
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_auto_accept_qsy_and_awq_auto_move_with_progress_states(tmp_path: object) -> None:
    """Verifies default auto_accept_qsy=True auto-accepts partner QSYs, auto-moves off CF on <AWQ>, picks clear slots, and exposes live qsy_state phases."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir)
    assert cfg.auto_accept_qsy is True
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    events: list[dict] = []

    async def broadcaster(ev: dict) -> None:
        events.append(ev)

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng._qsy_ptt_start_grace_sec = 0.01
    eng._qsy_ptt_wait_timeout_sec = 1.0
    eng._qsy_post_ptt_settle_sec = 0.02
    eng._qsy_idle_settle_timeout_sec = 0.5
    eng._qsy_post_retune_settle_sec = 0.01
    eng._qsy_confirm_deadband_sec = 0.0
    eng._qsy_buffer_wait_timeout_sec = 1.0
    eng._qsy_fallback_timeout_sec = 5.0

    sent_wire: list[str] = []
    orig_send = eng.modem.send_data

    async def capture_send(payload: bytes | str) -> int:
        sent_wire.append(payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload)
        return await orig_send(payload)

    eng.modem.send_data = capture_send  # type: ignore[method-assign]
    try:
        # 1. Interactive QSO with N1AMD on CF: incoming `7 <Q:225>` (+2250 Hz -> Slot +3) auto-accepts immediately
        await eng.initiate_connect("N1AMD", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS N1AMD 500")
        await eng.handle_modem_data_bytes(b"3 <Q>de N1AMD <R+04>")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        eng.cf_qso_warn_until = 9999999999.0
        sent_wire.clear()
        events.clear()

        await eng.handle_modem_data_bytes(b"7 <Q:225>")
        assert eng.currently_sending == "<QSYR>"
        assert "6 <QSYR>" in sent_wire
        assert eng.cf_qso_warn_until == 0.0
        assert eng.qsy_state["active"] is True
        assert eng.qsy_state["auto"] is True
        assert eng.qsy_state["phase"] == "waiting_tx"
        assert eng.qsy_state["target_freq_hz"] == 14107250
        assert eng.qsy_state["target_slot"] == 3
        assert eng._qsy_retune_task is not None

        # Drain <QSYR> on CF -> retune executes -> verifying phase -> clears to idle on post-QSY reply
        await eng.modem.handle_control_line("BUFFER 0")
        await eng._qsy_retune_task
        assert eng.rig.state.frequency_hz == 14107250
        assert eng.rig.state.slot == 3
        assert eng.qsy_state["active"] is True
        assert eng.qsy_state["phase"] == "verifying"

        await eng.modem.handle_control_line("SN +05")
        assert eng.qsy_state["active"] is False
        assert eng.qsy_state["phase"] == "idle"

        # Inline station_stream notices inform the operator in chat without clutter
        sys_notices = db.query_all(
            "SELECT subject, body FROM station_stream WHERE partner_callsign = 'N1AMD' AND direction = 'sys' ORDER BY id ASC"
        )
        subjects = [r["subject"] for r in sys_notices]
        assert "Auto-QSY" in subjects
        assert "QSY Complete" in subjects
        phases_emitted = [e["data"]["phase"] for e in events if e["type"] == "qsy_update"]
        assert "waiting_tx" in phases_emitted
        assert "settling" in phases_emitted
        assert "verifying" in phases_emitted
        assert phases_emitted[-1] == "idle"
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Outgoing connect to <AWQ> peer with NO waiting VMails auto-moves off CF to a clear working slot
        # Mark Slot +1 busy via a recent CQ frame so `_pick_clear_qsy_slot()` chooses Slot +2 (14.106500 MHz)
        db.add_cqframe(2, "W1BUSY", "20m", 14105000, 500, 3, 1, "EM10aa", "")
        assert await eng._pick_clear_qsy_slot() == 2
        # Marking Slot +2 busy via an off-CF frequency row also skips Slot +2 -> Slot +3
        db.add_cqframe(1, "K2BUSY", "20m", 14106500, 500, 4, 0, "EM10aa", "")
        assert await eng._pick_clear_qsy_slot() == 3
        db.execute("DELETE FROM cqframe WHERE from_callsign = 'K2BUSY'")
        sent_wire.clear()
        events.clear()
        await eng.initiate_connect("KH7JF", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS KH7JF 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng.currently_sending == "<Q:150>"
        assert "7 <Q:150>" in sent_wire
        assert eng.qsy_state["active"] is True
        assert eng.qsy_state["auto"] is True
        assert eng.qsy_state["target_freq_hz"] == 14106500
        assert eng.qsy_state["target_slot"] == 2
        assert eng.qsy_state["can_cancel"] is True

        # Operator clicking Cancel during an active move aborts retune cleanly and resets qsy_state to idle
        cancel_res = await eng.respond_qsy(False)
        assert cancel_res["accepted"] is False
        assert cancel_res["cancelled"] is True
        assert eng.qsy_state["active"] is False
        assert eng.qsy_state["phase"] == "idle"
        assert eng.rig.state.frequency_hz == 14105000
        assert any(e["type"] == "qsy_update" and e["data"]["phase"] == "idle" for e in events)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Manual mode (`auto_accept_qsy=False`) keeps incoming invitation pending until clicked and declines cleanly
        cfg.auto_accept_qsy = False
        events.clear()
        await eng.initiate_connect("W1AW", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS W1AW 500")
        await eng.handle_modem_data_bytes(b"3 <Q>de W1AW <R+01>")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <Q:75>")
        assert eng.pending_qsy_offer_hz == 14105750
        assert eng.qsy_state["phase"] == "invitation"
        status_snap = eng.get_full_status()
        assert status_snap["station"]["auto_accept_qsy"] is False
        assert status_snap["session"]["qsy_state"]["phase"] == "invitation"
        decline_res = await eng.respond_qsy(False)
        assert decline_res["accepted"] is False
        assert eng.qsy_state["phase"] == "idle"
        w1aw_notices = db.query_all(
            "SELECT subject FROM station_stream WHERE partner_callsign = 'W1AW' AND direction = 'sys'"
        )
        assert any(r["subject"] == "QSY Declined" for r in w1aw_notices)
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        eng.modem.send_data = orig_send  # type: ignore[method-assign]
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_qsl_outbound_file_copy_and_live_transfer_events(tmp_path: object) -> None:
    """Verifies outbound QSL JPEG/SVG transfers save local copies for inline chat preview and emit live WS events."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir)
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    events: list[dict] = []

    async def broadcaster(ev: dict) -> None:
        events.append(ev)

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
    try:
        await eng.rig.set_frequency(14105750)  # Working Slot +1 (off CF)
        await eng.modem.handle_control_line("CONNECTED K7NGS N1AMD 500")
        events.clear()

        fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\x42" * 200) + b"\xff\xd9"
        res = await eng.initiate_file_send(
            "QSL_N1AMD_20261129.jpg",
            base64.b64encode(fake_jpg).decode("ascii"),
            is_inline_image=True,
        )
        assert res["filename"] == "QSL_N1AMD_20261129.jpg"
        assert res["is_inline_image"] is True
        assert ".VarAC_gzip" not in res["wire_header"]
        assert any(e["type"] == "file_tx_offered" for e in events)
        saved = eng.files.get_saved_file_path("QSL_N1AMD_20261129.jpg")
        assert saved is not None and os.path.isfile(saved[1])

        # Partner replies <SFRD> -> streams Base64 chunks & emits file_tx_streaming
        await eng.handle_modem_data_bytes(b"6 <SFRD>")
        assert any(e["type"] == "file_tx_streaming" and e["data"]["chunks"] >= 1 for e in events)

        # Partner replies <SFOK> -> records station_stream TX entry with saved file_path & emits file_tx_complete
        await eng.handle_modem_data_bytes(b"6 <SFOK>")
        assert any(e["type"] == "file_tx_complete" for e in events)
        tx_rows = db.query_all(
            "SELECT category, subject, file_path FROM station_stream WHERE partner_callsign = 'N1AMD' AND direction = 'tx' AND category = 'image'"
        )
        assert len(tx_rows) == 1
        assert tx_rows[0]["subject"] == "QSL_N1AMD_20261129.jpg"
        assert tx_rows[0]["file_path"].endswith("QSL_N1AMD_20261129.jpg")

        # Offer SVG QSL and verify partner <SFAB> emits file_tx_failed cleanly
        events.clear()
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'><text>73 de K7NGS</text></svg>" * 4
        svg_res = await eng.initiate_file_send(
            "QSL_N1AMD_20261129.svg",
            base64.b64encode(svg_bytes).decode("ascii"),
            is_inline_image=False,
        )
        assert ".VarAC_gzip" in svg_res["wire_header"]
        await eng.handle_modem_data_bytes(b"6 <SFAB>")
        assert any(e["type"] == "file_tx_failed" and e["data"]["filename"] == "QSL_N1AMD_20261129.svg" for e in events)
        assert eng.files.get_saved_file_path("../etc/passwd") is None
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_awq_vw_caller_auto_qsy_and_clear_slot_vmail_qsy(tmp_path: object) -> None:
    """Verifies caller auto-QSY on live `11 <AWQ>\\r\\n<VW>` greeting and clear-slot selection for waiting VMails."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(
        callsign="K7NGS",
        full_callsign="K7NGS",
        locator="CN86rx",
        data_dir=tmpdir,
        auto_accept_qsy=False,
        away_enabled=False,
        send_welcome_on_connect=False,
    )
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    events: list[dict] = []

    async def broadcaster(ev: dict) -> None:
        events.append(ev)

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=broadcaster)
    sent_wire: list[str] = []

    async def cap_send(payload: str | bytes) -> int:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        sent_wire.append(text)
        return len(text.encode("utf-8"))

    eng.modem.send_data = cap_send  # type: ignore[method-assign]
    eng.modem.state.data_connected = True
    try:
        # 1. Relay VO1CBL greets with live-captured `11 <AWQ>\r\n<VW>` (split across 2 L1 chunks)
        # Even with auto_accept_qsy=False and no outbound VMail, caller defers handshake & auto-QSYs off CF!
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS VO1CBL 500")
        await eng.handle_modem_data_bytes(b"11 <AWQ>\r")
        await eng.handle_modem_data_bytes(b"\n<VW>")
        assert eng._deferred_awq_handshake is True
        assert any(w == "6 <Q:75>" for w in sent_wire)
        assert not any("de K7NGS" in w for w in sent_wire)
        assert any(e["type"] == "vmail_waiting" and e["data"]["callsign"] == "VO1CBL" for e in events)
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream")]
        assert any("[VMAIL WAITING] VO1CBL" in e for e in ds_entries)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Outbound waiting VMail against <AWQ> peer when Slot +1 is occupied picks clear Slot +2 (`7 <Q:150>`)
        sent_wire.clear()
        eng.pending_qsy_offer_hz = None
        db.add_cqframe(
            frame_type_id=2,
            from_callsign="BUSY1",
            band="20m",
            frequency=14105750,
            bandwidth=500,
            snr=-5,
            slot=1,
            locator="DM79",
            data="CQ",
        )
        eng.vmail.compose_vmail(to_callsign="W0TRM", subject="Clear Slot", msg="Test body")
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS W0TRM 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert any(w == "7 <Q:150>" for w in sent_wire)
        assert not any(w == "6 <Q:75>" for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Live-captured KD6HWZ frame: banner/leftover plain text + `\r\n<AWQ>` on CF still defers handshake,
        # suppresses any CF Away auto-reply, and immediately auto-proposes clear-slot QSY off CF!
        sent_wire.clear()
        eng.pending_qsy_offer_hz = None
        eng.config.auto_accept_qsy = True
        eng.config.away_enabled = True
        eng.config.away_auto_qsy = False
        db.execute("DELETE FROM cqframe")
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        live_kd6hwz = (
            "141 ---\r\nDan, in regards to VHF gateway, I run Icom IC-2720 as base connected to "
            "DRA-SR-RJ45 (SignaLink replacement) for VHF/UHF digital.>\r\n<AWQ>"
        )
        await eng.handle_modem_data_bytes(live_kd6hwz.encode("utf-8"))
        assert eng._deferred_awq_handshake is True
        assert any(w == "6 <Q:75>" for w in sent_wire)
        assert not any("de K7NGS" in w for w in sent_wire)
        assert not any("Currently away" in w for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 4. Split `5 <AWQ>` (no auto-QSY when auto_accept_qsy=False & no outbound VMail) followed by separate `4 <VW>`
        # still triggers auto-QSY off CF on the `<VW>` packet so waiting VMails are collected instead of stalling!
        sent_wire.clear()
        eng.pending_qsy_offer_hz = None
        eng.config.auto_accept_qsy = False
        eng.config.away_enabled = False
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._deferred_awq_handshake is True
        assert eng.pending_qsy_offer_hz is None
        await eng.handle_modem_data_bytes(b"4 <VW>")
        assert eng.pending_qsy_offer_hz == 14105750
        assert any(w == "6 <Q:75>" for w in sent_wire)
        assert not any("de K7NGS" in w for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 5. Late `<AWQ>` arriving in packet #2 after CF handshake already sent still proposes clear-slot QSY off CF
        sent_wire.clear()
        eng.pending_qsy_offer_hz = None
        eng.config.auto_accept_qsy = True
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"15 de KD6HWZ <R+11>")
        assert eng.outgoing_handshake_sent is True
        assert eng.pending_qsy_offer_hz is None
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng.pending_qsy_offer_hz == 14105750
        assert any(w == "6 <Q:75>" for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 6. Concurrent `_maybe_auto_propose_awq_qsy` invocations are serialized by `_awq_qsy_lock`
        # so rapid split packets never emit duplicate `<Q:...>` proposals.
        sent_wire.clear()
        eng.pending_qsy_offer_hz = None
        eng.config.auto_accept_qsy = True
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        eng.partner_profile["away_auto_qsy"] = True
        r1, r2 = await asyncio.gather(
            eng._maybe_auto_propose_awq_qsy("KD6HWZ", saw_vmail_waiting=True),
            eng._maybe_auto_propose_awq_qsy("KD6HWZ", saw_vmail_waiting=True),
        )
        assert sorted([r1, r2]) == [False, True]
        assert sum(1 for w in sent_wire if w == "6 <Q:75>") == 1
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_periodic_beacon_timer_guards_backoff_and_config_updates(tmp_path: object) -> None:
    """Verifies periodic unconnected KISS beacons fire on schedule when idle/clear on CF and respect all RF guards."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(
        callsign="K7NGS",
        full_callsign="K7NGS",
        locator="CN86",
        data_dir=tmpdir,
        beacon_enabled=True,
        beacon_interval_min=15,
        rigctld_default_cf_hz=145575000,
        rigctld_default_mode="PKTFM",
        grid_buster_interlock_enabled=False,
    )
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)
    sent_kiss: list[bytes] = []

    async def cap_kiss(frame: bytes) -> None:
        sent_kiss.append(frame)

    eng.modem.send_kiss_frame = cap_kiss  # type: ignore[method-assign]
    eng._last_psk_poll_ts = 9_999_999_999.0
    try:
        await eng.rig.set_frequency(145575000)

        # 1. Offline (KISS/Control disconnected) never fires even when interval has elapsed
        eng._last_beacon_ts = 1.0
        await eng._telemetry_tick_once()
        assert sent_kiss == []

        # 2. Connect modem sockets, but block with BUSY -> must wait for channel clear
        eng.modem.state.control_connected = True
        eng.modem.state.data_connected = True
        eng.modem.state.kiss_connected = True
        eng.modem.state.busy = True
        await eng._telemetry_tick_once()
        assert sent_kiss == []

        # 3. Off Calling Frequency -> must never send unconnected beacon off CF
        eng.modem.state.busy = False
        await eng.rig.set_slot(1)
        assert eng.rig.state.on_calling_freq is False
        await eng._telemetry_tick_once()
        assert sent_kiss == []

        # 4. Back on CF, idle & clear -> fires exactly one beacon, logs to datastream, and resets timer
        await eng.rig.set_frequency(145575000)
        assert eng.rig.state.on_calling_freq is True
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1
        assert eng._last_beacon_tx_ts > 0.0
        ds_entries = [r["entry"] for r in db.query_all("SELECT entry FROM datastream")]
        assert any("[BEACON] Periodic beacon sent on 2m (145.575000 MHz)" in e for e in ds_entries)

        # Status payload reports periodic beacon telemetry
        st = eng.get_full_status()["station"]
        assert st["beacon_enabled"] is True
        assert st["beacon_interval_min"] == 15
        assert st["last_beacon_tx_ts"] > 0.0
        assert 800 <= st["next_beacon_in_sec"] <= 900

        # Immediate follow-up tick does NOT re-transmit before interval elapses
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1

        # 5. Disabled or PTT-disabled skips transmission even when overdue
        eng._last_beacon_ts = 1.0
        cfg.beacon_enabled = False
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1
        assert eng.get_full_status()["station"]["next_beacon_in_sec"] == 0

        # Re-enabling via apply_config_updates starts a fresh interval (no immediate surprise TX)
        await eng.apply_config_updates({"beacon_enabled": True, "beacon_interval_min": 30})
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1

        cfg.ptt_disabled = True
        eng._last_beacon_ts = 1.0
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1
        cfg.ptt_disabled = False

        # 6. Interlock block applies backoff rather than spamming every tick, then recovers after backoff
        eng._last_beacon_ts = 1.0
        eng._periodic_beacon_retry_backoff_sec = 60.0
        interlock_calls = 0

        async def blocked_interlock(**_kwargs: object) -> dict[str, object]:
            nonlocal interlock_calls
            interlock_calls += 1
            return {"allowed": False, "reason": "Port 2235 busy"}

        eng.ensure_tx_interlock_lease = blocked_interlock  # type: ignore[method-assign]
        await eng._telemetry_tick_once()
        assert len(sent_kiss) == 1
        assert interlock_calls == 1
        assert eng._next_periodic_beacon_retry_ts > 0.0
        # Next tick inside backoff window skips ensure_tx_interlock_lease
        await eng._telemetry_tick_once()
        assert interlock_calls == 1

        # 7. Mid-write KISS disconnect returns transmitted=False and does NOT advance _last_beacon_ts
        async def allowed_interlock(**_kwargs: object) -> dict[str, object]:
            return {"allowed": True}

        async def drop_kiss(_frame: bytes) -> None:
            eng.modem.state.kiss_connected = False

        eng.ensure_tx_interlock_lease = allowed_interlock  # type: ignore[method-assign]
        eng.modem.send_kiss_frame = drop_kiss  # type: ignore[method-assign]
        eng._last_beacon_ts = 1.0
        eng._next_periodic_beacon_retry_ts = 0.0
        drop_res = await eng.transmit_beacon(operator_initiated=False)
        assert drop_res["transmitted"] is False
        assert eng._last_beacon_ts == 1.0

        # 8. Concurrent periodic beacon calls serialize via _beacon_lock and emit exactly one beacon
        eng.modem.state.kiss_connected = True
        concurrent_sent: list[bytes] = []

        async def slow_kiss(frame: bytes) -> None:
            await asyncio.sleep(0.02)
            concurrent_sent.append(frame)

        eng.modem.send_kiss_frame = slow_kiss  # type: ignore[method-assign]
        eng._last_beacon_ts = 1.0
        eng._next_periodic_beacon_retry_ts = 0.0
        import time as _time

        now_val = _time.time()
        r1, r2 = await asyncio.gather(
            eng._maybe_transmit_periodic_beacon(now_val),
            eng._maybe_transmit_periodic_beacon(now_val),
        )
        assert sorted([r1, r2]) == [False, True]
        assert len(concurrent_sent) == 1

        # 9. Config validation rejects out-of-range beacon_interval_min
        with pytest.raises(ValueError, match="beacon_interval_min"):
            await eng.apply_config_updates({"beacon_interval_min": 0})
        with pytest.raises(ValueError, match="beacon_interval_min"):
            await eng.apply_config_updates({"beacon_interval_min": 2000})
    finally:
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_disconnect_cf_return_post_ptt_settle_and_idle_recovery() -> None:
    """Verifies disconnect waits post-PTT settle before CF return, recovers a missed retune on idle tick, and yields to manual tune."""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig(
            callsign="K7NGS",
            full_callsign="K7NGS",
            locator="CN86rx",
            data_dir=tmpdir,
            auto_return_cf_on_disconnect=True,
            beacon_enabled=False,
        )
        db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
        eng = XaracSessionEngine(config=cfg, db=db)
        eng._disconnect_cf_return_settle_sec = 0.03
        eng.rig.state.connected = True
        eng.rig.state.initialized = True
        eng.rig._update_band_and_slot(14105000)
        eng.modem.state.control_connected = True
        eng.modem.state.data_connected = True
        eng.modem.state.kiss_connected = True

        # Prevent background poll_telemetry from overwriting simulated VFO state
        async def _noop_poll() -> dict[str, object]:
            return eng.rig.get_status_dict()

        eng.rig.poll_telemetry = _noop_poll  # type: ignore[method-assign]
        eng.modem.set_bandwidth = AsyncMock()  # type: ignore[method-assign]

        fail_first = {"count": 1}

        async def _flaky_set_freq(hz: int, **_kwargs: object) -> int:
            if fail_first["count"] > 0:
                fail_first["count"] -= 1
                # Simulate rig rejecting/ignoring CF return during TX->RX unkey tail
                return eng.rig.state.frequency_hz
            eng.rig._update_band_and_slot(hz)
            return eng.rig.state.frequency_hz

        eng.rig.set_frequency = AsyncMock(side_effect=_flaky_set_freq)  # type: ignore[method-assign]
        try:
            # 1. Connect on CF (14.105000), QSY to Slot +1 (14.105750), release PTT, then DISCONNECTED
            await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
            eng.rig._update_band_and_slot(14105750)
            assert eng.rig.state.on_calling_freq is False
            await eng.handle_modem_control_event("PTT OFF")
            t0 = asyncio.get_running_loop().time()
            await eng.handle_modem_control_event("DISCONNECTED")
            elapsed = asyncio.get_running_loop().time() - t0
            assert elapsed >= 0.02

            # First CF return failed -> VFO still on 14105750 and pending CF recovery armed
            assert eng.rig.state.frequency_hz == 14105750
            assert eng._pending_cf_return_freq_hz == 14105000

            # 2. Next idle telemetry tick automatically recovers VFO back to 14.105000 MHz + BW500
            await eng._telemetry_tick_once()
            assert eng.rig.state.frequency_hz == 14105000
            assert eng.rig.state.on_calling_freq is True
            assert eng._pending_cf_return_freq_hz is None

            # 3. If rigctld dropped mid-QSO on a live rig, disconnect defers CF return until reconnect
            await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
            eng.rig._update_band_and_slot(14105750)
            eng.rig.state.connected = False
            await eng.handle_modem_control_event("DISCONNECTED")
            assert eng.rig.state.frequency_hz == 14105750
            assert eng._pending_cf_return_freq_hz == 14105000

            # Manual tune clears pending CF recovery so telemetry tick never fights the operator
            eng.note_manual_tune()
            assert eng._pending_cf_return_freq_hz is None
            eng.rig.state.connected = True
            await eng._telemetry_tick_once()
            assert eng.rig.state.frequency_hz == 14105750
        finally:
            await eng.shutdown()
            db.close()


@pytest.mark.asyncio
async def test_incoming_qsy_prioritizes_qsyr_defers_welcome_and_follows_early_peer_jump(tmp_path: object) -> None:
    """Reproduces Dec 10 KD6HWZ #12/#13 & W7RWH incoming QSY deadlocks: prioritizes <QSYR> & follows silent peer."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(
        callsign="K7NGS",
        full_callsign="K7NGS",
        locator="CN86rx",
        data_dir=tmpdir,
        away_enabled=True,
        away_auto_qsy=False,
        auto_accept_qsy=True,
        send_welcome_on_connect=True,
        send_welcome_when_away=True,
    )
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng._qsy_ptt_start_grace_sec = 0.01
    eng._qsy_ptt_wait_timeout_sec = 1.0
    eng._qsy_post_ptt_settle_sec = 0.02
    eng._qsy_idle_settle_timeout_sec = 0.2
    eng._qsy_post_retune_settle_sec = 0.01
    eng._qsy_confirm_deadband_sec = 0.0
    eng._qsy_incoming_peer_jump_timeout_sec = 0.08
    eng._qsy_buffer_wait_timeout_sec = 5.0
    eng._qsy_fallback_timeout_sec = 5.0
    sent_wire: list[str] = []
    orig_send = eng.modem.send_data

    async def capture_send(payload: bytes | str) -> int:
        sent_wire.append(payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload)
        return await orig_send(payload)

    eng.modem.send_data = capture_send  # type: ignore[method-assign]
    try:
        # Incoming call queues: currently_sending = `de K7NGS ... <AWAY>`, in_queue = [`<Q>`, `Welcome...`]
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED KD6HWZ K7NGS 500")
        assert eng.currently_sending.startswith("de K7NGS ")
        assert eng.in_queue[0] == "<Q>"
        assert any("Welcome KD6HWZ" in item for item in eng.in_queue)

        # Remote Windows VarAC sends 8 <Q:-150> (-1500 Hz -> 14103500) before de K7NGS drains
        await eng.handle_modem_data_bytes(b"8 <Q:-150>")
        # `<Q>` must be dropped, Welcome deferred off CF, and `<QSYR>` inserted at the front of in_queue
        assert "<Q>" not in eng.in_queue
        assert eng.in_queue == ["<QSYR>"]
        assert "Welcome KD6HWZ" in eng._deferred_qsy_welcome
        retune_task = eng._qsy_retune_task
        assert retune_task is not None

        # Simulate peer jumping off CF immediately (zero peer RX, no BUFFER 0, modem pulsing PTT for c12/c49)
        await eng.modem.handle_control_line("PTT ON")
        await asyncio.sleep(0.03)
        await eng.modem.handle_control_line("PTT OFF")
        await asyncio.wait_for(retune_task, timeout=0.6)

        # Must have followed peer to 14103500 Hz instead of stalling 60s on CF, with fallback armed;
        # deferred Welcome waits until link is confirmed (or fallback restores CF) so it never clogs an empty slot.
        assert eng.rig.state.frequency_hz == 14103500
        assert eng.rig.state.slot == -2
        assert eng._qsy_fallback_task is not None and not eng._qsy_fallback_task.done()
        assert "Welcome KD6HWZ" in eng._deferred_qsy_welcome

        # Working-slot RX confirmation (`SN +12.0`) cancels fallback and flushes deferred Welcome cleanly
        await eng.modem.handle_control_line("SN +12.0")
        assert eng._deferred_qsy_welcome == ""
        assert any("Welcome KD6HWZ" in item for item in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 2. Fallback path: if peer never replies on target slot, fallback restores CF AND restores deferred Welcome
        eng._qsy_fallback_timeout_sec = 0.08
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED KD6HWZ K7NGS 500")
        await eng.handle_modem_data_bytes(b"8 <Q:-150>")
        assert "Welcome KD6HWZ" in eng._deferred_qsy_welcome
        retune_task_fb = eng._qsy_retune_task
        assert retune_task_fb is not None
        await asyncio.wait_for(retune_task_fb, timeout=0.6)
        assert eng.rig.state.frequency_hz == 14103500
        fb_task = eng._qsy_fallback_task
        assert fb_task is not None
        await asyncio.wait_for(fb_task, timeout=0.5)
        assert eng.rig.state.frequency_hz == 14105000
        assert eng._deferred_qsy_welcome == ""
        assert any("Welcome KD6HWZ" in item for item in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")

        # 3. Cancel path: cancelling pending QSY on CF restores deferred Welcome immediately without data loss
        eng._qsy_fallback_timeout_sec = 5.0
        await eng.rig.set_frequency(14105000)
        await eng.modem.handle_control_line("CONNECTED KD6HWZ K7NGS 500")
        await eng.handle_modem_data_bytes(b"8 <Q:-150>")
        assert "Welcome KD6HWZ" in eng._deferred_qsy_welcome
        cancel_res = await eng.respond_qsy(False)
        assert cancel_res.get("cancelled") is True
        assert eng._deferred_qsy_welcome == ""
        assert any("Welcome KD6HWZ" in item for item in eng.in_queue)
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        eng.modem.send_data = orig_send  # type: ignore[method-assign]
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_qsy_confirm_deadband_rejects_pre_retune_bleedthrough_and_keeps_fallback(tmp_path: object) -> None:
    """Reproduces Dec 9 QSO #3 & Dec 10 QSO #13: pre-retune RX bleed-through must not cancel 35s QSY fallback."""
    tmpdir = str(tmp_path)
    cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", locator="CN86rx", data_dir=tmpdir, auto_accept_qsy=True)
    db = XaracDatabase(os.path.join(tmpdir, "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng._qsy_ptt_start_grace_sec = 0.01
    eng._qsy_ptt_wait_timeout_sec = 1.0
    eng._qsy_post_ptt_settle_sec = 0.02
    eng._qsy_idle_settle_timeout_sec = 0.2
    eng._qsy_post_retune_settle_sec = 0.01
    eng._qsy_confirm_deadband_sec = 0.18
    eng._qsy_buffer_wait_timeout_sec = 1.0
    eng._qsy_fallback_timeout_sec = 0.25
    try:
        # 1. Pre-retune `4 <VW>` + `SN +20` arriving within deadband must NOT confirm QSY -> fallback restores CF
        await eng.rig.set_frequency(14105000)
        await eng.initiate_connect("KD6HWZ", bandwidth=500, is_ping=False)
        await eng.modem.handle_control_line("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"5 <AWQ>")
        assert eng._qsy_retune_task is not None
        retune_task = eng._qsy_retune_task
        await eng.modem.handle_control_line("BUFFER 0")
        await asyncio.wait_for(retune_task, timeout=0.5)
        assert eng.rig.state.frequency_hz == 14105750
        assert eng._qsy_fallback_task is not None

        # Inject trailing CF `4 <VW>` & `SN +20` immediately (< 0.18s deadband)
        await eng.modem.handle_control_line("SN +20.0")
        await eng.handle_modem_data_bytes(b"4 <VW>")
        assert eng._qsy_activity_seen is False
        assert eng.qsy_state["phase"] == "verifying"
        assert eng._qsy_fallback_task is not None and not eng._qsy_fallback_task.done()

        # Without genuine post-deadband activity, fallback MUST restore 14.105000 MHz
        await asyncio.wait_for(eng._qsy_fallback_task, timeout=0.6)
        assert eng.rig.state.frequency_hz == 14105000
        assert eng.qsy_state["active"] is False

        # 2. Genuine post-deadband RX (`SN +12` after > 0.18s) DOES confirm QSY and keeps Slot +1
        eng._qsy_fallback_timeout_sec = 0.6
        await eng.modem.handle_control_line("BUFFER 0")  # drain <TL>
        await eng.modem.handle_control_line("BUFFER 0")  # drain deferred handshake
        await eng.request_qsy(slot=1)
        retune_task2 = eng._qsy_retune_task
        assert retune_task2 is not None
        await eng.modem.handle_control_line("BUFFER 0")
        await asyncio.wait_for(retune_task2, timeout=0.5)
        assert eng.rig.state.frequency_hz == 14105750
        fb2 = eng._qsy_fallback_task
        assert fb2 is not None
        await asyncio.sleep(0.22)  # past 0.18s deadband
        await eng.modem.handle_control_line("SN +12.0")
        assert eng._qsy_activity_seen is True
        assert eng.qsy_state["active"] is False
        await asyncio.sleep(0)
        assert fb2.cancelled() or fb2.done()
        assert eng.rig.state.frequency_hz == 14105750
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        await eng.shutdown()
        db.close()
