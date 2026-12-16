"""Async Hamlib rigctld (:4532) client with 7-step startup radio conditioning, Slot math & Slot Sniffer."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import logging
from typing import Any

from xarac.config import DEFAULT_BAND_CALLING_FREQS, StationConfig

logger = logging.getLogger(__name__)

_TRANSIENT_RPRT_ERRORS = frozenset({"RPRT -9", "RPRT -5"})
_UNSUPPORTED_RPRT_ERRORS = frozenset({"RPRT -11", "RPRT -1"})
_DEFAULT_RIGCTLD_READ_TIMEOUT_SEC = 3.5


@dataclass
class RigState:
    connected: bool = False
    initialized: bool = False
    drift_detected: bool = False
    drift_reason: str = ""
    vfo: str = "VFOA"
    split_enabled: bool = False
    frequency_hz: int = 14105000
    band: str = "20m"
    calling_freq_hz: int = 14105000
    on_calling_freq: bool = True
    slot: int = 0
    mode: str = "PKTUSB"
    passband_hz: int = 3000
    ptt: bool = False
    s_meter_db: int = -73
    rf_power: float = 0.50
    swr: float = 1.1
    sniffer_active: bool = False
    sniffer_saved_freq_hz: int = 14105000
    last_conditioning_changes: list[str] = field(default_factory=list)


class RigctldClient:
    """Async TCP client for Hamlib rigctld (:4532).

    Implements the 7-Step Startup / Reconnect / Band-Switch Radio Conditioning sequence so
    that any settings left over from prior radio activities (SSB voice, CW, FT8, RTTY, Split DX)
    are inspected and configured via rigctld for VARA digital operation.
    """

    def __init__(
        self,
        config: StationConfig,
        *,
        read_timeout: float = _DEFAULT_RIGCTLD_READ_TIMEOUT_SEC,
    ) -> None:
        self.config = config
        self._read_timeout = float(read_timeout)
        self.state = RigState(
            frequency_hz=config.rigctld_default_cf_hz,
            calling_freq_hz=config.rigctld_default_cf_hz,
            mode=config.rigctld_default_mode,
            passband_hz=config.rigctld_default_passband_hz,
        )
        self.initial_rig_state: dict[str, Any] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._slope_filter_supported_modes: dict[str, bool] = {}
        self._vfo_supported: bool | None = None
        self._update_band_and_slot(self.state.frequency_hz)

    @property
    def is_fm_mode(self) -> bool:
        """Returns True when the transceiver is operating in VHF/UHF FM / VARA FM mode."""
        return (self.state.mode or "").strip().upper() in ("FM", "PKTFM") or self.state.band == "2m"

    def _abort_transport_sync(self) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        self._slope_filter_supported_modes.clear()
        self._vfo_supported = None
        self.state.connected = False
        if writer is not None:
            with suppress(OSError):
                writer.close()

    async def _close_transport(self) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        self._slope_filter_supported_modes.clear()
        self._vfo_supported = None
        self.state.connected = False
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass

    async def _open_transport_unlocked(self) -> bool:
        """Opens the raw rigctld TCP socket. Caller MUST hold `self._lock`."""
        await self._close_transport()
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.rigctld_host, self.config.rigctld_port),
                timeout=2.0,
            )
            self.state.connected = True
            return True
        except (OSError, asyncio.TimeoutError):
            await self._close_transport()
            return False

    async def _reopen_transport(self) -> bool:
        """Reopens the raw rigctld TCP socket without re-running startup conditioning.

        Must be called outside `self._lock` (e.g. from `initialize_radio_for_varac()`).
        """
        async with self._lock:
            return await self._open_transport_unlocked()

    async def connect(self, run_init: bool | None = None) -> bool:
        was_initialized = self.state.initialized
        # Acquire self._lock only while replacing the socket; release it before
        # initialize_radio_for_varac() so per-command locks and _reopen_transport() cannot deadlock.
        async with self._lock:
            opened = await self._open_transport_unlocked()
        if not opened:
            return False
        should_init = self.config.rigctld_init_on_startup if run_init is None else bool(run_init)
        if should_init:
            await self.initialize_radio_for_varac()
            if not self.state.connected:
                self.state.initialized = was_initialized
        return self.state.connected

    async def disconnect(self) -> None:
        async with self._lock:
            await self._close_transport()

    async def _send_command_unlocked(
        self,
        cmd: str,
        response_lines: int = 1,
        timeout: float | None = None,
    ) -> list[str]:
        """Sends a command to rigctld while the caller already holds `self._lock`."""
        if not self.state.connected or self._writer is None or self._reader is None:
            return []
        effective_timeout = self._read_timeout if timeout is None else timeout
        try:
            self._writer.write(f"{cmd.strip()}\n".encode("ascii"))
            await self._writer.drain()
            lines: list[str] = []
            for _ in range(response_lines):
                raw = await asyncio.wait_for(self._reader.readline(), timeout=effective_timeout)
                if not raw:
                    logger.warning("rigctld closed connection while reading response for %r", cmd.strip())
                    await self._close_transport()
                    return []
                line = raw.decode("ascii", errors="replace").strip()
                lines.append(line)
                if line.startswith("RPRT"):
                    break
            return lines
        except asyncio.CancelledError:
            self._abort_transport_sync()
            raise
        except (OSError, asyncio.TimeoutError) as exc:
            err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.warning("rigctld command %r failed (%s); closing socket for reconnect", cmd.strip(), err_detail)
            await self._close_transport()
            return []

    async def send_command(
        self,
        cmd: str,
        response_lines: int = 1,
        timeout: float | None = None,
    ) -> list[str]:
        """Sends a command to rigctld and reads response lines."""
        async with self._lock:
            return await self._send_command_unlocked(cmd, response_lines, timeout=timeout)

    async def send_command_with_retry(
        self,
        cmd: str,
        response_lines: int = 1,
        *,
        retries: int = 2,
        retry_delay: float = 0.25,
    ) -> list[str]:
        """Sends a command to rigctld, retrying transient CI-V busy/timeout replies (`RPRT -9`/`-5`)."""
        resp: list[str] = []
        for attempt in range(max(0, retries) + 1):
            resp = await self.send_command(cmd, response_lines)
            if not self.state.connected or not resp:
                return resp
            if resp[0].strip() not in _TRANSIENT_RPRT_ERRORS or attempt >= retries:
                return resp
            logger.info(
                "rigctld transient reply %s for %r (attempt %d/%d); retrying in %.2fs",
                resp[0].strip(),
                cmd.strip(),
                attempt + 1,
                retries + 1,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
        return resp

    @staticmethod
    def _parse_nonneg_int_line(lines: list[str]) -> int | None:
        if not lines:
            return None
        token = lines[0].strip()
        if not token or token.startswith("RPRT"):
            return None
        try:
            val = int(float(token))
        except ValueError:
            return None
        return val if val >= 0 else None

    async def _clear_rit_xit(self) -> bool:
        """Best-effort disables and zeros RIT/XIT offsets atomically under `self._lock`."""
        any_ok = False
        async with self._lock:
            for cmd in ("U RIT 0", "U XIT 0", "J 0", "Z 0"):
                if not self.state.connected:
                    return any_ok
                resp = await self._send_command_unlocked(cmd, 1)
                if resp and resp[0].strip() == "RPRT 0":
                    any_ok = True
        return any_ok

    async def _query_slope_passband_hz_unlocked(self, mode_hint: str = "") -> tuple[int, int] | None:
        """Reads Kenwood-style DSP SLOPE_LOW / SLOPE_HIGH cutoffs (Hz) while holding `self._lock`."""
        mode_key = (mode_hint or self.state.mode or "").strip().upper()
        if self._slope_filter_supported_modes.get(mode_key) is False or not self.state.connected:
            return None
        low_lines = await self._send_command_unlocked("l SLOPE_LOW", 1)
        if not self.state.connected:
            return None
        low_hz = self._parse_nonneg_int_line(low_lines)
        if low_hz is None:
            self._slope_filter_supported_modes[mode_key] = False
            return None
        high_lines = await self._send_command_unlocked("l SLOPE_HIGH", 1)
        if not self.state.connected:
            return None
        high_hz = self._parse_nonneg_int_line(high_lines)
        if high_hz is None:
            self._slope_filter_supported_modes[mode_key] = False
            return None
        self._slope_filter_supported_modes[mode_key] = True
        if high_hz <= low_hz:
            return None
        return (low_hz, high_hz)

    async def _query_slope_passband_hz(self, mode_hint: str = "") -> tuple[int, int] | None:
        """Reads Kenwood-style DSP SLOPE_LOW / SLOPE_HIGH cutoffs (Hz) atomically under `self._lock`."""
        async with self._lock:
            return await self._query_slope_passband_hz_unlocked(mode_hint=mode_hint)

    async def _resolve_effective_passband_hz(self, mode: str, reported_pb: int) -> int:
        """Returns true effective DSP passband for SSB rigs whose `m` reports a nominal width (e.g. TS-2000 2200 Hz)."""
        norm_mode = (mode or "").strip().upper()
        if norm_mode in ("USB", "PKTUSB", "USB-D", "LSB", "PKTLSB", "LSB-D") and 0 < reported_pb < 2400:
            slope = await self._query_slope_passband_hz(mode_hint=norm_mode)
            if slope is not None:
                return max(0, slope[1] - slope[0])
        return reported_pb

    async def _widen_slope_filter_if_supported(self, mode_hint: str = "") -> tuple[int | None, bool]:
        """Ensures Kenwood DSP slope cutoffs span at least 50-3000 Hz atomically under `self._lock`."""
        async with self._lock:
            slope = await self._query_slope_passband_hz_unlocked(mode_hint=mode_hint)
            if slope is None:
                return (None, False)
            low_hz, high_hz = slope
            if low_hz > 50 or high_hz < 3000:
                low_resp = await self._send_command_unlocked("L SLOPE_LOW 50", 1)
                if not self.state.connected:
                    return (None, False)
                high_resp = await self._send_command_unlocked("L SLOPE_HIGH 3000", 1)
                if not self.state.connected:
                    return (None, False)
                write_ok = (
                    bool(low_resp and not low_resp[0].startswith("RPRT -"))
                    and bool(high_resp and not high_resp[0].startswith("RPRT -"))
                )
                updated = await self._query_slope_passband_hz_unlocked(mode_hint=mode_hint)
                if updated is not None:
                    return (updated[1] - updated[0], write_ok)
                return (2950, True) if write_ok else (high_hz - low_hz, False)
            return (high_hz - low_hz, False)

    async def initialize_radio_for_varac(self, target_band: str | None = None) -> dict[str, Any]:
        """Executes the 7-Step Startup / Band-Switch Radio Inspection & Conditioning sequence."""
        changes: list[str] = []

        # Step 1: Inspect & Snapshot Current Radio State
        cur_ptt_lines = await self.send_command("t", 1)
        cur_vfo_lines: list[str] = []
        if self._vfo_supported is not False and self.state.connected:
            cur_vfo_lines = await self.send_command("v", 1)
            if not self.state.connected:
                # Some Icom rigs (e.g. IC-705 under CI-V load) reject or stall on `v` (`get_vfo`).
                # Reopen once and continue conditioning without aborting Steps 2-7.
                await asyncio.sleep(0.25)
                if await self._reopen_transport():
                    self._vfo_supported = False
            elif cur_vfo_lines and cur_vfo_lines[0].strip() in _UNSUPPORTED_RPRT_ERRORS:
                self._vfo_supported = False
            elif cur_vfo_lines and not cur_vfo_lines[0].startswith("RPRT"):
                self._vfo_supported = True
        cur_split_lines = await self.send_command("s", 2)
        cur_freq_lines = await self.send_command("f", 1)
        cur_mode_lines = await self.send_command("m", 2)

        cur_ptt = cur_ptt_lines[0] == "1" if cur_ptt_lines else self.state.ptt
        cur_vfo = cur_vfo_lines[0] if cur_vfo_lines and not cur_vfo_lines[0].startswith("RPRT") else self.state.vfo
        cur_split = cur_split_lines[0] == "1" if cur_split_lines else self.state.split_enabled
        cur_freq = (
            int(float(cur_freq_lines[0]))
            if cur_freq_lines and cur_freq_lines[0].replace(".", "").isdigit()
            else self.state.frequency_hz
        )
        cur_mode = cur_mode_lines[0] if len(cur_mode_lines) >= 1 and not cur_mode_lines[0].startswith("RPRT") else self.state.mode
        cur_pb = (
            int(cur_mode_lines[1])
            if len(cur_mode_lines) >= 2 and cur_mode_lines[1].lstrip("-").isdigit()
            else self.state.passband_hz
        )

        if not self.initial_rig_state:
            self.initial_rig_state = {
                "vfo": cur_vfo,
                "split_enabled": cur_split,
                "frequency_hz": cur_freq,
                "mode": cur_mode,
                "passband_hz": cur_pb,
            }

        # Step 2: Enforce Transmitter Unkeyed (T 0)
        if cur_ptt:
            await self.send_command_with_retry("T 0", 1)
            changes.append("Unkeyed transmitter (T 0)")
        self.state.ptt = False

        # Step 3: Normalize VFO Selection (V VFOA), Disable Split (S 0 VFOA) & Clear RIT/XIT
        target_vfo = self.config.rigctld_target_vfo or "VFOA"
        if self._vfo_supported is not False and cur_vfo != target_vfo:
            await self.send_command(f"V {target_vfo}", 1)
            changes.append(f"Selected VFO {cur_vfo} -> {target_vfo}")
        self.state.vfo = target_vfo

        if self.config.rigctld_disable_split and cur_split:
            await self.send_command(f"S 0 {target_vfo}", 1)
            changes.append(f"Disabled Split operation (S 0 {target_vfo})")
        self.state.split_enabled = False

        if await self._clear_rit_xit():
            changes.append("Cleared RIT/XIT offset (U RIT 0, U XIT 0, J 0, Z 0)")

        # Step 4: Verify VFO Frequency & Tune Default Calling Frequency if needed
        desired_freq = cur_freq
        if target_band:
            band_info = self._get_band_info_by_name(target_band)
            if band_info:
                desired_freq = int(band_info["calling_freq_hz"])
        elif self.config.rigctld_tune_default_cf_on_startup or not self._is_in_supported_band(cur_freq):
            desired_freq = self.config.rigctld_default_cf_hz

        if desired_freq != cur_freq:
            await self.send_command_with_retry(f"F {desired_freq}", 1)
            changes.append(f"Tuned VFO {cur_freq} Hz -> {desired_freq} Hz")
        self._update_band_and_slot(desired_freq)

        # Step 5: Enforce Digital Sideband Mode & Wide Filter Passband (M <mode> <passband>)
        expected_mode = (
            "PKTFM"
            if self.state.band == "2m"
            else (self.config.rigctld_default_mode or "PKTUSB").strip().upper() or "PKTUSB"
        )
        min_pb = self.config.rigctld_default_passband_hz or 3000
        norm_cur_mode = (cur_mode or "").strip().upper()
        is_target_fm = expected_mode in ("FM", "PKTFM")

        # Kenwood DSP-slope rigs (e.g. TS-2000) expose SLOPE_LOW/SLOPE_HIGH in USB/LSB but return RPRT -1
        # if Hamlib's mode cache is switched to PKTUSB. Probe & widen while in USB/LSB and stay on USB.
        slope_pb: int | None = None
        slope_widened = False
        if not is_target_fm and norm_cur_mode in ("USB", "LSB"):
            slope_pb, slope_widened = await self._widen_slope_filter_if_supported(mode_hint=norm_cur_mode)
            if slope_pb is not None and expected_mode == "PKTUSB":
                expected_mode = "USB"

        if norm_cur_mode != expected_mode or (slope_pb is None and 0 < cur_pb < 2750):
            resp = await self.send_command_with_retry(f"M {expected_mode} {min_pb}", 1)
            # Fallback to USB / FM if rig backend rejects PKTUSB / PKTFM
            if resp and resp[0].startswith("RPRT -"):
                fallback_mode = "FM" if expected_mode == "PKTFM" else "USB"
                await self.send_command_with_retry(f"M {fallback_mode} {min_pb}", 1)
                expected_mode = fallback_mode
            changes.append(f"Set mode/passband {cur_mode}/{cur_pb}Hz -> {expected_mode}/{min_pb}Hz")
        self.state.mode = expected_mode
        self.state.passband_hz = min_pb
        if not self.is_fm_mode and slope_pb is None:
            slope_pb, slope_widened = await self._widen_slope_filter_if_supported(mode_hint=expected_mode)
        if slope_pb is not None:
            self.state.passband_hz = slope_pb
            if slope_widened:
                changes.append("Widened DSP slope filter (L SLOPE_LOW 50, L SLOPE_HIGH 3000)")

        # Step 6: Condition RF Power, Squelch, AGC & DSP Blankers (L / U)
        if self.config.rigctld_open_squelch:
            if (expected_mode or "").upper() in ("FM", "PKTFM"):
                await self.send_command("L SQL 0.15", 1)
                changes.append("Set FM squelch threshold (L SQL 0.15)")
            else:
                await self.send_command("L SQL 0", 1)
                changes.append("Opened squelch (L SQL 0)")
        if self.config.rigctld_target_rfpower > 0:
            await self.send_command(f"L RFPOWER {self.config.rigctld_target_rfpower:.2f}", 1)
            self.state.rf_power = self.config.rigctld_target_rfpower
            changes.append(f"Set RFPOWER to {self.config.rigctld_target_rfpower:.2f}")
        if self.config.rigctld_disable_nb_nr:
            await self.send_command("U NB 0", 1)
            await self.send_command("U NR 0", 1)
            changes.append("Disabled Noise Blanker & Noise Reduction (U NB 0, U NR 0)")

        self.state.initialized = True
        self.state.drift_detected = False
        self.state.drift_reason = ""
        self.state.last_conditioning_changes = changes
        return {
            "initialized": True,
            "changes": changes,
            "state": self.get_status_dict(),
            "initial_snapshot": self.initial_rig_state,
        }

    async def restore_initial_state(self) -> dict[str, Any]:
        """Restores the pre-startup rigctld state captured before XarAC modified the radio."""
        if not self.initial_rig_state:
            return {"restored": False, "reason": "No initial snapshot recorded"}
        await self.send_command("T 0", 1)
        vfo = self.initial_rig_state.get("vfo", "VFOA")
        await self.send_command(f"V {vfo}", 1)
        freq = int(self.initial_rig_state.get("frequency_hz", self.state.frequency_hz))
        await self.send_command(f"F {freq}", 1)
        mode = str(self.initial_rig_state.get("mode", self.state.mode))
        pb = int(self.initial_rig_state.get("passband_hz", self.state.passband_hz))
        await self.send_command(f"M {mode} {pb}", 1)
        self._update_band_and_slot(freq)
        self.state.mode = mode
        self.state.passband_hz = pb
        return {"restored": True, "state": self.get_status_dict()}

    async def poll_telemetry(self) -> dict[str, Any]:
        """Polls VFO frequency, mode/passband, and S-meter, checking for external drift."""
        if not self.state.connected:
            return self.get_status_dict()
        freq_lines = await self.send_command("f", 1)
        if not self.state.connected:
            return self.get_status_dict()
        if freq_lines and freq_lines[0].replace(".", "").isdigit():
            self._update_band_and_slot(int(float(freq_lines[0])))

        mode_lines = await self.send_command("m", 2)
        if not self.state.connected:
            return self.get_status_dict()
        if len(mode_lines) >= 2 and not mode_lines[0].startswith("RPRT"):
            polled_mode = mode_lines[0].strip().upper()
            polled_pb = int(mode_lines[1]) if mode_lines[1].lstrip("-").isdigit() else self.state.passband_hz
            effective_pb = await self._resolve_effective_passband_hz(polled_mode, polled_pb)
            if not self.state.connected:
                return self.get_status_dict()
            valid_modes = {"PKTUSB", "USB", "USB-D", "PKTFM", "FM"}
            if polled_mode not in valid_modes or (0 < effective_pb < 2400):
                self.state.drift_detected = True
                self.state.drift_reason = f"External change detected: {polled_mode} ({effective_pb} Hz)"
            else:
                self.state.drift_detected = False
                self.state.drift_reason = ""
            self.state.mode = polled_mode
            self.state.passband_hz = effective_pb

        s_lines = await self.send_command("l STRENGTH", 1)
        if s_lines and s_lines[0].lstrip("-").isdigit():
            self.state.s_meter_db = int(s_lines[0])
        return self.get_status_dict()

    async def ensure_no_drift_before_tx(self) -> bool:
        """Ensures radio has no uncorrected mode/passband drift before TX.

        Returns True when safe to transmit (no drift present, auto-fix disabled,
        or drift successfully corrected), and False if drift correction failed.
        """
        if not self.state.drift_detected or not self.config.rigctld_auto_fix_drift_before_tx:
            return True
        if not self.state.connected:
            return False
        expected_mode = (
            "PKTFM"
            if self.state.band == "2m"
            else (self.config.rigctld_default_mode or "PKTUSB").strip().upper() or "PKTUSB"
        )
        if expected_mode == "PKTUSB" and self._slope_filter_supported_modes.get("USB") is True:
            expected_mode = "USB"
        min_pb = self.config.rigctld_default_passband_hz or 3000
        resp = await self.send_command(f"M {expected_mode} {min_pb}", 1)
        if not self.state.connected:
            return False
        if resp and resp[0].startswith("RPRT -"):
            fallback_mode = "FM" if expected_mode == "PKTFM" else "USB"
            fallback_resp = await self.send_command(f"M {fallback_mode} {min_pb}", 1)
            if not self.state.connected or (fallback_resp and fallback_resp[0].startswith("RPRT -")):
                return False
            expected_mode = fallback_mode
        self.state.mode = expected_mode
        self.state.passband_hz = min_pb
        if not self.is_fm_mode and self._slope_filter_supported_modes.get(expected_mode) is not False:
            slope_pb, _ = await self._widen_slope_filter_if_supported(mode_hint=expected_mode)
            if not self.state.connected:
                return False
            if slope_pb is not None:
                self.state.passband_hz = slope_pb
                if 0 < slope_pb < 2400:
                    return False
        self.state.drift_detected = False
        self.state.drift_reason = ""
        return True

    async def set_frequency(
        self,
        freq_hz: int,
        *,
        retries: int = 3,
        retry_delay: float = 0.25,
        verify: bool = True,
    ) -> int:
        """Sets VFO frequency via rigctld, retrying transient CAT errors and verifying readback."""
        freq_hz = int(freq_hz)
        if not self.state.connected:
            self._update_band_and_slot(freq_hz)
            return self.state.frequency_hz

        last_actual_hz: int | None = None
        last_reply = ""
        attempts = max(0, int(retries)) + 1
        for attempt in range(attempts):
            resp = await self.send_command(f"F {freq_hz}", 1)
            if not self.state.connected:
                return self.state.frequency_hz
            last_reply = resp[0].strip() if resp else ""
            write_ok = bool(resp) and not last_reply.startswith("RPRT -")
            if write_ok:
                if not verify:
                    self._update_band_and_slot(freq_hz)
                    return self.state.frequency_hz
                read_lines = await self.send_command("f", 1)
                if not self.state.connected:
                    return self.state.frequency_hz
                actual_hz = self._parse_nonneg_int_line(read_lines)
                if actual_hz is None:
                    self._update_band_and_slot(freq_hz)
                    return self.state.frequency_hz
                last_actual_hz = actual_hz
                if abs(actual_hz - freq_hz) < 50:
                    self._update_band_and_slot(actual_hz)
                    return self.state.frequency_hz
            if attempt + 1 < attempts:
                logger.info(
                    "rigctld set_frequency(%d) not confirmed (attempt %d/%d, reply=%r, actual=%s); retrying in %.2fs",
                    freq_hz,
                    attempt + 1,
                    attempts,
                    last_reply,
                    last_actual_hz,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)

        if last_actual_hz is not None:
            self._update_band_and_slot(last_actual_hz)
        logger.warning(
            "rigctld failed to confirm frequency %d Hz after %d attempt(s) (reply=%r, actual=%s)",
            freq_hz,
            attempts,
            last_reply,
            last_actual_hz,
        )
        return self.state.frequency_hz

    async def set_slot(self, slot: int, band: str | None = None, is_satellite: bool = False) -> int:
        if band:
            b_info = self._get_band_info_by_name(band)
            cf = int(b_info["calling_freq_hz"]) if b_info else self.state.calling_freq_hz
        else:
            cf = self.state.calling_freq_hz
        target_freq = self.compute_slot_frequency(cf, slot, is_satellite=is_satellite)
        return await self.set_frequency(target_freq)

    def compute_slot_frequency(self, calling_freq_hz: int, slot: int, is_satellite: bool = False) -> int:
        step = self.config.sat_slot_step_hz if is_satellite else self.config.hf_slot_step_hz
        return int(calling_freq_hz + int(slot) * step)

    async def set_ptt(self, active: bool) -> bool:
        """Asserts or releases PTT (`T 1` / `T 0`) when rigctld owns PTT, or mirrors state when xara owns PTT."""
        if active and (self.config.ptt_disabled or self.state.sniffer_active):
            self.state.ptt = False
            return False
        if not self.config.rigctld_ptt_enabled:
            self.state.ptt = bool(active)
            return self.state.ptt
        if active and not await self.ensure_no_drift_before_tx():
            logger.warning("PTT aborted: failed to clear radio mode/passband drift before TX")
            self.state.ptt = False
            return False
        cmd = "T 1" if active else "T 0"
        await self.send_command(cmd, 1)
        self.state.ptt = bool(active)
        return self.state.ptt

    async def set_slot_sniffer(self, active: bool, target_freq_hz: int | None = None, slot: int | None = None) -> dict[str, Any]:
        """Hold-to-Listen Slot Sniffer: disables PTT, tunes to target slot, and restores on release."""
        if active:
            if not self.state.sniffer_active:
                self.state.sniffer_saved_freq_hz = self.state.frequency_hz
            await self.set_ptt(False)
            self.state.sniffer_active = True
            if slot is not None:
                await self.set_slot(slot)
            elif target_freq_hz is not None:
                await self.set_frequency(target_freq_hz)
        else:
            if self.state.sniffer_active:
                self.state.sniffer_active = False
                await self.set_frequency(self.state.sniffer_saved_freq_hz)
        return self.get_status_dict()

    def _update_band_and_slot(self, freq_hz: int) -> None:
        self.state.frequency_hz = int(freq_hz)
        for b in DEFAULT_BAND_CALLING_FREQS:
            if int(b["lower_limit_hz"]) <= freq_hz <= int(b["upper_limit_hz"]):
                self.state.band = str(b["band"])
                cf = int(b["calling_freq_hz"])
                self.state.calling_freq_hz = cf
                diff = freq_hz - cf
                self.state.on_calling_freq = abs(diff) < 50
                step = self.config.hf_slot_step_hz or 750
                self.state.slot = round(diff / step) if step else 0
                return
        self.state.on_calling_freq = freq_hz == self.state.calling_freq_hz

    @staticmethod
    def _get_band_info_by_name(band: str) -> dict[str, Any] | None:
        for b in DEFAULT_BAND_CALLING_FREQS:
            if str(b["band"]).lower() == band.lower():
                return b
        return None

    @staticmethod
    def _is_in_supported_band(freq_hz: int) -> bool:
        return any(int(b["lower_limit_hz"]) <= freq_hz <= int(b["upper_limit_hz"]) for b in DEFAULT_BAND_CALLING_FREQS)

    def get_status_dict(self) -> dict[str, Any]:
        return {
            "host": self.config.rigctld_host,
            "port": self.config.rigctld_port,
            "connected": self.state.connected,
            "initialized": self.state.initialized,
            "drift_detected": self.state.drift_detected,
            "drift_reason": self.state.drift_reason,
            "vfo": self.state.vfo,
            "split_enabled": self.state.split_enabled,
            "frequency_hz": self.state.frequency_hz,
            "band": self.state.band,
            "calling_freq_hz": self.state.calling_freq_hz,
            "on_calling_freq": self.state.on_calling_freq,
            "slot": self.state.slot,
            "mode": self.state.mode,
            "passband_hz": self.state.passband_hz,
            "ptt": self.state.ptt,
            "ptt_enabled": self.config.rigctld_ptt_enabled,
            "s_meter_db": self.state.s_meter_db,
            "rf_power": self.state.rf_power,
            "swr": self.state.swr,
            "sniffer_active": self.state.sniffer_active,
            "last_conditioning_changes": list(self.state.last_conditioning_changes),
        }
