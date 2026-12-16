"""Async TCP client for the open-source xara VARA-compatible modem (:8300 Control, :8301 Data, :8100 KISS)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any

from xarac.config import StationConfig

logger = logging.getLogger(__name__)
_BITRATE_RE = re.compile(r"BITRATE\s*\((\d+)\)\s*(\d+)", re.IGNORECASE)


@dataclass
class XaraModemState:
    control_connected: bool = False
    data_connected: bool = False
    kiss_connected: bool = False
    monitor_connected: bool = False
    link_state: str = "DISCONNECTED"  # DISCONNECTED | PENDING | CONNECTING | CONNECTED
    connected_callsign: str = ""
    bandwidth_hz: int = 500
    ptt: bool = False
    busy: bool = False
    tx_buffer_bytes: int = 0
    his_snr_last: int = 0
    his_snr_samples: list[int] = field(default_factory=list)
    speed_level: int = 1
    bitrate_bps: int = 180
    sent_commands: list[str] = field(default_factory=list)


class XaraModemClient:
    """Manages async TCP sockets to xara Control (:8300), Data (:8301), and KISS (:8100)."""

    def __init__(
        self,
        config: StationConfig,
        on_control_event: Callable[[str], Awaitable[None]] | None = None,
        on_data_bytes: Callable[[bytes], Awaitable[None]] | None = None,
        on_kiss_frame: Callable[[bytes], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.state = XaraModemState()
        self.on_control_event = on_control_event
        self.on_data_bytes = on_data_bytes
        self.on_kiss_frame = on_kiss_frame

        self._ctrl_reader: asyncio.StreamReader | None = None
        self._ctrl_writer: asyncio.StreamWriter | None = None
        self._data_reader: asyncio.StreamReader | None = None
        self._data_writer: asyncio.StreamWriter | None = None
        self._kiss_reader: asyncio.StreamReader | None = None
        self._kiss_writer: asyncio.StreamWriter | None = None
        self._ctrl_task: asyncio.Task[Any] | None = None
        self._data_task: asyncio.Task[Any] | None = None
        self._kiss_task: asyncio.Task[Any] | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        default_mode = (config.rigctld_default_mode or "").strip().upper()
        self._fm_mode: bool = default_mode in ("FM", "PKTFM") or config.rigctld_default_cf_hz >= 50_000_000
        self._busy_off_event: asyncio.Event = asyncio.Event()
        self._busy_off_event.set()
        self._last_busy_off_monotonic: float = 0.0
        self._sn_updated_event: asyncio.Event = asyncio.Event()
        self._last_sn_monotonic: float = 0.0
        self.connect_lbt_timeout_sec: float = 12.0
        self.connect_lbt_settle_sec: float = 1.0
        self.kiss_snr_wait_sec: float = 0.25
        self.kiss_snr_fresh_sec: float = 0.50

    def _sync_tasks_list(self) -> None:
        self._tasks = [t for t in (self._ctrl_task, self._data_task, self._kiss_task) if t is not None and not t.done()]

    async def _close_channel(self, channel: str) -> None:
        reader_attr, writer_attr, task_attr, flag_attr = {
            "control": ("_ctrl_reader", "_ctrl_writer", "_ctrl_task", "control_connected"),
            "data": ("_data_reader", "_data_writer", "_data_task", "data_connected"),
            "kiss": ("_kiss_reader", "_kiss_writer", "_kiss_task", "kiss_connected"),
        }[channel]
        task: asyncio.Task[Any] | None = getattr(self, task_attr)
        writer: asyncio.StreamWriter | None = getattr(self, writer_attr)
        # Clear reader/writer references first to prevent new I/O on the closing channel
        setattr(self, reader_attr, None)
        setattr(self, writer_attr, None)
        try:
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, OSError):
                    try:
                        await asyncio.wait_for(task, timeout=2.0)
                    except asyncio.TimeoutError:
                        logger.warning("Reader task for xara %s channel did not cancel in time", channel)
            if writer is not None:
                with suppress(OSError):
                    writer.close()
                    try:
                        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                    except asyncio.TimeoutError:
                        logger.warning("TCP writer for xara %s channel did not close in time", channel)
        finally:
            setattr(self, task_attr, None)
            setattr(self.state, flag_attr, False)
            self._sync_tasks_list()

    def set_fm_mode(self, enabled: bool) -> None:
        """Toggles VARA FM command mode (skips HF-only CWID and BW500/2300/2750 commands)."""
        self._fm_mode = bool(enabled)

    async def _connect_all_unlocked(
        self,
        *,
        on_calling_freq: bool = True,
        is_fm: bool | None = None,
    ) -> dict[str, bool]:
        if is_fm is not None:
            self._fm_mode = bool(is_fm)
        ctrl_ok = await self._connect_control()
        data_ok = await self._connect_data()
        kiss_ok = await self._connect_kiss()
        if ctrl_ok:
            await self.initialize_modem(on_calling_freq=on_calling_freq, is_fm=self._fm_mode)
        return {"control": ctrl_ok, "data": data_ok, "kiss": kiss_ok}

    async def _disconnect_all_unlocked(self) -> None:
        await self._close_channel("control")
        await self._close_channel("data")
        await self._close_channel("kiss")
        self.state.busy = False
        self._busy_off_event.set()
        self._last_busy_off_monotonic = 0.0
        self._sn_updated_event.clear()
        self._last_sn_monotonic = 0.0

    async def connect_all(
        self,
        *,
        on_calling_freq: bool = True,
        is_fm: bool | None = None,
    ) -> dict[str, bool]:
        async with self._connect_lock:
            return await self._connect_all_unlocked(on_calling_freq=on_calling_freq, is_fm=is_fm)

    async def ensure_connected(
        self,
        *,
        on_calling_freq: bool = True,
        is_fm: bool | None = None,
    ) -> dict[str, bool]:
        """Selectively reconnects any dropped xara TCP socket without disturbing healthy ones."""
        async with self._connect_lock:
            if is_fm is not None:
                self._fm_mode = bool(is_fm)
            ctrl_was_connected = self.state.control_connected
            ctrl_ok = True if ctrl_was_connected else await self._connect_control()
            data_ok = True if self.state.data_connected else await self._connect_data()
            kiss_ok = True if self.state.kiss_connected else await self._connect_kiss()
            if ctrl_ok and not ctrl_was_connected:
                await self.initialize_modem(on_calling_freq=on_calling_freq, is_fm=self._fm_mode)
            return {"control": ctrl_ok, "data": data_ok, "kiss": kiss_ok}

    async def reconnect_all(
        self,
        *,
        settle_sec: float = 0.2,
        on_calling_freq: bool = True,
        is_fm: bool | None = None,
    ) -> dict[str, bool]:
        """Cleanly tears down all xara sockets, waits for single-client xara to settle, and reconnects."""
        async with self._connect_lock:
            await self._disconnect_all_unlocked()
            if settle_sec > 0:
                await asyncio.sleep(settle_sec)
            return await self._connect_all_unlocked(on_calling_freq=on_calling_freq, is_fm=is_fm)

    async def _connect_control(self) -> bool:
        await self._close_channel("control")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.xara_host, self.config.xara_control_port),
                timeout=2.0,
            )
            self._ctrl_reader, self._ctrl_writer = reader, writer
            self.state.control_connected = True
            self._ctrl_task = asyncio.create_task(self._read_control_loop(reader, writer))
            self._sync_tasks_list()
            return True
        except (OSError, asyncio.TimeoutError):
            self.state.control_connected = False
            return False

    async def _connect_data(self) -> bool:
        await self._close_channel("data")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.xara_host, self.config.xara_data_port),
                timeout=2.0,
            )
            self._data_reader, self._data_writer = reader, writer
            self.state.data_connected = True
            self._data_task = asyncio.create_task(self._read_data_loop(reader, writer))
            self._sync_tasks_list()
            return True
        except (OSError, asyncio.TimeoutError):
            self.state.data_connected = False
            return False

    async def _connect_kiss(self) -> bool:
        await self._close_channel("kiss")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.xara_host, self.config.xara_kiss_port),
                timeout=2.0,
            )
            self._kiss_reader, self._kiss_writer = reader, writer
            self.state.kiss_connected = True
            self._kiss_task = asyncio.create_task(self._read_kiss_loop(reader, writer))
            self._sync_tasks_list()
            return True
        except (OSError, asyncio.TimeoutError):
            self.state.kiss_connected = False
            return False

    async def disconnect_all(self) -> None:
        async with self._connect_lock:
            await self._disconnect_all_unlocked()

    async def initialize_modem(self, on_calling_freq: bool = True, *, is_fm: bool | None = None) -> None:
        if is_fm is not None:
            self._fm_mode = bool(is_fm)
        base_call = self.config.callsign.split("/")[0].upper()
        await self.send_control_cmd(f"MYCALL {base_call} {base_call}-T")
        await self.send_control_cmd("PUBLIC ON")
        if not self._fm_mode:
            await self.send_control_cmd("CWID ON")
        await self.send_control_cmd("COMPRESSION TEXT")
        await self.send_control_cmd("LISTEN ON")
        await self.send_control_cmd("CHAT ON")
        if self.config.ignore_dcd:
            await self.send_control_cmd("IGNOREKISSDCD ON")
        if not self._fm_mode:
            await self.set_bandwidth(500 if on_calling_freq else 2300)

    async def send_control_cmd(self, cmd: str) -> None:
        line = cmd.strip()
        self.state.sent_commands.append(line)
        if len(self.state.sent_commands) > 100:
            self.state.sent_commands = self.state.sent_commands[-100:]
        if self._ctrl_writer is not None and self.state.control_connected:
            try:
                self._ctrl_writer.write(f"{line}\r".encode("ascii"))
                await self._ctrl_writer.drain()
            except OSError:
                self.state.control_connected = False

    async def set_bandwidth(self, bw_hz: int) -> None:
        if self._fm_mode:
            logger.debug("Skipping HF BW%d command in VARA FM mode", bw_hz)
            return
        bw = 500 if bw_hz <= 500 else (2750 if bw_hz >= 2750 else 2300)
        if self.state.link_state == "CONNECTED":
            logger.debug(
                "Skipping BW%d while link_state=CONNECTED (active bandwidth remains %d Hz)",
                bw,
                self.state.bandwidth_hz,
            )
            return
        self.state.bandwidth_hz = bw
        await self.send_control_cmd(f"BW{bw}")

    async def wait_for_channel_clear(
        self,
        timeout_sec: float | None = None,
        settle_sec: float | None = None,
    ) -> bool:
        """Listen-Before-Transmit (LBT): wait for `BUSY OFF` before issuing CONNECT on a live modem.

        Returns `True` if the channel is already clear, `ignore_dcd` is enabled, the modem is offline,
        or `BUSY OFF` arrives before the timeout; returns `False` if the timeout expires while still BUSY.
        """
        if not self.state.control_connected or self.config.ignore_dcd:
            return True
        timeout = self.connect_lbt_timeout_sec if timeout_sec is None else timeout_sec
        settle = self.connect_lbt_settle_sec if settle_sec is None else settle_sec
        now = time.monotonic()
        if not self.state.busy and (
            settle <= 0
            or self._last_busy_off_monotonic <= 0.0
            or (now - self._last_busy_off_monotonic) >= settle
        ):
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        if self.state.busy:
            logger.info("MODEM LBT: Channel BUSY — waiting up to %.1fs for BUSY OFF before CONNECT", timeout)
        else:
            logger.info("MODEM LBT: Waiting %.2fs post-BUSY OFF settle before CONNECT", settle)
        while self.state.control_connected:
            remaining = deadline - loop.time()
            if self.state.busy:
                if remaining <= 0:
                    return False
                if self._busy_off_event.is_set():
                    self._busy_off_event.clear()
                try:
                    await asyncio.wait_for(self._busy_off_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return False
                continue
            if settle > 0 and self._last_busy_off_monotonic > 0.0:
                elapsed = time.monotonic() - self._last_busy_off_monotonic
                if elapsed < settle:
                    if remaining <= 0:
                        return True
                    post_wait = min(settle - elapsed, remaining)
                    if post_wait > 0:
                        await asyncio.sleep(post_wait)
                    continue
            return True
        return not self.state.busy

    async def connect_station(self, dest_callsign: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
        if self.config.ptt_disabled:
            return
        if not await self.wait_for_channel_clear():
            raise ValueError("Channel remained BUSY; connect deferred (retry once BUSY clears).")
        await self.set_bandwidth(bw_hz)
        base_mycall = self.config.callsign.split("/")[0].upper()
        base_dest = dest_callsign.split("/")[0].upper()
        if is_ping and not base_dest.endswith("-T"):
            base_dest = f"{base_dest}-T"
        cmd = f"CONNECT {base_mycall} {base_dest}"
        if via.strip():
            cmd = f"{cmd} VIA {via.strip().upper()}"
        self.state.link_state = "CONNECTING"
        await self.send_control_cmd(cmd)

    async def disconnect_station(self) -> None:
        await self.send_control_cmd("DISCONNECT")

    async def abort_station(self) -> None:
        await self.send_control_cmd("ABORT")

    async def clear_tx_buffer(self) -> None:
        self.state.tx_buffer_bytes = 0
        await self.send_control_cmd("CLEANTXBUFFER")

    async def send_data(self, payload: bytes | str) -> int:
        raw = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.state.tx_buffer_bytes += len(raw)
        if self._data_writer is not None and self.state.data_connected:
            try:
                self._data_writer.write(raw)
                await self._data_writer.drain()
            except OSError:
                self.state.data_connected = False
        return len(raw)

    async def wait_for_fresh_snr(
        self,
        max_wait_sec: float | None = None,
        fresh_window_sec: float | None = None,
    ) -> int:
        """Synchronizes KISS RX with the paired Control-port `SN <val>` update from `xara`.

        `xara` emits decoded unproto KISS frames on `:8100`/`:8362` concurrently with `SN <val>`
        on Control `:8300`/`:8360`. When the KISS reader wins the socket race against Control,
        waiting briefly for the matching `SN` line prevents stamping a beacon with the previous
        station's stale SNR.
        """
        if not self.state.control_connected:
            return self.state.his_snr_last
        max_wait = self.kiss_snr_wait_sec if max_wait_sec is None else max_wait_sec
        fresh_win = self.kiss_snr_fresh_sec if fresh_window_sec is None else fresh_window_sec
        if max_wait <= 0:
            return self.state.his_snr_last
        now = time.monotonic()
        if self._last_sn_monotonic > 0.0 and (now - self._last_sn_monotonic) <= fresh_win:
            return self.state.his_snr_last
        self._sn_updated_event.clear()
        # Re-check after clearing in case SN updated immediately before clear()
        if self._last_sn_monotonic > 0.0 and (time.monotonic() - self._last_sn_monotonic) <= fresh_win:
            return self.state.his_snr_last
        try:
            await asyncio.wait_for(self._sn_updated_event.wait(), timeout=max_wait)
        except asyncio.TimeoutError:
            pass
        return self.state.his_snr_last

    async def send_kiss_frame(self, frame: bytes) -> None:
        if self.config.ptt_disabled:
            return
        if self._kiss_writer is not None and self.state.kiss_connected:
            try:
                self._kiss_writer.write(frame)
                await self._kiss_writer.drain()
            except OSError:
                self.state.kiss_connected = False

    async def handle_control_line(self, line: str) -> None:
        clean = line.strip()
        if not clean:
            return
        upper = clean.upper()
        if upper == "PTT ON":
            self.state.ptt = True
        elif upper == "PTT OFF":
            self.state.ptt = False
        elif upper == "BUSY ON":
            self.state.busy = True
            self._busy_off_event.clear()
            self._last_busy_off_monotonic = 0.0
        elif upper == "BUSY OFF":
            self.state.busy = False
            self._last_busy_off_monotonic = time.monotonic()
            self._busy_off_event.set()
        elif upper == "PENDING":
            self.state.link_state = "PENDING"
        elif upper == "CANCELPENDING":
            if self.state.link_state == "PENDING":
                self.state.link_state = "DISCONNECTED"
        elif upper.startswith("CONNECTED "):
            parts = clean.split()
            src = parts[1].upper() if len(parts) > 1 else ""
            dest = parts[2].upper() if len(parts) > 2 else ""
            last_tok = parts[-1].upper() if len(parts) > 3 else ""
            if last_tok.isdigit():
                bw = int(last_tok)
            elif last_tok == "NARROW":
                bw = 500
            elif last_tok == "WIDE":
                bw = 2300
            else:
                bw = self.state.bandwidth_hz
            my_base = self.config.callsign.split("/")[0].upper()
            partner = dest if src.startswith(my_base) else src
            self.state.link_state = "CONNECTED"
            self.state.connected_callsign = partner
            self.state.bandwidth_hz = bw
        elif upper == "DISCONNECTED":
            self.state.link_state = "DISCONNECTED"
            self.state.connected_callsign = ""
            self.state.tx_buffer_bytes = 0
        elif upper.startswith("BUFFER "):
            parts = upper.split()
            if len(parts) > 1 and parts[1].isdigit():
                self.state.tx_buffer_bytes = int(parts[1])
        elif upper == "BUFFEREMPTY" or (upper.startswith("CLEANTXBUFFER") and "FAILED" not in upper):
            self.state.tx_buffer_bytes = 0
        elif upper.startswith("SN "):
            parts = upper.split()
            if len(parts) > 1:
                try:
                    snr_val = round(float(parts[1]))
                    self.state.his_snr_last = snr_val
                    self.state.his_snr_samples.append(snr_val)
                    self._last_sn_monotonic = time.monotonic()
                    self._sn_updated_event.set()
                except ValueError:
                    pass
        elif upper == "WRONG":
            if self.state.link_state == "CONNECTING":
                logger.warning(
                    "MODEM CTRL: xara rejected CONNECT with WRONG (busy=%s) — reverting link_state to DISCONNECTED",
                    self.state.busy,
                )
                self.state.link_state = "DISCONNECTED"
                self.state.connected_callsign = ""
            else:
                logger.warning("MODEM CTRL: xara rejected control command with WRONG")
        elif upper.startswith("BITRATE"):
            m = _BITRATE_RE.search(upper)
            if m:
                self.state.speed_level = int(m.group(1))
                self.state.bitrate_bps = int(m.group(2))
            else:
                for token in upper.replace("(", "").replace(")", "").split():
                    if token.isdigit():
                        val = int(token)
                        if val <= 15:
                            self.state.speed_level = val
                        else:
                            self.state.bitrate_bps = val
        if self.on_control_event is not None:
            await self.on_control_event(clean)

    async def _read_control_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            while self._ctrl_reader is reader and self.state.control_connected:
                try:
                    raw = await reader.readuntil(b"\r")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
                    break
                line = raw.decode("ascii", errors="replace").strip()
                if line:
                    await self.handle_control_line(line)
        finally:
            if self._ctrl_reader is reader:
                self._ctrl_reader = None
                self._ctrl_writer = None
                self.state.control_connected = False
                self.state.busy = False
                self._busy_off_event.set()
            with suppress(OSError):
                writer.close()

    async def _read_data_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            while self._data_reader is reader and self.state.data_connected:
                try:
                    chunk = await reader.read(512)
                    if not chunk:
                        break
                    if self.on_data_bytes is not None:
                        await self.on_data_bytes(chunk)
                except OSError:
                    break
        finally:
            if self._data_reader is reader:
                self._data_reader = None
                self._data_writer = None
                self.state.data_connected = False
            with suppress(OSError):
                writer.close()

    async def _read_kiss_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        acc = bytearray()
        in_frame = False
        try:
            while self._kiss_reader is reader and self.state.kiss_connected:
                try:
                    chunk = await reader.read(512)
                    if not chunk:
                        break
                    for b in chunk:
                        if b == 0xC0:
                            if acc:
                                frame = bytes([0xC0]) + bytes(acc) + bytes([0xC0])
                                acc.clear()
                                in_frame = False
                                if self.on_kiss_frame is not None:
                                    await self.on_kiss_frame(frame)
                            else:
                                in_frame = True
                        elif (in_frame or acc) and len(acc) < 5000:
                            acc.append(b)
                except OSError:
                    break
        finally:
            if self._kiss_reader is reader:
                self._kiss_reader = None
                self._kiss_writer = None
                self.state.kiss_connected = False
            with suppress(OSError):
                writer.close()

    def get_status_dict(self) -> dict[str, Any]:
        avg_snr = (
            round(sum(self.state.his_snr_samples) / len(self.state.his_snr_samples), 1)
            if self.state.his_snr_samples
            else self.state.his_snr_last
        )
        return {
            "host": self.config.xara_host,
            "control_port": self.config.xara_control_port,
            "data_port": self.config.xara_data_port,
            "kiss_port": self.config.xara_kiss_port,
            "control_connected": self.state.control_connected,
            "data_connected": self.state.data_connected,
            "kiss_connected": self.state.kiss_connected,
            "link_state": self.state.link_state,
            "connected_callsign": self.state.connected_callsign,
            "bandwidth_hz": self.state.bandwidth_hz,
            "ptt": self.state.ptt,
            "busy": self.state.busy,
            "tx_buffer_bytes": self.state.tx_buffer_bytes,
            "his_snr_last": self.state.his_snr_last,
            "his_snr_avg": avg_snr,
            "speed_level": self.state.speed_level,
            "bitrate_bps": self.state.bitrate_bps,
        }
