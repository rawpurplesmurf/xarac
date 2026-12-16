"""Unit tests for RigctldClient (7-step startup conditioning, drift detection, Slot Sniffer) and XaraModemClient."""

from __future__ import annotations

import asyncio
import socket
from unittest.mock import patch
import pytest

from xarac.config import StationConfig
from xarac.kiss_engine import (
    KISS_GENERIC_CMD,
    build_beacon_frame,
    decode_ax25_ui_kiss,
    encode_ax25_ui_kiss,
    kiss_escape,
)
from xarac.modem_xara import XaraModemClient
from xarac.rig_client import RigctldClient


_REAL_OPEN_CONNECTION = asyncio.open_connection


class MockRigctldServer:
    """In-memory async socketpair mock of Hamlib rigctld (:4532)."""

    def __init__(self) -> None:
        self.ptt = "1"  # Simulate radio left keyed or in odd state
        self.vfo = "VFOB"
        self.split = "1"
        self.freq = "7074000"  # FT8 frequency on 40m
        self.mode = "LSB"
        self.passband = "500"  # Narrow CW filter left enabled
        self.s_meter = "-65"
        self.reject_pktusb = False
        self.reject_rit_xit = False
        self.reject_vfo = False
        self.hang_vfo_once = False
        self.transient_rprt9_once: set[str] = set()
        self.ignore_freq_writes_remaining: int = 0
        self.slope_low: int | None = None
        self.slope_high: int | None = None
        self.slope_usb_only = False
        self.fixed_passband: str | None = None
        self.commands_received: list[str] = []
        self._tasks: list[asyncio.Task] = []

    async def open_client_streams(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        s_client, s_server = socket.socketpair()
        r_client, w_client = await _REAL_OPEN_CONNECTION(sock=s_client)
        r_server, w_server = await _REAL_OPEN_CONNECTION(sock=s_server)
        self._tasks.append(asyncio.create_task(self._handle_client(r_server, w_server)))
        return r_client, w_client

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                cmd = raw.decode("ascii").strip()
                self.commands_received.append(cmd)
                if cmd in self.transient_rprt9_once:
                    self.transient_rprt9_once.remove(cmd)
                    writer.write(b"RPRT -9\n")
                    await writer.drain()
                    continue
                if cmd == "t":
                    writer.write(f"{self.ptt}\n".encode("ascii"))
                elif cmd.startswith("T "):
                    self.ptt = cmd.split()[1]
                    writer.write(b"RPRT 0\n")
                elif cmd == "v":
                    if self.hang_vfo_once:
                        self.hang_vfo_once = False
                        await asyncio.sleep(5.0)
                        continue
                    if self.reject_vfo:
                        writer.write(b"RPRT -11\n")
                    else:
                        writer.write(f"{self.vfo}\n".encode("ascii"))
                elif cmd.startswith("V "):
                    self.vfo = cmd.split()[1]
                    writer.write(b"RPRT 0\n")
                elif cmd == "s":
                    writer.write(f"{self.split}\n{self.vfo}\n".encode("ascii"))
                elif cmd.startswith("S "):
                    self.split = cmd.split()[1]
                    writer.write(b"RPRT 0\n")
                elif cmd == "f":
                    writer.write(f"{self.freq}\n".encode("ascii"))
                elif cmd.startswith("F "):
                    if self.ignore_freq_writes_remaining > 0:
                        self.ignore_freq_writes_remaining -= 1
                    else:
                        self.freq = cmd.split()[1]
                    writer.write(b"RPRT 0\n")
                elif cmd == "m":
                    writer.write(f"{self.mode}\n{self.passband}\n".encode("ascii"))
                elif cmd.startswith("M "):
                    parts = cmd.split()
                    req_mode = parts[1]
                    if self.reject_pktusb and req_mode in ("PKTUSB", "PKTFM"):
                        writer.write(b"RPRT -11\n")
                    else:
                        self.mode = req_mode
                        if self.fixed_passband is not None:
                            self.passband = self.fixed_passband
                        else:
                            self.passband = parts[2] if len(parts) > 2 else "3000"
                        writer.write(b"RPRT 0\n")
                elif cmd in ("U RIT 0", "U XIT 0", "J 0", "Z 0"):
                    writer.write(b"RPRT -1\n" if self.reject_rit_xit else b"RPRT 0\n")
                elif cmd == "l SLOPE_LOW":
                    if self.slope_low is None or (self.slope_usb_only and self.mode not in ("USB", "LSB")):
                        writer.write(b"RPRT -1\n")
                    else:
                        writer.write(f"{self.slope_low}\n".encode("ascii"))
                elif cmd == "l SLOPE_HIGH":
                    if self.slope_high is None or (self.slope_usb_only and self.mode not in ("USB", "LSB")):
                        writer.write(b"RPRT -1\n")
                    else:
                        writer.write(f"{self.slope_high}\n".encode("ascii"))
                elif cmd.startswith("L SLOPE_LOW "):
                    if self.slope_low is None:
                        writer.write(b"RPRT -1\n")
                    else:
                        self.slope_low = int(cmd.split()[2])
                        writer.write(b"RPRT 0\n")
                elif cmd.startswith("L SLOPE_HIGH "):
                    if self.slope_high is None:
                        writer.write(b"RPRT -1\n")
                    else:
                        self.slope_high = int(cmd.split()[2])
                        writer.write(b"RPRT 0\n")
                elif cmd == "l STRENGTH":
                    writer.write(f"{self.s_meter}\n".encode("ascii"))
                else:
                    writer.write(b"RPRT 0\n")
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()


@pytest.mark.asyncio
async def test_rigctld_7_step_startup_conditioning_drift_and_sniffer() -> None:
    mock_rig = MockRigctldServer()
    mock_rig.reject_pktusb = True  # Test automatic fallback from PKTUSB -> USB

    async def fake_open_connection(_host: str, _port: int):
        return await mock_rig.open_client_streams()

    try:
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            cfg = StationConfig(
                rigctld_host="127.0.0.1",
                rigctld_port=4532,
                rigctld_init_on_startup=True,
                rigctld_tune_default_cf_on_startup=True,
                rigctld_default_cf_hz=14105000,
                rigctld_ptt_enabled=True,
            )
            client = RigctldClient(cfg)
            ok = await client.connect()
            assert ok is True
            assert client.state.initialized is True
            assert client._vfo_supported is True
            assert client.state.ptt is False
            assert client.state.vfo == "VFOA"
            assert client.state.split_enabled is False
            assert client.state.frequency_hz == 14105000
            assert client.state.band == "20m"
            assert client.state.on_calling_freq is True
            assert client.state.mode == "USB"  # Fallback after PKTUSB rejected
            assert client.state.passband_hz == 3000
            assert client.initial_rig_state["mode"] == "LSB"
            assert client.initial_rig_state["frequency_hz"] == 7074000

            # Test Slot tuning (+2 slots = +1500 Hz -> 14106500 Hz)
            await client.set_slot(2, band="20m")
            assert client.state.frequency_hz == 14106500
            assert client.state.slot == 2
            assert client.state.on_calling_freq is False

            # Test Slot Sniffer hold and release
            await client.set_slot_sniffer(True, slot=4)
            assert client.state.sniffer_active is True
            assert client.state.frequency_hz == 14108000
            # PTT must be blocked while sniffer is active
            assert await client.set_ptt(True) is False
            await client.set_slot_sniffer(False)
            assert client.state.sniffer_active is False
            assert client.state.frequency_hz == 14106500

            # Simulate external application changing radio to CW / 400 Hz narrow filter
            mock_rig.mode = "CW"
            mock_rig.passband = "400"
            await client.poll_telemetry()
            assert client.state.drift_detected is True
            assert "CW" in client.state.drift_reason

            # Pre-TX auto-fix drift when PTT is asserted
            mock_rig.reject_pktusb = False
            assert await client.set_ptt(True) is True
            assert client.state.drift_detected is False
            assert client.state.mode == "PKTUSB"
            await client.set_ptt(False)

            # Abort PTT if drift is detected and rigctld is disconnected so drift cannot be cleared
            client.state.drift_detected = True
            client.state.connected = False
            assert await client.set_ptt(True) is False
            assert client.state.ptt is False
            client.state.drift_detected = False
            client.state.connected = True

            # Restore initial snapshot
            restored = await client.restore_initial_state()
            assert restored["restored"] is True
            assert client.state.mode == "LSB"
            assert client.state.frequency_hz == 7074000

            await client.disconnect()
    finally:
        await mock_rig.stop()


@pytest.mark.asyncio
async def test_xara_modem_client_tcp_sockets_and_events() -> None:
    ctrl_received: list[str] = []
    data_received: list[bytes] = []
    kiss_received: list[bytes] = []
    tasks: list[asyncio.Task] = []
    orig_open = asyncio.open_connection

    async def handle_ctrl(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"IAMALIVE\rPTT ON\rSN -5\rBITRATE (4) 550 BPS\rCONNECTED K1ABC W1AW 2300\rBUFFER 64\rBUFFEREMPTY\rPTT OFF\r")
        await writer.drain()
        try:
            data = await asyncio.wait_for(reader.read(512), timeout=0.3)
            ctrl_received.append(data.decode("ascii", errors="replace"))
        except asyncio.TimeoutError:
            pass
        writer.close()

    async def handle_data(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"de<FC:W1AW><R+02>")
        await writer.drain()
        try:
            d = await asyncio.wait_for(reader.read(512), timeout=0.3)
            data_received.append(d)
        except asyncio.TimeoutError:
            pass
        writer.close()

    async def handle_kiss(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(build_beacon_frame("W1AW", "FN31pr"))
        await writer.drain()
        try:
            k = await asyncio.wait_for(reader.read(512), timeout=0.3)
            kiss_received.append(k)
        except asyncio.TimeoutError:
            pass
        writer.close()

    async def fake_open(host: str, port: int):
        s_c, s_s = socket.socketpair()
        rc, wc = await orig_open(sock=s_c)
        rs, ws = await orig_open(sock=s_s)
        if port == 8300:
            tasks.append(asyncio.create_task(handle_ctrl(rs, ws)))
        elif port == 8301:
            tasks.append(asyncio.create_task(handle_data(rs, ws)))
        else:
            tasks.append(asyncio.create_task(handle_kiss(rs, ws)))
        return rc, wc

    try:
        with patch("asyncio.open_connection", side_effect=fake_open):
            cfg = StationConfig(
                callsign="K1ABC",
                xara_host="127.0.0.1",
                xara_control_port=8300,
                xara_data_port=8301,
                xara_kiss_port=8100,
            )
            events_seen: list[str] = []
            bytes_seen: list[bytes] = []
            kiss_seen: list[bytes] = []

            async def on_ctrl(line: str) -> None:
                events_seen.append(line)

            async def on_data(chunk: bytes) -> None:
                bytes_seen.append(chunk)

            async def on_kiss(frame: bytes) -> None:
                kiss_seen.append(frame)

            modem = XaraModemClient(cfg, on_control_event=on_ctrl, on_data_bytes=on_data, on_kiss_frame=on_kiss)
            status = await modem.connect_all()
            assert status == {"control": True, "data": True, "kiss": True}

            await modem.connect_station("W1AW", via="K1DIGI", bw_hz=2300, is_ping=True)
            await modem.send_data("Hello W1AW")
            await modem.send_kiss_frame(build_beacon_frame("K1ABC", "FN42"))
            await asyncio.sleep(0.15)

            assert modem.state.connected_callsign == "W1AW"
            assert modem.state.his_snr_last == -5
            assert modem.state.speed_level == 4
            assert modem.state.bitrate_bps == 550
            assert len(bytes_seen) >= 1
            assert len(kiss_seen) >= 1

            await modem.clear_tx_buffer()
            await modem.abort_station()
            await modem.disconnect_station()
            await modem.handle_control_line("PENDING")
            assert modem.state.link_state == "PENDING"
            await modem.handle_control_line("CANCELPENDING")
            assert modem.state.link_state == "DISCONNECTED"
            await modem.handle_control_line("BUSY ON")
            assert modem.state.busy is True
            await modem.handle_control_line("BUSY OFF")
            assert modem.state.busy is False
            await modem.handle_control_line("DISCONNECTED")
            await modem.disconnect_all()
    finally:
        for t in tasks:
            t.cancel()


@pytest.mark.asyncio
async def test_live_varac_kiss_0x01_0x02_and_xara_dialect() -> None:
    # 1. Real over-the-air 20m VarAC Generic (0x02) 20-byte compact beacon & CQ captured on IC-705
    live_beacon = kiss_escape(b"20OEM67DRKE4ZV      ", cmd=KISS_GENERIC_CMD)
    dec_beacon = decode_ax25_ui_kiss(live_beacon)
    assert dec_beacon is not None
    assert dec_beacon.frame_type == "BEACON"
    assert dec_beacon.from_callsign == "KE4ZV"
    assert dec_beacon.locator == "EM67DR"
    assert dec_beacon.flags is not None and dec_beacon.flags["vmail_parking_allowed"] is True

    live_cq = kiss_escape(b"2BODM79OPKD0REX     ", cmd=KISS_GENERIC_CMD)
    dec_cq = decode_ax25_ui_kiss(live_cq)
    assert dec_cq is not None
    assert dec_cq.frame_type == "CQ"
    assert dec_cq.from_callsign == "KD0REX"
    assert dec_cq.locator == "DM79OP"
    assert dec_cq.slot == 2

    # 2. Real over-the-air 20m VarAC Ax25Long (0x01) 7-char callsign frames (^NC3Z and ~39D8)
    raw_pf_req = bytes.fromhex("c0018298984040404060ae60a8a49a40406103f05e4e43335ac0")
    dec_pf_req = decode_ax25_ui_kiss(raw_pf_req)
    assert dec_pf_req is not None
    assert dec_pf_req.frame_type == "PATHFINDER_REQ"
    assert dec_pf_req.from_callsign == "W0TRM"
    assert dec_pf_req.to_callsign == "ALL"
    assert dec_pf_req.message == "NC3Z"

    raw_pf_resp = bytes.fromhex("c001ae60a8a49a4040609c608a8c9c40406103f07e33394438c0")
    dec_pf_resp = decode_ax25_ui_kiss(raw_pf_resp)
    assert dec_pf_resp is not None
    assert dec_pf_resp.frame_type == "PATHFINDER_RESP"
    assert dec_pf_resp.from_callsign == "N0EFN"
    assert dec_pf_resp.to_callsign == "W0TRM"
    assert dec_pf_resp.message == "~39D8"

    # 3. VarAC Slot-encoded CQ frames on Ax25Long (0x01): CQF2 (+2), CQ3 (-3), CQFA (+10)
    cq_pos = encode_ax25_ui_kiss("K7NGS", "CQF2", "CQ K7NGS Dan CN86rx", long_call=True)
    dec_cq_pos = decode_ax25_ui_kiss(cq_pos)
    assert dec_cq_pos is not None
    assert dec_cq_pos.frame_type == "CQ"
    assert dec_cq_pos.from_callsign == "K7NGS"
    assert dec_cq_pos.slot == 2
    assert dec_cq_pos.locator == "CN86rx"

    cq_neg = encode_ax25_ui_kiss("K7NGS", "CQ3", "CQ K7NGS CN86", long_call=True)
    dec_cq_neg = decode_ax25_ui_kiss(cq_neg)
    assert dec_cq_neg is not None and dec_cq_neg.slot == -3

    cq_alpha = encode_ax25_ui_kiss("K7NGS", "CQFA", "CQ EMCOMM K7NGS CN86rx", long_call=True)
    dec_cq_alpha = decode_ax25_ui_kiss(cq_alpha)
    assert dec_cq_alpha is not None and dec_cq_alpha.slot == 10 and dec_cq_alpha.cq_type == "CQ EMCOMM"

    # 4. xara CLEANTXBUFFER BUFFEREMPTY, BITRATE (1) 14 bps RX, SN -3.8, CONNECTED VIA NARROW
    cfg = StationConfig(callsign="K7NGS", rigctld_ptt_enabled=False)
    modem = XaraModemClient(cfg)
    modem.state.tx_buffer_bytes = 128
    await modem.handle_control_line("CLEANTXBUFFER BUFFEREMPTY")
    assert modem.state.tx_buffer_bytes == 0
    await modem.handle_control_line("SN -3.8")
    assert modem.state.his_snr_last == -4
    await modem.handle_control_line("BITRATE (1)  14 bps RX")
    assert modem.state.speed_level == 1
    assert modem.state.bitrate_bps == 14
    await modem.handle_control_line("CONNECTED K7NGS W1AW VIA K7DIGI NARROW")
    assert modem.state.connected_callsign == "W1AW"
    assert modem.state.bandwidth_hz == 500

    # Mid-link BW changes must be skipped (VARA/xara responds WRONG while CONNECTED)
    modem.state.sent_commands.clear()
    await modem.set_bandwidth(2300)
    assert "BW2300" not in modem.state.sent_commands
    assert modem.state.bandwidth_hz == 500
    await modem.handle_control_line("WRONG")
    assert modem.state.bandwidth_hz == 500
    assert modem.state.link_state == "CONNECTED"
    await modem.handle_control_line("DISCONNECTED")
    await modem.set_bandwidth(2300)
    assert "BW2300" in modem.state.sent_commands
    assert modem.state.bandwidth_hz == 2300

    rig = RigctldClient(cfg)
    assert await rig.set_ptt(True) is True
    assert await rig.set_ptt(False) is False


@pytest.mark.asyncio
async def test_single_ptt_deferred_to_xara_and_rigctld_auto_reconnect(tmp_path) -> None:
    """Verifies xara owns PTT by default (no T 1/T 0 from xarac) and rigctld auto-reconnects after EOF/timeout."""
    from xarac.db import XaracDatabase
    from xarac.session_engine import XaracSessionEngine

    # Default config must leave PTT to xara
    default_cfg = StationConfig(data_dir=str(tmp_path))
    assert default_cfg.rigctld_ptt_enabled is False

    mock_rig = MockRigctldServer()
    mock_rig.ptt = "0"
    mock_rig.vfo = "VFOA"
    mock_rig.split = "0"
    mock_rig.freq = "14105000"
    mock_rig.mode = "PKTUSB"
    mock_rig.passband = "3000"

    server_writers: list[asyncio.StreamWriter] = []
    allow_connect = True

    async def open_streams_tracking(_host: str, _port: int):
        if not allow_connect:
            raise OSError("Simulated rigctld offline")
        s_client, s_server = socket.socketpair()
        r_client, w_client = await _REAL_OPEN_CONNECTION(sock=s_client)
        r_server, w_server = await _REAL_OPEN_CONNECTION(sock=s_server)
        server_writers.append(w_server)
        mock_rig._tasks.append(asyncio.create_task(mock_rig._handle_client(r_server, w_server)))
        return r_client, w_client

    db = XaracDatabase(str(tmp_path / "VarAC.db"))
    try:
        with patch("asyncio.open_connection", side_effect=open_streams_tracking):
            cfg = StationConfig(
                callsign="K7NGS",
                data_dir=str(tmp_path),
                rigctld_host="127.0.0.1",
                rigctld_port=4535,
                rigctld_init_on_startup=True,
                rigctld_tune_default_cf_on_startup=True,
                rigctld_default_cf_hz=14105000,
            )
            assert cfg.rigctld_ptt_enabled is False
            engine = XaracSessionEngine(config=cfg, db=db)
            engine._rig_reconnect_interval_sec = 0.0

            ok = await engine.rig.connect()
            assert ok is True
            assert engine.rig.state.connected is True
            assert engine.rig.state.initialized is True
            assert engine.rig.get_status_dict()["ptt_enabled"] is False

            # Clear commands recorded during startup conditioning
            mock_rig.commands_received.clear()

            # 1. Modem PTT ON / PTT OFF must mirror state WITHOUT sending T 1 or T 0 to rigctld
            await engine.modem.handle_control_line("PTT ON")
            assert engine.modem.state.ptt is True
            assert engine.rig.state.ptt is True
            await engine.modem.handle_control_line("PTT OFF")
            assert engine.modem.state.ptt is False
            assert engine.rig.state.ptt is False
            assert not any(c.startswith("T ") for c in mock_rig.commands_received)

            # 2. Tune to working Slot +2 (14106500 Hz) and simulate external mode drift before TX
            await engine.rig.set_slot(2, band="20m")
            assert engine.rig.state.frequency_hz == 14106500
            mock_rig.mode = "CW"
            mock_rig.passband = "500"
            await engine.rig.poll_telemetry()
            assert engine.rig.state.drift_detected is True
            await engine.transmit_beacon()
            assert engine.rig.state.drift_detected is False
            assert engine.rig.state.mode == "PKTUSB"
            assert not any(c.startswith("T ") for c in mock_rig.commands_received)

            # 3. Simulate rigctld closing the TCP socket (EOF) -> poll detects drop & closes transport
            for w in server_writers:
                w.close()
            await asyncio.sleep(0.05)
            await engine.rig.poll_telemetry()
            assert engine.rig.state.connected is False
            assert engine.rig._writer is None

            # 4. While PTT is active, telemetry tick must NOT reconnect or touch rigctld
            engine.modem.state.ptt = True
            await engine._telemetry_tick_once()
            assert engine.rig.state.connected is False

            # 5. Once PTT releases, telemetry tick auto-reconnects WITHOUT yanking VFO back to CF!
            engine.modem.state.ptt = False
            mock_rig.s_meter = "-12"
            await engine._telemetry_tick_once()
            assert engine.rig.state.connected is True
            assert engine.rig.state.frequency_hz == 14106500  # Preserved Slot +2, not reset to CF
            assert engine.rig.state.s_meter_db == -12

            # 6. Simulate boot while rigctld is offline -> later comes online & runs 7-step init once
            await engine.rig.disconnect()
            engine.rig.state.initialized = False
            mock_rig.freq = "7074000"
            allow_connect = False
            assert await engine.rig.connect() is False
            assert engine.rig.state.connected is False

            allow_connect = True
            await engine._telemetry_tick_once()
            assert engine.rig.state.connected is True
            assert engine.rig.state.initialized is True
            assert engine.rig.state.frequency_hz == 14105000

            await engine.rig.disconnect()
    finally:
        await mock_rig.stop()
        db.close()


@pytest.mark.asyncio
async def test_xara_lbt_wait_and_wrong_recovery_from_connecting() -> None:
    cfg = StationConfig(callsign="K7NGS", ignore_dcd=False)
    modem = XaraModemClient(cfg)
    assert modem.connect_lbt_settle_sec == 1.0
    modem.state.control_connected = True
    modem.connect_lbt_timeout_sec = 0.35
    modem.connect_lbt_settle_sec = 0.04

    # 1. Channel BUSY -> wait_for_channel_clear blocks until BUSY OFF arrives + continuous settle, then CONNECT proceeds
    await modem.handle_control_line("BUSY ON")
    assert modem.state.busy is True

    async def clear_busy_soon() -> None:
        await asyncio.sleep(0.03)
        await modem.handle_control_line("BUSY OFF")

    clear_task = asyncio.create_task(clear_busy_soon())
    await modem.connect_station("WB5KUO", bw_hz=500, is_ping=False)
    await clear_task
    assert modem.state.link_state == "CONNECTING"
    assert "CONNECT K7NGS WB5KUO" in modem.state.sent_commands

    # 1b. Immediate CONNECT right after BUSY OFF still honors continuous post-BUSY OFF settle (and resets on flicker)
    modem.state.sent_commands.clear()
    await modem.handle_control_line("BUSY ON")
    await modem.handle_control_line("BUSY OFF")
    loop = asyncio.get_running_loop()
    t0 = loop.time()

    async def flicker_busy_once() -> None:
        await asyncio.sleep(0.015)
        await modem.handle_control_line("BUSY ON")
        await asyncio.sleep(0.015)
        await modem.handle_control_line("BUSY OFF")

    flicker_task = asyncio.create_task(flicker_busy_once())
    await modem.connect_station("KD0REX", bw_hz=2300, is_ping=False)
    await flicker_task
    elapsed = loop.time() - t0
    assert elapsed >= 0.06
    assert modem.state.link_state == "CONNECTING"
    assert "CONNECT K7NGS KD0REX" in modem.state.sent_commands

    # 2. WRONG received while CONNECTING must revert link_state back to DISCONNECTED
    await modem.handle_control_line("WRONG")
    assert modem.state.link_state == "DISCONNECTED"
    assert modem.state.connected_callsign == ""

    # 3. If channel stays BUSY past connect_lbt_timeout_sec, raise ValueError cleanly without wedging CONNECTING
    modem.state.sent_commands.clear()
    modem.connect_lbt_timeout_sec = 0.05
    await modem.handle_control_line("BUSY ON")
    with pytest.raises(ValueError, match="Channel remained BUSY"):
        await modem.connect_station("WB5KUO", bw_hz=500, is_ping=False)
    assert modem.state.link_state == "DISCONNECTED"
    assert not any(c.startswith("CONNECT ") for c in modem.state.sent_commands)

    # 4. ignore_dcd=True bypasses LBT wait even while BUSY ON
    cfg.ignore_dcd = True
    await modem.connect_station("WB5KUO", bw_hz=500, is_ping=False)
    assert modem.state.link_state == "CONNECTING"
    assert "CONNECT K7NGS WB5KUO" in modem.state.sent_commands

    # 5. wait_for_fresh_snr() returns immediately when SN just arrived, or waits for delayed SN on live control
    modem.kiss_snr_wait_sec = 0.25
    modem.kiss_snr_fresh_sec = 0.50
    await modem.handle_control_line("SN 12.4")
    assert await modem.wait_for_fresh_snr() == 12

    modem._last_sn_monotonic = 0.0  # Mark previous SN stale

    async def send_delayed_sn() -> None:
        await asyncio.sleep(0.025)
        await modem.handle_control_line("SN -6.2")

    sn_task = asyncio.create_task(send_delayed_sn())
    fresh_snr = await modem.wait_for_fresh_snr()
    await sn_task
    assert fresh_snr == -6

    await modem.disconnect_all()
    assert modem.state.busy is False


@pytest.mark.asyncio
async def test_xara_partial_socket_drop_auto_reconnect_and_settle(tmp_path) -> None:
    """Verifies selective xara TCP socket auto-heal (e.g. dropped :8301 data port) and clean reconnect_all settle."""
    from xarac.db import XaracDatabase
    from xarac.session_engine import XaracSessionEngine

    counts = {"ctrl": 0, "data": 0, "kiss": 0}
    data_writers: list[asyncio.StreamWriter] = []
    all_writers: list[asyncio.StreamWriter] = []

    async def handle_ctrl(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        counts["ctrl"] += 1
        all_writers.append(writer)
        try:
            while True:
                line = await reader.readuntil(b"\r")
                if not line:
                    break
                writer.write(b"OK\r")
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError, asyncio.CancelledError):
            pass

    async def handle_data(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        counts["data"] += 1
        data_writers.append(writer)
        all_writers.append(writer)
        try:
            while await reader.read(256):
                pass
        except (OSError, asyncio.CancelledError):
            pass

    async def handle_kiss(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        counts["kiss"] += 1
        all_writers.append(writer)
        try:
            while await reader.read(256):
                pass
        except (OSError, asyncio.CancelledError):
            pass

    ctrl_srv = await asyncio.start_server(handle_ctrl, "127.0.0.1", 0)
    data_srv = await asyncio.start_server(handle_data, "127.0.0.1", 0)
    kiss_srv = await asyncio.start_server(handle_kiss, "127.0.0.1", 0)
    ctrl_port = ctrl_srv.sockets[0].getsockname()[1]
    data_port = data_srv.sockets[0].getsockname()[1]
    kiss_port = kiss_srv.sockets[0].getsockname()[1]

    cfg = StationConfig(
        callsign="K7NGS",
        data_dir=tmp_path,
        xara_host="127.0.0.1",
        xara_control_port=ctrl_port,
        xara_data_port=data_port,
        xara_kiss_port=kiss_port,
        rigctld_host="127.0.0.1",
        rigctld_port=1,  # offline for this modem-focused test
        rigctld_init_on_startup=False,
        grid_buster_url="",
    )
    db = XaracDatabase(tmp_path / "xarac.db")
    engine = XaracSessionEngine(cfg, db)
    engine._modem_reconnect_interval_sec = 0.0
    engine._rig_reconnect_interval_sec = 3600.0
    engine._last_rig_reconnect_attempt = 1e12

    try:
        async with ctrl_srv, data_srv, kiss_srv:
            try:
                status = await engine.modem.connect_all(on_calling_freq=True)
                assert status == {"control": True, "data": True, "kiss": True}
                await asyncio.sleep(0.05)
                assert counts == {"ctrl": 1, "data": 1, "kiss": 1}

                # 1. Drop ONLY the :8301 data socket on the server side
                data_writers[0].close()
                await asyncio.sleep(0.08)
                assert engine.modem.state.control_connected is True
                assert engine.modem.state.data_connected is False
                assert engine.modem.state.kiss_connected is True

                # 2. While PTT is active, telemetry tick must not reconnect modem sockets
                engine.modem.state.ptt = True
                await engine._telemetry_tick_once()
                assert engine.modem.state.data_connected is False

                # 3. Once idle, telemetry tick selectively heals ONLY the dropped data socket
                engine.modem.state.ptt = False
                await engine._telemetry_tick_once()
                await asyncio.sleep(0.05)
                assert engine.modem.state.control_connected is True
                assert engine.modem.state.data_connected is True
                assert engine.modem.state.kiss_connected is True
                assert counts == {"ctrl": 1, "data": 2, "kiss": 1}

                # 4. Full reconnect_backends() cleanly settles and restores all 3 sockets without reader clobber
                rec = await engine.reconnect_backends()
                await asyncio.sleep(0.08)
                assert rec["modem"] == {"control": True, "data": True, "kiss": True}
                assert engine.modem.state.control_connected is True
                assert engine.modem.state.data_connected is True
                assert engine.modem.state.kiss_connected is True
                assert counts == {"ctrl": 2, "data": 3, "kiss": 2}
            finally:
                await engine.modem.disconnect_all()
                for w in all_writers:
                    w.close()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_fm_mode_squelch_and_vara_fm_modem_init() -> None:
    """Verifies FM conditioning sets L SQL 0.15 (not L SQL 0) and VARA FM skips HF-only CWID/BW commands."""
    mock_rig = MockRigctldServer()
    mock_rig.freq = "145575000"
    mock_rig.mode = "FM"
    mock_rig.passband = "15000"
    mock_rig.reject_pktusb = True  # Simulates IC-910H lacking PKTFM

    async def fake_open_connection(_host: str, _port: int):
        return await mock_rig.open_client_streams()

    try:
        cfg = StationConfig(
            callsign="K7NGS",
            rigctld_host="127.0.0.1",
            rigctld_port=4532,
            rigctld_default_mode="PKTFM",
            rigctld_default_passband_hz=15000,
            rigctld_default_cf_hz=145575000,
            rigctld_open_squelch=True,
        )
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            rig = RigctldClient(cfg)
            assert await rig.connect() is True
            assert rig.state.mode == "FM"
            assert rig.is_fm_mode is True
            assert "L SQL 0.15" in mock_rig.commands_received
            assert "L SQL 0" not in mock_rig.commands_received
            await rig.disconnect()

        # Lowercase configured FM mode on non-2m band (e.g. 70cm) must also normalize and apply L SQL 0.15
        mock_rig.commands_received.clear()
        mock_rig.freq = "432105000"
        mock_rig.mode = "USB"
        cfg_uhf = StationConfig(
            callsign="K7NGS",
            rigctld_host="127.0.0.1",
            rigctld_port=4532,
            rigctld_default_mode="pktfm",
            rigctld_default_passband_hz=15000,
            rigctld_default_cf_hz=432105000,
            rigctld_open_squelch=True,
        )
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            rig_uhf = RigctldClient(cfg_uhf)
            assert await rig_uhf.connect() is True
            assert rig_uhf.state.mode == "FM"
            assert rig_uhf.is_fm_mode is True
            assert "L SQL 0.15" in mock_rig.commands_received
            assert "L SQL 0" not in mock_rig.commands_received
            await rig_uhf.disconnect()

        # VARA FM modem init & set_bandwidth must omit HF-only CWID ON and BW500/BW2300
        modem = XaraModemClient(cfg)
        await modem.initialize_modem(on_calling_freq=True, is_fm=True)
        await modem.set_bandwidth(2300)
        assert "MYCALL K7NGS K7NGS-T" in modem.state.sent_commands
        assert "PUBLIC ON" in modem.state.sent_commands
        assert "COMPRESSION TEXT" in modem.state.sent_commands
        assert "LISTEN ON" in modem.state.sent_commands
        assert "CHAT ON" in modem.state.sent_commands
        assert "CWID ON" not in modem.state.sent_commands
        assert not any(c.startswith("BW") for c in modem.state.sent_commands)

        # Switching back to HF restores CWID ON and BW commands
        modem.state.sent_commands.clear()
        modem.set_fm_mode(False)
        await modem.initialize_modem(on_calling_freq=True)
        assert "CWID ON" in modem.state.sent_commands
        assert "BW500" in modem.state.sent_commands
    finally:
        await mock_rig.stop()


@pytest.mark.asyncio
async def test_ts2000_rit_xit_cleared_and_slope_passband_no_false_drift() -> None:
    """Verifies RIT/XIT clearing and Kenwood TS-2000 DSP slope passband conditioning without false 2200 Hz drift."""
    mock_rig = MockRigctldServer()
    mock_rig.ptt = "0"
    mock_rig.vfo = "VFOA"
    mock_rig.split = "0"
    mock_rig.freq = "14105000"
    mock_rig.mode = "USB"
    mock_rig.passband = "2200"
    mock_rig.fixed_passband = "2200"  # Simulates Hamlib ts2000 `m` always reporting nominal 2200 Hz
    mock_rig.reject_pktusb = False  # Real Hamlib ts2000 accepts M PKTUSB with RPRT 0, then rejects l SLOPE_LOW in PKTUSB!
    mock_rig.slope_usb_only = True
    mock_rig.slope_low = 1000  # Simulates narrow SSTV DSP slope left behind
    mock_rig.slope_high = 2600

    async def fake_open_connection(_host: str, _port: int):
        return await mock_rig.open_client_streams()

    try:
        cfg = StationConfig(
            callsign="K7NGS",
            rigctld_host="127.0.0.1",
            rigctld_port=4533,
            rigctld_default_mode="PKTUSB",
            rigctld_default_passband_hz=3000,
            rigctld_default_cf_hz=14105000,
            rigctld_open_squelch=True,
        )
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            rig = RigctldClient(cfg)
            assert await rig.connect() is True
            # Startup must clear RIT/XIT and widen DSP slope to 50..3000 Hz (2950 Hz effective width)
            for cmd in ("U RIT 0", "U XIT 0", "J 0", "Z 0", "L SLOPE_LOW 50", "L SLOPE_HIGH 3000"):
                assert cmd in mock_rig.commands_received
            assert mock_rig.slope_low == 50
            assert mock_rig.slope_high == 3000
            assert rig.state.passband_hz == 2950
            assert any("RIT/XIT" in c for c in rig.state.last_conditioning_changes)
            assert any("SLOPE_LOW 50" in c for c in rig.state.last_conditioning_changes)

            # Polling telemetry when `m` still reports nominal USB/2200 Hz must NOT flag false drift
            await rig.poll_telemetry()
            assert rig.state.drift_detected is False
            assert rig.state.drift_reason == ""
            assert rig.state.passband_hz == 2950

            # Genuine external narrowing of DSP slope filter MUST still trigger drift and auto-fix before TX
            mock_rig.slope_low = 1000
            mock_rig.slope_high = 2600
            await rig.poll_telemetry()
            assert rig.state.drift_detected is True
            assert rig.state.passband_hz == 1600
            assert "1600 Hz" in rig.state.drift_reason

            assert await rig.ensure_no_drift_before_tx() is True
            assert mock_rig.slope_low == 50
            assert mock_rig.slope_high == 3000
            assert rig.state.drift_detected is False
            assert rig.state.passband_hz == 2950
            await rig.disconnect()

        # Starting from CW (M PKTUSB 3000 -> RPRT -1 on l SLOPE_LOW in PKTUSB) must NOT poison USB slope cache
        mock_rig.commands_received.clear()
        mock_rig.mode = "CW"
        mock_rig.passband = "500"
        mock_rig.slope_low = 50
        mock_rig.slope_high = 3000
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            rig_cw = RigctldClient(cfg)
            assert await rig_cw.connect() is True
            # After Hamlib's 500 ms cache expires, TS-2000 reports USB / 2200 Hz on `m`
            mock_rig.mode = "USB"
            mock_rig.passband = "2200"
            await rig_cw.poll_telemetry()
            assert rig_cw.state.drift_detected is False
            assert rig_cw.state.passband_hz == 2950
            await rig_cw.disconnect()

        # Rigs rejecting RIT/XIT (e.g. IC-910) must not fail init or log a spurious RIT/XIT change
        mock_rig.commands_received.clear()
        mock_rig.reject_rit_xit = True
        mock_rig.slope_low = None
        mock_rig.slope_high = None
        mock_rig.fixed_passband = None
        mock_rig.passband = "3000"
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            rig_no_rit = RigctldClient(cfg)
            assert await rig_no_rit.connect() is True
            assert not any("RIT/XIT" in c for c in rig_no_rit.state.last_conditioning_changes)
            await rig_no_rit.disconnect()
    finally:
        await mock_rig.stop()


@pytest.mark.asyncio
async def test_rigctld_ic705_vfo_unsupported_timeout_and_rprt9_retry() -> None:
    mock_rig = MockRigctldServer()
    mock_rig.ptt = "1"
    mock_rig.freq = "7074000"
    mock_rig.mode = "USB"
    mock_rig.passband = "2400"
    mock_rig.reject_vfo = True
    mock_rig.transient_rprt9_once = {"T 0", "F 14105000", "M PKTUSB 3000"}

    async def fake_open_connection(_host: str, _port: int):
        return await mock_rig.open_client_streams()

    try:
        cfg = StationConfig(
            rigctld_host="127.0.0.1",
            rigctld_port=4535,
            rigctld_init_on_startup=True,
            rigctld_tune_default_cf_on_startup=True,
            rigctld_default_cf_hz=14105000,
            rigctld_default_mode="PKTUSB",
            rigctld_default_passband_hz=3000,
        )
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            client = RigctldClient(cfg)
            assert await client.connect() is True
            assert client.state.initialized is True
            assert client._vfo_supported is False
            assert client.state.frequency_hz == 14105000
            assert client.state.mode == "PKTUSB"
            assert mock_rig.ptt == "0"
            assert mock_rig.commands_received.count("v") == 1
            assert mock_rig.commands_received.count("T 0") == 2
            assert mock_rig.commands_received.count("F 14105000") == 2
            assert mock_rig.commands_received.count("M PKTUSB 3000") == 2

            # Subsequent band re-init skips unsupported `v`
            await client.initialize_radio_for_varac(target_band="20m")
            assert mock_rig.commands_received.count("v") == 1
            await client.disconnect()

        # Timeout on `v` under CI-V contention recovers via single transport reopen without aborting Steps 2-7
        mock_rig.commands_received.clear()
        mock_rig.hang_vfo_once = True
        mock_rig.freq = "7074000"
        mock_rig.mode = "LSB"
        mock_rig.passband = "1800"
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            client_timeout = RigctldClient(cfg, read_timeout=0.1)
            assert await client_timeout.connect() is True
            assert client_timeout.state.initialized is True
            assert client_timeout._vfo_supported is False
            assert client_timeout.state.frequency_hz == 14105000
            assert client_timeout.state.mode == "PKTUSB"
            await client_timeout.disconnect()
    finally:
        await mock_rig.stop()


@pytest.mark.asyncio
async def test_rigctld_set_frequency_retries_silent_tx_tail_drop_and_rprt9() -> None:
    """Verifies set_frequency verifies readback `f`, retries silent FT-991 TX-tail drops & RPRT -9, and stays honest on failure."""
    mock_rig = MockRigctldServer()
    mock_rig.ptt = "0"
    mock_rig.vfo = "VFOA"
    mock_rig.split = "0"
    mock_rig.freq = "14105750"
    mock_rig.mode = "PKTUSB"
    mock_rig.passband = "3000"

    async def fake_open_connection(_host: str, _port: int):
        return await mock_rig.open_client_streams()

    try:
        cfg = StationConfig(
            rigctld_host="127.0.0.1",
            rigctld_port=4534,
            rigctld_init_on_startup=False,
            rigctld_default_cf_hz=14105000,
        )
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            client = RigctldClient(cfg)
            assert await client.connect(run_init=False) is True
            await client.poll_telemetry()
            assert client.state.frequency_hz == 14105750
            assert client.state.on_calling_freq is False

            # 1. Simulate FT-991 TX->RX tail: attempt #1 gets RPRT -9, attempt #2 gets RPRT 0 but silently ignored
            # (`f` still reads 14105750), attempt #3 actually tunes to 14105000.
            mock_rig.transient_rprt9_once = {"F 14105000"}
            mock_rig.ignore_freq_writes_remaining = 1
            mock_rig.commands_received.clear()
            tuned = await client.set_frequency(14105000, retries=3, retry_delay=0.01)
            assert tuned == 14105000
            assert client.state.frequency_hz == 14105000
            assert client.state.on_calling_freq is True
            assert mock_rig.commands_received.count("F 14105000") == 3

            # 2. If all attempts fail to change actual frequency, local state reflects actual readback (not false CF!)
            mock_rig.freq = "14105750"
            await client.poll_telemetry()
            assert client.state.on_calling_freq is False
            mock_rig.ignore_freq_writes_remaining = 10
            failed_hz = await client.set_frequency(14105000, retries=2, retry_delay=0.01)
            assert failed_hz == 14105750
            assert client.state.frequency_hz == 14105750
            assert client.state.on_calling_freq is False

            await client.disconnect()
    finally:
        await mock_rig.stop()




