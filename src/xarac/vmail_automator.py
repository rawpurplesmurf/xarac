"""Hands-off two-way VMail automation engine: 4-stage outbound delivery, relay fallback, and <SMP> auto-pickup."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from xarac.db import utc_now_iso
from xarac.scheduler_ale import BAND_CALLING_FREQ_MAP, base_callsign, freq_hz_to_band
from xarac.vmail_engine import FOLDER_OUTBOX
from xarac.vmail_relay_planner import rank_email_gateways, rank_relay_candidates_async

if TYPE_CHECKING:
    from xarac.session_engine import XaracSessionEngine

logger = logging.getLogger(__name__)

ACTIVE_JOB_STATES = frozenset({"pending", "direct_trying", "gathering_path", "watching", "relay_trying"})
TERMINAL_JOB_STATES = frozenset({"delivered", "parked", "failed", "cancelled"})


def _parse_iso(raw: str) -> float | None:
    clean = str(raw or "").strip()
    if not clean:
        return None
    try:
        if clean.endswith("Z"):
            clean = clean[:-1] + "+00:00"
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _safe_json_loads(raw: str, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (ValueError, TypeError):
        return default


class VMailAutomationController:
    """Orchestrates hands-off outbound VMail delivery and inbound `<SMP>`/`<SMU>` auto-pickup with RF etiquette."""

    def __init__(self, engine: XaracSessionEngine) -> None:
        self.engine = engine
        self._task: asyncio.Task[None] | None = None
        self._wake_event: asyncio.Event = asyncio.Event()

        # Active automated RF session tracking
        self.active_mode: str = ""  # "" | "deliver_direct" | "deliver_park" | "deliver_email_gw" | "pickup"
        self.active_job_vmail_guid: str = ""
        self.active_partner_call: str = ""
        self._outcome_event: asyncio.Event = asyncio.Event()
        self._outcome: str = ""
        self._outcome_detail: str = ""
        self._auto_disconnect_task: asyncio.Task[None] | None = None
        self._pickup_received_count: int = 0
        self._pickup_active_relay: str = ""
        self._pickup_awaiting_ack_drain: bool = False

        # Inbound <SMP>/<SMU> auto-pickup queue & per-relay backoff
        self._pickup_queue: deque[dict[str, Any]] = deque()
        self._pickup_last_attempt_by_relay: dict[str, float] = {}

        # Respectful RF pacing / anti-flooding state
        self._tx_timestamps: deque[float] = deque()
        self._last_pf_sent_by_target: dict[str, float] = {}
        self._last_direct_by_target: dict[str, float] = {}
        self._watch_psk_last_check: dict[str, float] = {}
        self._rf_seen_targets: dict[str, dict[str, Any]] = {}
        self._pf_direct_event: asyncio.Event = asyncio.Event()
        self._pf_direct_target: str = ""

        # Tunable runtime intervals (overridable in unit tests for instant deterministic runs)
        self._loop_poll_sec: float = 2.0
        self._loop_min_yield_sec: float = 0.1
        self._pf_listen_sec: float = 25.0
        self._connect_timeout_sec: float = 65.0
        self._delivery_timeout_sec: float = 180.0
        self._post_tx_disconnect_grace_sec: float = 2.0
        self._pickup_courtesy_delay_sec: float = 3.0
        self._pickup_no_mail_timeout_sec: float = 45.0
        self._pickup_vmail_waiting_timeout_sec: float = 90.0
        self._watch_psk_refresh_sec: float = 600.0
        self._direct_retry_backoff_base_sec: float = 300.0  # 5m after 1st fail, 15m after 2nd+
        self._error_backoff_base_sec: float = 5.0
        self._error_backoff_max_sec: float = 120.0

    # --- Lifecycle ---
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._cancel_auto_disconnect()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.active_mode = ""
        self.active_job_vmail_guid = ""
        self.active_partner_call = ""
        self._pickup_active_relay = ""
        self._pickup_awaiting_ack_drain = False

    def wake(self) -> None:
        self._wake_event.set()

    def _cancel_auto_disconnect(self) -> None:
        task = self._auto_disconnect_task
        self._auto_disconnect_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    # --- Respectful RF Etiquette & Pacing Budget ---
    def _prune_tx_timestamps(self, now: float) -> None:
        cutoff = now - 3600.0
        while self._tx_timestamps and self._tx_timestamps[0] < cutoff:
            self._tx_timestamps.popleft()

    def record_tx_attempt(self, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        self._prune_tx_timestamps(ts)
        self._tx_timestamps.append(ts)

    def tx_pacing_wait_sec(self, now: float | None = None) -> float:
        """Returns seconds to wait before the next unattended RF TX (0.0 if clear to transmit respectfully)."""
        ts = time.time() if now is None else float(now)
        self._prune_tx_timestamps(ts)
        min_gap = max(15, int(getattr(self.engine.config, "vmail_auto_min_tx_interval_sec", 60) or 60))
        max_per_hour = max(1, int(getattr(self.engine.config, "vmail_auto_max_tx_per_hour", 8) or 8))

        wait = 0.0
        if self._tx_timestamps:
            since_last = ts - self._tx_timestamps[-1]
            if since_last < min_gap:
                wait = max(wait, min_gap - since_last)
        if len(self._tx_timestamps) >= max_per_hour:
            oldest_expires = (self._tx_timestamps[0] + 3600.0) - ts
            if oldest_expires > 0:
                wait = max(wait, oldest_expires)
        return round(max(0.0, wait), 2)

    def _can_send_pathfinder_for_target(self, target_base: str, now: float | None = None) -> bool:
        """Prevents flooding Calling Frequency with repeat `^TARGET` queries within cooldown or when fresh RF PF data exists."""
        ts = time.time() if now is None else float(now)
        cooldown = max(300, int(getattr(self.engine.config, "vmail_auto_pf_cooldown_sec", 1800) or 1800))
        last_sent = self._last_pf_sent_by_target.get(target_base, 0.0)
        if (ts - last_sent) < cooldown:
            return False
        recent_rf = self.engine.db.get_pathfinder_reports(
            target_callsign=target_base,
            sources=("rf_pathfinder", "rf_pathfinder_passive"),
            max_age_hours=1,
            limit=5,
        )
        for rep in recent_rf:
            obs_ts = _parse_iso(str(rep.get("observed_time") or ""))
            if obs_ts is not None and (ts - obs_ts) < cooldown:
                return False
        return True

    def _direct_retry_wait_sec(self, target_base: str, attempts: int, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        max_attempts = max(1, int(getattr(self.engine.config, "vmail_auto_max_direct_attempts", 3) or 3))
        if attempts >= max_attempts:
            return float("inf")
        last_ts = self._last_direct_by_target.get(target_base, 0.0)
        if last_ts <= 0:
            return 0.0
        # Progressive polite backoff: 5 min after attempt 1, 15 min after attempt 2+
        backoff = self._direct_retry_backoff_base_sec if attempts <= 1 else (self._direct_retry_backoff_base_sec * 3.0)
        rem = (last_ts + backoff) - ts
        return max(0.0, rem)

    # --- State Queries & Guards ---
    def is_holding_band(self) -> bool:
        """Returns True when an active VMail delivery/watch/pickup owns the current band (pauses Auto-Band & Scanner)."""
        if self.active_mode:
            return True
        if self._pickup_queue and self.engine.config.vmail_auto_pickup_enabled:
            return True
        if not self.engine.config.vmail_auto_deliver_enabled:
            return False
        jobs = self.engine.db.list_vmail_delivery_jobs(states=("watching", "direct_trying", "gathering_path", "relay_trying"), limit=5)
        return bool(jobs)

    def should_suppress_smp_for_callsign(self, heard_callsign: str) -> bool:
        """Avoids sending an `<SMP>` KISS notify if we are about to connect directly to deliver a watched Outbox VMail."""
        if not self.engine.config.vmail_auto_deliver_enabled or self.engine.config.ptt_disabled:
            return False
        call = base_callsign(heard_callsign)
        if not call:
            return False
        watching = self.engine.db.list_vmail_delivery_jobs(states=("watching", "pending"), limit=50)
        now = time.time()
        for job in watching:
            if base_callsign(str(job.get("target_callsign") or "")) != call:
                continue
            attempts = int(job.get("direct_attempts") or 0)
            if self._direct_retry_wait_sec(call, attempts, now=now) <= 0.0:
                return True
        return False

    def _is_idle_for_rf_action(self) -> bool:
        eng = self.engine
        return (
            not eng.config.ptt_disabled
            and not eng._db_migration_in_progress
            and eng.modem.state.link_state == "DISCONNECTED"
            and not eng.modem.state.ptt
            and not eng.modem.state.busy
            and not eng._connecting_callsign
            and not eng.scheduler.ale_active
            and eng.cq_slot_wait_until == 0.0
        )

    # --- Public Enrollment & Operator Controls ---
    async def enroll_outbox_vmail(
        self,
        vmail_row: dict[str, Any],
        *,
        force: bool = False,
        watch_minutes: int | None = None,
        auto_park: bool | None = None,
    ) -> dict[str, Any] | None:
        """Enrolls an Outbox VMail into the persistent hands-off delivery state machine."""
        if not vmail_row or int(vmail_row.get("folder_id") or 0) != FOLDER_OUTBOX:
            return None
        if not force and not self.engine.config.vmail_auto_deliver_enabled:
            return None

        vguid = str(vmail_row.get("guid") or "").strip()
        to_call = base_callsign(str(vmail_row.get("to_callsign") or ""))
        via_call = base_callsign(str(vmail_row.get("via_callsign") or ""))
        recip_email = str(vmail_row.get("recipient_email") or "").strip()

        if recip_email and not to_call and not via_call:
            if not force and not self.engine.config.vmail_auto_deliver_email_gw:
                return None

        if not to_call and not via_call and not recip_email:
            return None

        watch_mins = (
            max(5, min(1440, int(watch_minutes)))
            if watch_minutes is not None
            else max(5, min(1440, int(self.engine.config.vmail_auto_watch_minutes or 120)))
        )
        # Note: if `auto_park` override is supplied via start API, store it cleanly in `last_event` metadata or config
        _ = auto_park
        existing = self.engine.db.get_vmail_delivery_job(vguid)
        if existing and not force and str(existing.get("state") or "") in ACTIVE_JOB_STATES:
            return self._decorate_job(existing)

        target_lbl = via_call or to_call
        initial_note = (
            f"Queued for Email Gateway delivery ({recip_email})"
            if (recip_email and not to_call and not via_call)
            else (
                f"Queued to park via explicit relay {via_call}"
                if via_call
                else f"Queued for hands-off delivery to {to_call} ({watch_mins}m watch)"
            )
        )
        job = self.engine.db.upsert_vmail_delivery_job(
            vmail_guid=vguid,
            target_callsign=to_call,
            recipient_email=recip_email,
            state="pending",
            watch_band="",
            watch_freq_hz=0,
            watch_started_at="",
            watch_expires_at="",
            chosen_relay=via_call,
            relay_candidates_json="[]",
            direct_attempts=0,
            relay_attempts=0,
            tried_relays_json="[]",
            last_error="",
            last_event=initial_note,
        )
        # Remember custom watch duration per job in-memory if non-default
        if watch_minutes is not None:
            self._custom_watch_minutes[vguid] = watch_mins
        if auto_park is not None:
            self._custom_auto_park[vguid] = bool(auto_park)
        self.engine.db.add_datastream_entry(
            3,
            target_lbl or self.engine.config.callsign,
            f"[VMAIL AUTO] {initial_note}",
        )
        self.wake()
        await self._emit_status_update()
        return self._decorate_job(job)

    @property
    def _custom_watch_minutes(self) -> dict[str, int]:
        if not hasattr(self, "__custom_watch_minutes"):
            self.__custom_watch_minutes: dict[str, int] = {}
        return self.__custom_watch_minutes

    @property
    def _custom_auto_park(self) -> dict[str, bool]:
        if not hasattr(self, "__custom_auto_park"):
            self.__custom_auto_park: dict[str, bool] = {}
        return self.__custom_auto_park

    async def park_now(self, vmail_guid: str, *, relay_callsign: str = "") -> dict[str, Any]:
        """Skips any remaining watch window and moves an Outbox VMail straight into Stage 4 relay parking."""
        vmail = self.engine.db.query_one("SELECT * FROM vmail WHERE guid = ?", (vmail_guid,))
        if not vmail or int(vmail.get("folder_id") or 0) != FOLDER_OUTBOX:
            raise ValueError("Outbox VMail not found.")
        to_call = base_callsign(str(vmail.get("to_callsign") or ""))
        recip_email = str(vmail.get("recipient_email") or "").strip()
        explicit_relay = base_callsign(relay_callsign)
        existing = self.engine.db.get_vmail_delivery_job(vmail_guid) or {}

        if explicit_relay:
            self.engine.db.execute(
                "UPDATE vmail SET via_callsign = ? WHERE guid = ? AND folder_id = ?",
                (explicit_relay, vmail_guid, FOLDER_OUTBOX),
            )
            note = f"Operator selected relay {explicit_relay} — parking immediately"
        else:
            note = "Operator triggered Park Now — scoring best two-hop relays"

        job = self.engine.db.upsert_vmail_delivery_job(
            vmail_guid=vmail_guid,
            target_callsign=to_call,
            recipient_email=recip_email,
            state="relay_trying",
            watch_band=str(existing.get("watch_band") or ""),
            watch_freq_hz=int(existing.get("watch_freq_hz") or 0),
            watch_started_at=str(existing.get("watch_started_at") or ""),
            watch_expires_at=utc_now_iso(),
            chosen_relay=explicit_relay,
            relay_candidates_json=str(existing.get("relay_candidates_json") or "[]"),
            direct_attempts=int(existing.get("direct_attempts") or 0),
            relay_attempts=int(existing.get("relay_attempts") or 0),
            tried_relays_json=str(existing.get("tried_relays_json") or "[]"),
            last_error="",
            last_event=note,
        )
        self._custom_auto_park[vmail_guid] = True
        self.engine.db.add_datastream_entry(3, explicit_relay or to_call or self.engine.config.callsign, f"[VMAIL AUTO] {note}")
        self.wake()
        await self._emit_status_update()
        return self._decorate_job(job)

    async def cancel_job(self, vmail_guid: str, *, reason: str = "Stopped by operator") -> dict[str, Any] | None:
        existing = self.engine.db.get_vmail_delivery_job(vmail_guid)
        if not existing:
            return None
        job = self.engine.db.upsert_vmail_delivery_job(
            vmail_guid=vmail_guid,
            target_callsign=str(existing.get("target_callsign") or ""),
            recipient_email=str(existing.get("recipient_email") or ""),
            state="cancelled",
            watch_band=str(existing.get("watch_band") or ""),
            watch_freq_hz=int(existing.get("watch_freq_hz") or 0),
            watch_started_at=str(existing.get("watch_started_at") or ""),
            watch_expires_at=str(existing.get("watch_expires_at") or ""),
            chosen_relay=str(existing.get("chosen_relay") or ""),
            relay_candidates_json=str(existing.get("relay_candidates_json") or "[]"),
            direct_attempts=int(existing.get("direct_attempts") or 0),
            relay_attempts=int(existing.get("relay_attempts") or 0),
            tried_relays_json=str(existing.get("tried_relays_json") or "[]"),
            last_error="",
            last_event=reason,
        )
        if self.active_job_vmail_guid == vmail_guid:
            self._outcome = "cancelled"
            self._outcome_detail = reason
            self._outcome_event.set()
        self.wake()
        await self._emit_status_update()
        return self._decorate_job(job)

    async def get_relay_candidates(
        self,
        target_callsign: str,
        *,
        refresh_psk: bool = True,
        exclude_relays: list[str] | None = None,
    ) -> dict[str, Any]:
        """Computes two-hop `<S:V>` relay rankings for `target_callsign`, refreshing PSKReporter + VOACAP when available."""
        clean_target = base_callsign(target_callsign)
        if not clean_target:
            return {"target_callsign": "", "target_locator": "", "voacap_used": False, "solar_ssn": 0, "candidates": []}
        psk_spots: list[dict[str, Any]] = []
        if refresh_psk and (self.engine.config.grid_buster_url or "").strip():
            psk_res = await self.engine.integrations.fetch_grid_buster_callsign_spots(clean_target, minutes=120)
            if psk_res.get("ok"):
                psk_spots = list(psk_res.get("spots") or [])
                self.engine.vmail.record_psk_spots_as_path_reports(clean_target, psk_spots)
        return await rank_relay_candidates_async(
            self.engine.db,
            self.engine.config,
            self.engine.integrations,
            clean_target,
            active_band=self.engine.rig.state.band,
            exclude_relays=exclude_relays,
            psk_spots=psk_spots,
        )

    # --- Event Hooks from SessionEngine ---
    def on_rf_station_heard(
        self,
        *,
        callsign: str,
        band: str,
        frequency_hz: int,
        slot: int = 0,
        snr: int = 0,
        kind: str = "BEACON",
    ) -> None:
        """Wakes any active `watching` job when its recipient appears on RF."""
        call = base_callsign(callsign)
        if not call:
            return
        self._rf_seen_targets[call] = {
            "ts": time.time(),
            "band": str(band or self.engine.rig.state.band).strip().lower(),
            "frequency_hz": int(frequency_hz or self.engine.rig.state.frequency_hz),
            "slot": int(slot or 0),
            "snr": int(snr or 0),
            "kind": kind,
        }
        if kind == "PATHFINDER_DIRECT" and call == self._pf_direct_target:
            self._pf_direct_event.set()
        watching = self.engine.db.list_vmail_delivery_jobs(states=("watching",), limit=50)
        if any(base_callsign(str(j.get("target_callsign") or "")) == call for j in watching):
            self.wake()

    async def on_relay_notify_received(
        self,
        *,
        from_callsign: str,
        to_callsign: str,
        band: str,
        frequency_hz: int,
        snr: int = 0,
        message: str = "",
    ) -> bool:
        """Queues automatic VMail pickup when a relay sends `<SMP>`/`<SMU>` addressed to our station."""
        my_base = base_callsign(self.engine.config.callsign)
        to_base = base_callsign(to_callsign)
        relay_base = base_callsign(from_callsign)
        if not my_base or to_base != my_base or not relay_base or relay_base == my_base:
            return False
        if not self.engine.config.vmail_auto_pickup_enabled or self.engine.config.ptt_disabled:
            return False

        # Respect contact blocklist
        contact = self.engine.db.query_one("SELECT is_blocked FROM contact WHERE UPPER(callsign) = ?", (relay_base,))
        if contact and int(contact.get("is_blocked") or 0) == 1:
            return False

        now = time.time()
        cooldown = max(60, int(self.engine.config.vmail_auto_pickup_cooldown_sec or 900))
        last_try = self._pickup_last_attempt_by_relay.get(relay_base, 0.0)
        if (now - last_try) < cooldown:
            logger.info(
                "[VMAIL PICKUP] Skipping repeat <SMP> from %s (cooldown %ds remaining)",
                relay_base,
                int(cooldown - (now - last_try)),
            )
            return False

        if any(item["relay_callsign"] == relay_base for item in self._pickup_queue) or self._pickup_active_relay == relay_base:
            return False

        is_urgent = "<SMU>" in str(message or "").upper()
        req = {
            "relay_callsign": relay_base,
            "band": str(band or self.engine.rig.state.band).strip().lower(),
            "frequency_hz": int(frequency_hz or self.engine.rig.state.frequency_hz),
            "snr": int(snr or 0),
            "urgent": is_urgent,
            "queued_at": utc_now_iso(),
            "ready_at": now + self._pickup_courtesy_delay_sec,
        }
        if is_urgent:
            self._pickup_queue.appendleft(req)
        else:
            self._pickup_queue.append(req)
        self.engine.db.add_datastream_entry(
            3,
            relay_base,
            f"[VMAIL AUTO-PICKUP] Queued automatic pickup from {relay_base} on {req['band']} ({'<SMU>' if is_urgent else '<SMP>'}, SNR {snr:+d} dB)",
        )
        self.wake()
        await self._emit_status_update()
        return True

    def on_session_connected(self, partner_call: str, *, is_outgoing: bool) -> None:
        if not self.active_mode:
            return
        if is_outgoing and self.active_mode == "pickup":
            self._pickup_received_count = 0
            self._pickup_awaiting_ack_drain = False
            self._arm_pickup_disconnect_timer(self._pickup_no_mail_timeout_sec)

    def on_peer_vmail_waiting(self, partner_call: str) -> None:
        """Extends pickup wait timeout when a connected relay announces `<VW>` (*VMail Waiting*)."""
        if self.active_mode != "pickup":
            return
        if self.active_partner_call and base_callsign(partner_call) != self.active_partner_call:
            return
        self._pickup_awaiting_ack_drain = False
        extended = max(float(self._pickup_no_mail_timeout_sec), float(self._pickup_vmail_waiting_timeout_sec))
        self._arm_pickup_disconnect_timer(extended)

    async def on_vmail_tx_completed(self, vmail_guid: str, *, is_park: bool) -> None:
        if self.active_mode not in ("deliver_direct", "deliver_park", "deliver_email_gw"):
            return
        if self.active_job_vmail_guid and vmail_guid != self.active_job_vmail_guid:
            return
        self._outcome = "parked" if is_park else "delivered"
        self._outcome_detail = f"{'Parked via' if is_park else 'Delivered to'} {self.active_partner_call}"
        self._outcome_event.set()
        if not self.engine.pending_vmail_tx_queue:
            self._schedule_auto_disconnect(self._post_tx_disconnect_grace_sec)

    async def on_vmail_tx_rejected(self, vmail_guid: str, partner_call: str, tag: str) -> None:
        if self.active_mode not in ("deliver_direct", "deliver_park", "deliver_email_gw"):
            return
        if self.active_job_vmail_guid and vmail_guid != self.active_job_vmail_guid:
            return
        self._outcome = "rejected"
        self._outcome_detail = f"{partner_call} rejected with {tag}"
        self._outcome_event.set()
        self._schedule_auto_disconnect(min(0.5, self._post_tx_disconnect_grace_sec))

    async def on_vmail_rx_received(self, rx_row: dict[str, Any], partner_call: str) -> None:
        _ = rx_row, partner_call
        if self.active_mode == "pickup":
            self._pickup_received_count += 1
            idle_sec = max(5.0, float(self.engine.config.vmail_auto_pickup_idle_disconnect_sec or 15))
            modem_live = bool(
                self.engine.modem.state.control_connected or self.engine.modem.state.data_connected
            )
            tx_pending = bool(
                self.engine.currently_sending
                or self.engine.in_queue
                or self.engine.modem.state.tx_buffer_bytes > 0
            )
            if modem_live and tx_pending:
                # Defer the post-<SMR> idle countdown until `BUFFER 0` confirms `<SMR>` finished transmitting,
                # while keeping a bounded safety timeout so a stalled link never hangs pickup indefinitely.
                self._pickup_awaiting_ack_drain = True
                safety_cap = max(float(self._pickup_vmail_waiting_timeout_sec), idle_sec + 60.0)
                self._arm_pickup_disconnect_timer(safety_cap)
            else:
                self._pickup_awaiting_ack_drain = False
                self._arm_pickup_disconnect_timer(idle_sec)

    def on_tx_buffer_drained(self) -> None:
        """Starts the post-ACK pickup idle countdown once queued `<SMR>` frames finish transmitting (`BUFFER 0`)."""
        if self.active_mode != "pickup" or not self._pickup_awaiting_ack_drain:
            return
        if self.engine.modem.state.link_state != "CONNECTED":
            self._pickup_awaiting_ack_drain = False
            return
        self._pickup_awaiting_ack_drain = False
        idle_sec = max(5.0, float(self.engine.config.vmail_auto_pickup_idle_disconnect_sec or 15))
        self._arm_pickup_disconnect_timer(idle_sec)

    def on_operator_takeover(self, reason: str = "operator activity") -> bool:
        """Yields an active automated VMail session to the live operator without disconnecting."""
        if not self.active_mode:
            return False
        if self.engine.modem.state.link_state != "CONNECTED":
            return False
        mode = self.active_mode
        partner = self.active_partner_call or self.engine.modem.state.connected_callsign or "REMOTE"
        self._cancel_auto_disconnect()
        self._pickup_awaiting_ack_drain = False
        if not self._outcome:
            self._outcome = "operator_takeover"
            self._outcome_detail = f"Yielded to operator ({reason})"
        logger.info(
            "[VMAIL AUTO] Yielded active %s session with %s to operator (%s)",
            mode,
            partner,
            reason,
        )
        self.engine.db.add_datastream_entry(
            3,
            partner,
            f"[VMAIL AUTO] Yielded {mode} session to operator ({reason}) — auto-disconnect cancelled",
            qso_guid=self.engine.current_qso_guid,
        )
        self._outcome_event.set()
        return True

    def on_session_disconnected(self, *, failed_call: str = "", reason: str = "") -> None:
        self._cancel_auto_disconnect()
        self._pickup_awaiting_ack_drain = False
        if self.active_mode:
            if not self._outcome:
                if self.active_mode == "pickup":
                    self._outcome = "picked_up" if self._pickup_received_count > 0 else "empty"
                    self._outcome_detail = f"Picked up {self._pickup_received_count} VMail(s)"
                elif failed_call:
                    self._outcome = "connect_failed"
                    self._outcome_detail = reason or f"No response from {failed_call}"
                else:
                    self._outcome = "disconnected"
                    self._outcome_detail = reason or "Disconnected before confirmation"
            self._outcome_event.set()
        self.wake()

    def _schedule_auto_disconnect(self, delay_sec: float, *, defer_on_active_rx: bool = False) -> None:
        self._cancel_auto_disconnect()

        async def _do_disc() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if defer_on_active_rx and self.active_mode == "pickup":
                    grace_deadline = time.monotonic() + min(30.0, max(5.0, delay_sec * 2.0))
                    while (
                        self.active_mode == "pickup"
                        and self.engine.modem.state.link_state == "CONNECTED"
                        and time.monotonic() < grace_deadline
                    ):
                        rx_partial = int(getattr(self.engine.reassembler, "_pending_text_expected_units", 0) or 0) > 0
                        modem_live = bool(
                            self.engine.modem.state.control_connected or self.engine.modem.state.data_connected
                        )
                        tx_busy = bool(
                            modem_live
                            and (
                                self.engine.currently_sending
                                or self.engine.in_queue
                                or self.engine.modem.state.tx_buffer_bytes > 0
                            )
                        )
                        if not rx_partial and not tx_busy:
                            break
                        await asyncio.sleep(0.25)
                if self.engine.modem.state.link_state == "CONNECTED":
                    await self.engine.disconnect_session()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("[VMAIL AUTO] Auto-disconnect error: %s", exc)

        self._auto_disconnect_task = asyncio.create_task(_do_disc())

    def _arm_pickup_disconnect_timer(self, delay_sec: float) -> None:
        defer_active = self._pickup_received_count > 0 and not self._pickup_awaiting_ack_drain
        self._schedule_auto_disconnect(delay_sec, defer_on_active_rx=defer_active)

    # --- Main Background Orchestrator Loop ---
    async def _run_loop(self) -> None:
        consecutive_errors = 0
        while True:
            # Clear BEFORE stepping so any wake() arriving during _step_once() is never lost.
            self._wake_event.clear()
            try:
                await self._step_once()
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                backoff = max(
                    0.005,
                    min(
                        float(self._error_backoff_max_sec),
                        float(self._error_backoff_base_sec) * (2 ** min(consecutive_errors - 1, 6)),
                    ),
                )
                logger.warning(
                    "[VMAIL AUTO] Loop error (#%d, backing off %.1fs): %s",
                    consecutive_errors,
                    backoff,
                    exc,
                )
                self._wake_event.clear()
                if consecutive_errors == 1:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._wake_event.wait(), timeout=backoff)
                else:
                    await asyncio.sleep(backoff)
                continue
            if self._wake_event.is_set():
                # Coalesce rapid back-to-back wake signals without busy-spinning.
                await asyncio.sleep(max(0.005, float(self._loop_min_yield_sec)))
            else:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake_event.wait(), timeout=self._loop_poll_sec)

    async def _step_once(self) -> None:
        eng = self.engine
        if eng._db_migration_in_progress:
            return

        # Reconcile jobs whose VMail was already manually delivered or deleted
        await self._reconcile_orphaned_jobs()

        # Priority 1: Inbound <SMP>/<SMU> auto-pickup
        if self._pickup_queue and eng.config.vmail_auto_pickup_enabled:
            if self._is_idle_for_rf_action():
                head = self._pickup_queue[0]
                now = time.time()
                if now >= float(head.get("ready_at") or 0.0) and self.tx_pacing_wait_sec(now) <= 0.0:
                    req = self._pickup_queue.popleft()
                    await self._execute_inbound_pickup(req)
                    return

        if not eng.config.vmail_auto_deliver_enabled:
            return

        # Priority 2: Watch jobs whose target just appeared on RF!
        now = time.time()
        watching_jobs = eng.db.list_vmail_delivery_jobs(states=("watching",), limit=50)
        for job in watching_jobs:
            target = base_callsign(str(job.get("target_callsign") or ""))
            exp_ts = _parse_iso(str(job.get("watch_expires_at") or ""))
            if exp_ts is not None and now >= exp_ts:
                await self._transition_watch_expired(job)
                return

            seen = self._rf_seen_targets.get(target)
            if seen and (now - float(seen["ts"])) <= 180.0:
                attempts = int(job.get("direct_attempts") or 0)
                if self._direct_retry_wait_sec(target, attempts, now=now) <= 0.0:
                    if self._is_idle_for_rf_action() and self.tx_pacing_wait_sec(now) <= 0.0:
                        await self._execute_direct_attempt(job, from_watch=True, seen_hint=seen)
                        return

        # Priority 3: Ready `relay_trying` jobs (Stage 4 fallback or operator Park Now)
        relay_jobs = eng.db.list_vmail_delivery_jobs(states=("relay_trying",), limit=20)
        for job in relay_jobs:
            if self._is_idle_for_rf_action() and self.tx_pacing_wait_sec(now) <= 0.0:
                await self._execute_relay_park_step(job)
                return

        # Priority 4: New `pending` or interrupted `direct_trying` / `gathering_path` jobs
        pending_jobs = eng.db.list_vmail_delivery_jobs(states=("pending", "direct_trying", "gathering_path"), limit=20)
        for job in pending_jobs:
            state = str(job.get("state") or "pending")
            if state == "gathering_path":
                if self._is_idle_for_rf_action():
                    await self._execute_gather_path_and_watch(job)
                    return
            else:
                if self._is_idle_for_rf_action() and self.tx_pacing_wait_sec(now) <= 0.0:
                    vmail = eng.db.query_one("SELECT * FROM vmail WHERE guid = ?", (job["vmail_guid"],))
                    if not vmail or int(vmail.get("folder_id") or 0) != FOLDER_OUTBOX:
                        continue
                    recip_email = str(vmail.get("recipient_email") or "").strip()
                    to_call = base_callsign(str(vmail.get("to_callsign") or ""))
                    via_call = base_callsign(str(vmail.get("via_callsign") or "") or str(job.get("chosen_relay") or ""))
                    if recip_email and not to_call and not via_call:
                        await self._execute_email_gw_delivery(job)
                    elif via_call:
                        await self._execute_explicit_relay_park(job, via_call)
                    else:
                        attempts = int(job.get("direct_attempts") or 0)
                        max_direct = max(1, int(eng.config.vmail_auto_max_direct_attempts or 3))
                        if attempts < max_direct and self._direct_retry_wait_sec(to_call, attempts, now=now) > 0.0:
                            continue
                        await self._execute_direct_attempt(job, from_watch=False)
                    return

        # Priority 5: Keep rig parked on primary `watching` job's band & optionally follow PSK spots
        if watching_jobs and self._is_idle_for_rf_action():
            primary = watching_jobs[0]
            await self._maintain_watch_band(primary, now=now)

    async def _reconcile_orphaned_jobs(self) -> None:
        active_jobs = self.engine.db.list_vmail_delivery_jobs(
            states=("pending", "direct_trying", "gathering_path", "watching", "relay_ready", "relay_trying"),
            limit=50,
        )
        for job in active_jobs:
            vguid = str(job["vmail_guid"])
            vmail = self.engine.db.query_one("SELECT folder_id, via_callsign FROM vmail WHERE guid = ?", (vguid,))
            if not vmail:
                self.engine.db.delete_vmail_delivery_job(vguid)
            elif int(vmail.get("folder_id") or 0) != FOLDER_OUTBOX:
                final_state = "parked" if str(vmail.get("via_callsign") or "").strip() else "delivered"
                self._update_job(job, state=final_state, last_event="VMail already delivered outside automator")

    # --- Stage Execution Helpers ---
    def _update_job(self, job: dict[str, Any], **overrides: Any) -> dict[str, Any]:
        merged = {
            "vmail_guid": str(job["vmail_guid"]),
            "target_callsign": str(job.get("target_callsign") or ""),
            "recipient_email": str(job.get("recipient_email") or ""),
            "state": str(job.get("state") or "pending"),
            "watch_band": str(job.get("watch_band") or ""),
            "watch_freq_hz": int(job.get("watch_freq_hz") or 0),
            "watch_started_at": str(job.get("watch_started_at") or ""),
            "watch_expires_at": str(job.get("watch_expires_at") or ""),
            "chosen_relay": str(job.get("chosen_relay") or ""),
            "relay_candidates_json": str(job.get("relay_candidates_json") or "[]"),
            "direct_attempts": int(job.get("direct_attempts") or 0),
            "relay_attempts": int(job.get("relay_attempts") or 0),
            "tried_relays_json": str(job.get("tried_relays_json") or "[]"),
            "last_error": str(job.get("last_error") or ""),
            "last_event": str(job.get("last_event") or ""),
        }
        merged.update(overrides)
        return self.engine.db.upsert_vmail_delivery_job(**merged)

    async def _tune_allowed_band(self, band: str, freq_hz: int = 0) -> tuple[str, int]:
        allowed = self.engine.scheduler.get_allowed_bands_set()
        target_band = str(band or "").strip().lower()
        if target_band not in BAND_CALLING_FREQ_MAP or (allowed and target_band not in allowed):
            cur = str(self.engine.rig.state.band or "").strip().lower()
            if cur in BAND_CALLING_FREQ_MAP and (not allowed or cur in allowed):
                target_band = cur
            elif allowed:
                target_band = sorted(allowed)[0]
            else:
                target_band = "20m"
        target_freq = int(freq_hz or 0)
        if target_freq <= 0 or freq_hz_to_band(target_freq) != target_band:
            target_freq = BAND_CALLING_FREQ_MAP[target_band]
        await self.engine._ale_tune_band(target_band, target_freq)
        return target_band, target_freq

    async def _run_automated_connect_session(
        self,
        *,
        callsign: str,
        band: str,
        freq_hz: int,
        mode: str,
        vmail_guid: str = "",
    ) -> tuple[str, str]:
        """Tunes to an allowed band, enforces LBT + RF pacing, connects, and waits for delivery/pickup outcome."""
        eng = self.engine
        clean_call = base_callsign(callsign)
        try:
            tuned_band, tuned_freq = await self._tune_allowed_band(band, freq_hz)

            # Listen-Before-Transmit channel clear check
            if eng.modem.state.control_connected and not eng.config.ignore_dcd:
                clear = await eng.modem.wait_for_channel_clear(timeout_sec=12.0)
                if not clear:
                    return "channel_busy", f"Channel busy on {tuned_band} ({tuned_freq / 1e6:.6f} MHz)"

            # Multi-radio TX interlock check before recording TX budget / calling
            if eng.config.grid_buster_interlock_enabled:
                chk = await eng.ensure_tx_interlock_lease(
                    action=f"VMAIL AUTO {mode.upper()} -> {clean_call}",
                    callsign=clean_call,
                    operator_initiated=False,
                    short_burst=False,
                    raise_on_block=False,
                )
                if not chk.get("allowed", False):
                    reason = str(chk.get("reason") or "Grid Buster TX interlock active")
                    return "channel_busy", f"Deferred by TX interlock: {reason}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[VMAIL AUTO] Pre-connect error for %s: %s", clean_call, exc)
            return "error", str(exc)

        self.active_mode = mode
        self.active_job_vmail_guid = vmail_guid
        self.active_partner_call = clean_call
        self._outcome = ""
        self._outcome_detail = ""
        self._outcome_event.clear()
        self.record_tx_attempt()
        await self._emit_status_update()

        try:
            await eng.initiate_connect(clean_call, bandwidth=500, is_ping=False, operator_initiated=False)
        except Exception as exc:
            self.active_mode = ""
            self.active_job_vmail_guid = ""
            self.active_partner_call = ""
            await self._emit_status_update()
            return "connect_failed", str(exc)

        # Wait for connection + transfer completion (or disconnect/failure)
        timeout = self._delivery_timeout_sec if mode != "pickup" else max(self._delivery_timeout_sec, self._pickup_no_mail_timeout_sec + 60.0)
        try:
            await asyncio.wait_for(self._outcome_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._outcome = "timeout"
            self._outcome_detail = f"Timed out waiting for {clean_call} on {tuned_band}"
            if eng.modem.state.link_state in ("CONNECTING", "CONNECTED"):
                with suppress(Exception):
                    await eng.disconnect_session()

        outcome = self._outcome or "disconnected"
        detail = self._outcome_detail
        # Ensure graceful auto-disconnect completes before returning so the next job/relay sees DISCONNECTED
        if eng.modem.state.link_state == "CONNECTED" and outcome in ("delivered", "parked", "rejected"):
            disc_task = self._auto_disconnect_task
            if disc_task is not None and not disc_task.done():
                with suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(disc_task), timeout=max(1.0, self._post_tx_disconnect_grace_sec + 1.0))
            elif eng.modem.state.link_state == "CONNECTED":
                with suppress(Exception):
                    await eng.disconnect_session()
        self.active_mode = ""
        self.active_job_vmail_guid = ""
        self.active_partner_call = ""
        await self._emit_status_update()
        return outcome, detail

    async def _execute_direct_attempt(
        self,
        job: dict[str, Any],
        *,
        from_watch: bool,
        seen_hint: dict[str, Any] | None = None,
    ) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        max_direct = max(1, int(eng.config.vmail_auto_max_direct_attempts or 3))
        prior_attempts = int(job.get("direct_attempts") or 0)
        if prior_attempts >= max_direct:
            if from_watch:
                return
            if str(job.get("watch_expires_at") or "").strip():
                self._update_job(
                    job,
                    state="watching",
                    last_event=f"Direct attempt cap ({max_direct}) reached for {target}; resuming watch",
                )
                await self._emit_status_update()
                return
            job = self._update_job(
                job,
                state="gathering_path",
                last_event=f"Direct attempt cap ({max_direct}) reached for {target}; gathering path intelligence...",
            )
            await self._emit_status_update()
            await self._execute_gather_path_and_watch(job)
            return
        attempts = prior_attempts + 1

        # Pick best allowed band
        if seen_hint and seen_hint.get("band"):
            band = str(seen_hint["band"])
            freq_hz = int(seen_hint.get("frequency_hz") or 0)
        else:
            enriched = await eng.get_ale_candidates_enriched(target, lookback_days=14, refresh_psk=False)
            allowed_cands = [c for c in enriched.get("candidates", []) if c.get("allowed")]
            if allowed_cands:
                band = str(allowed_cands[0]["band"])
                freq_hz = int(allowed_cands[0]["frequency_hz"])
            else:
                band = eng.rig.state.band or "20m"
                freq_hz = eng.rig.state.calling_freq_hz

        job = self._update_job(
            job,
            state="direct_trying",
            direct_attempts=attempts,
            last_event=f"Direct connect attempt #{attempts} to {target} on {band}",
        )
        self._last_direct_by_target[target] = time.time()
        eng.db.add_datastream_entry(
            3,
            target,
            f"[VMAIL AUTO] Stage 1 direct attempt #{attempts} to {target} on {band}...",
        )
        await self._emit_status_update()

        outcome, detail = await self._run_automated_connect_session(
            callsign=target,
            band=band,
            freq_hz=freq_hz,
            mode="deliver_direct",
            vmail_guid=vguid,
        )

        # Re-read VMail in case delivery completed cleanly
        vmail_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vguid,))
        if outcome == "delivered" or (vmail_after and int(vmail_after.get("folder_id") or 0) != FOLDER_OUTBOX):
            self._update_job(job, state="delivered", last_error="", last_event=f"Delivered directly to {target} on {band}")
            await self._emit_status_update()
            return

        if outcome == "cancelled":
            return

        if outcome == "operator_takeover":
            restore_state = "watching" if from_watch and str(job.get("watch_expires_at") or "").strip() else "pending"
            self._update_job(job, state=restore_state, last_event=detail or "Yielded to live operator QSO")
            await self._emit_status_update()
            return

        if outcome == "error":
            logger.warning("[VMAIL AUTO] Direct attempt #%d to %s failed with pre-connect error: %s", attempts, target, detail)
            failure_prefix = "Direct connect error"
        elif outcome == "channel_busy":
            logger.info("[VMAIL AUTO] Direct attempt #%d to %s deferred (%s)", attempts, target, detail)
            failure_prefix = "Channel busy"
        else:
            failure_prefix = "Direct connect failed"

        if from_watch:
            # Stay in watching state (with progressive polite backoff) until watch_expires_at
            self._update_job(
                job,
                state="watching",
                last_error=detail,
                last_event=f"{failure_prefix} on attempt #{attempts} ({detail}); resuming watch on {job.get('watch_band') or band}",
            )
            await self._emit_status_update()
            return

        # Stage 1 initial failure/error/busy -> transition out of direct_trying to Stage 2 (gather path & start 2-hour watch)
        job = self._update_job(
            job,
            state="gathering_path",
            last_error=detail,
            last_event=f"{failure_prefix} ({detail}); gathering path intelligence...",
        )
        await self._emit_status_update()
        await self._execute_gather_path_and_watch(job)

    async def _execute_gather_path_and_watch(self, job: dict[str, Any]) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        now = time.time()

        # 1. Fetch & persist Grid Buster PSKReporter spots for target
        psk_spots: list[dict[str, Any]] = []
        if (eng.config.grid_buster_url or "").strip():
            psk_res = await eng.integrations.fetch_grid_buster_callsign_spots(target, minutes=120)
            if psk_res.get("ok"):
                psk_spots = list(psk_res.get("spots") or [])
                saved_psk = eng.vmail.record_psk_spots_as_path_reports(target, psk_spots)
                if saved_psk:
                    eng.db.add_datastream_entry(
                        3,
                        target,
                        f"[VMAIL AUTO] Stored {saved_psk} PSKReporter hearing report(s) for {target}",
                    )

        # 2. Broadcast RF Path Finder (`^TARGET`) respectfully (throttled + LBT + TX budget)
        pf_sent = False
        if (
            not eng.config.ptt_disabled
            and self._can_send_pathfinder_for_target(target, now=now)
            and self.tx_pacing_wait_sec(now) <= 0.0
        ):
            try:
                clear = True
                if eng.modem.state.control_connected and not eng.config.ignore_dcd:
                    clear = await eng.modem.wait_for_channel_clear(timeout_sec=12.0)
                if clear:
                    interlock_ok = True
                    if eng.config.grid_buster_interlock_enabled:
                        chk = await eng.ensure_tx_interlock_lease(
                            action=f"VMAIL AUTO PATHFINDER ^{target}",
                            callsign=target,
                            operator_initiated=False,
                            short_burst=True,
                            raise_on_block=False,
                        )
                        interlock_ok = bool(chk.get("allowed", False))
                    if interlock_ok:
                        self._pf_direct_event.clear()
                        self._pf_direct_target = target
                        pf_frame = eng.vmail.build_pathfinder_query(target)
                        self._last_pf_sent_by_target[target] = time.time()
                        self.record_tx_attempt()
                        await eng.modem.send_kiss_frame(pf_frame)
                        pf_sent = True
                        eng.db.add_datastream_entry(
                            3,
                            target,
                            f"[VMAIL AUTO] Stage 2 Path Finder (^{target}) sent on {eng.rig.state.band}; listening {int(self._pf_listen_sec)}s...",
                        )
                        self._update_job(
                            job,
                            state="gathering_path",
                            last_event=f"Broadcasted ^{target} Path Finder on {eng.rig.state.band}; collecting replies...",
                        )
                        await self._emit_status_update()
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self._pf_direct_event.wait(), timeout=self._pf_listen_sec)
                        if self._pf_direct_event.is_set():
                            # Target answered directly with «R±XX» — try direct connect once more right now
                            # if hourly TX budget permits (courtesy pause so target's TX tail finishes).
                            self._pf_direct_event.clear()
                            self._pf_direct_target = ""
                            self._prune_tx_timestamps(time.time())
                            max_hr = max(1, int(eng.config.vmail_auto_max_tx_per_hour or 8))
                            if len(self._tx_timestamps) < max_hr:
                                if self._pickup_courtesy_delay_sec > 0:
                                    await asyncio.sleep(min(2.0, self._pickup_courtesy_delay_sec))
                                await self._execute_direct_attempt(
                                    job,
                                    from_watch=True,
                                    seen_hint={"band": eng.rig.state.band, "frequency_hz": eng.rig.state.calling_freq_hz},
                                )
                            vmail_chk = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vguid,))
                            if not vmail_chk or int(vmail_chk.get("folder_id") or 0) != FOLDER_OUTBOX:
                                return
                    self._pf_direct_target = ""
            except asyncio.CancelledError:
                self._pf_direct_target = ""
                raise
            except Exception as exc:
                self._pf_direct_target = ""
                logger.warning("[VMAIL AUTO] Stage 2 Path Finder error for %s: %s", target, exc)

        # 3. Pick best allowed band to park on for the watch window
        enriched = await eng.get_ale_candidates_enriched(target, lookback_days=14, refresh_psk=False)
        allowed_cands = [c for c in enriched.get("candidates", []) if c.get("allowed")]
        watch_band = str(allowed_cands[0]["band"]) if allowed_cands else (eng.rig.state.band or "20m")
        watch_band, watch_freq = await self._tune_allowed_band(watch_band)

        # Pre-compute initial relay candidates so operator can inspect them during the 2h watch
        ranked = await rank_relay_candidates_async(
            eng.db,
            eng.config,
            eng.integrations,
            target,
            active_band=watch_band,
            psk_spots=psk_spots,
        )
        cands_json = json.dumps(ranked.get("candidates", [])[:10])

        watch_mins = self._custom_watch_minutes.get(
            vguid,
            max(5, min(1440, int(eng.config.vmail_auto_watch_minutes or 120))),
        )
        now_dt = datetime.now(timezone.utc)
        started_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires_iso = (now_dt + timedelta(minutes=watch_mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._watch_psk_last_check[vguid] = time.time()

        note = (
            f"Watching {watch_band} ({watch_freq / 1e6:.6f} MHz) for {target} for {watch_mins}m"
            + (" (PF collected)" if pf_sent else "")
        )
        self._update_job(
            job,
            state="watching",
            watch_band=watch_band,
            watch_freq_hz=watch_freq,
            watch_started_at=started_iso,
            watch_expires_at=expires_iso,
            relay_candidates_json=cands_json,
            last_event=note,
        )
        eng.db.add_datastream_entry(3, target, f"[VMAIL AUTO] Stage 3: {note}")
        await self._emit_status_update()

    async def _maintain_watch_band(self, job: dict[str, Any], *, now: float) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        watch_band = str(job.get("watch_band") or "").strip().lower()
        watch_freq = int(job.get("watch_freq_hz") or 0)

        # Optional PSKReporter band-following during the 2-hour watch (strictly within auto_band_allowed)
        if (
            eng.config.vmail_auto_watch_follow_spots
            and (eng.config.grid_buster_url or "").strip()
            and (now - self._watch_psk_last_check.get(vguid, 0.0)) >= self._watch_psk_refresh_sec
        ):
            self._watch_psk_last_check[vguid] = now
            psk_res = await eng.integrations.fetch_grid_buster_callsign_spots(target, minutes=15)
            if psk_res.get("ok"):
                fresh_spots = list(psk_res.get("spots") or [])
                eng.vmail.record_psk_spots_as_path_reports(target, fresh_spots)
                allowed = eng.scheduler.get_allowed_bands_set()
                varac_bands = [
                    str(s.get("band") or "").lower()
                    for s in fresh_spots
                    if s.get("is_varac") and str(s.get("band") or "").lower() in BAND_CALLING_FREQ_MAP
                    and (not allowed or str(s.get("band") or "").lower() in allowed)
                ]
                if varac_bands and varac_bands[0] != watch_band:
                    cooldown = max(30, int(eng.config.auto_band_cooldown_sec or 120))
                    if (now - eng._last_qso_or_manual_tune_ts) >= cooldown:
                        new_band, new_freq = await self._tune_allowed_band(varac_bands[0])
                        watch_band, watch_freq = new_band, new_freq
                        self._update_job(
                            job,
                            watch_band=new_band,
                            watch_freq_hz=new_freq,
                            last_event=f"Followed fresh PSKReporter VARAC spot for {target} -> {new_band}",
                        )
                        eng.db.add_datastream_entry(
                            3,
                            target,
                            f"[VMAIL AUTO] Pivoted watch for {target} to {new_band} (fresh PSKReporter spot)",
                        )
                        await self._emit_status_update()

        # Keep rig parked on watch_band CF if drifted/returned from another activity (after manual-tune cooldown)
        if watch_band and eng.rig.state.band.lower() != watch_band:
            cooldown = max(30, int(eng.config.auto_band_cooldown_sec or 120))
            if (now - eng._last_qso_or_manual_tune_ts) >= cooldown:
                await self._tune_allowed_band(watch_band, watch_freq)

    async def _transition_watch_expired(self, job: dict[str, Any]) -> None:
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        auto_park = self._custom_auto_park.get(vguid, bool(self.engine.config.vmail_auto_park_enabled))
        ranked = await self.get_relay_candidates(target, refresh_psk=True)
        cands = ranked.get("candidates", [])
        next_state = "relay_trying" if auto_park else "relay_ready"
        note = (
            f"2h watch expired for {target}; {len(cands)} relay candidate(s) ranked"
            + (" — auto-parking" if auto_park else " — awaiting operator selection")
        )
        self._update_job(
            job,
            state=next_state,
            relay_candidates_json=json.dumps(cands[:10]),
            last_event=note,
        )
        self.engine.db.add_datastream_entry(3, target, f"[VMAIL AUTO] Stage 4: {note}")
        await self._emit_status_update()

    async def _execute_explicit_relay_park(self, job: dict[str, Any], relay_call: str) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        # Pick relay's best allowed band from cqframe or current band
        relay_row = eng.db.query_one(
            "SELECT LOWER(band) AS band, frequency FROM cqframe WHERE UPPER(from_callsign) = ? ORDER BY id DESC LIMIT 1",
            (relay_call,),
        )
        band = str((relay_row or {}).get("band") or eng.rig.state.band or "20m")
        freq_hz = int((relay_row or {}).get("frequency") or 0)
        attempts = int(job.get("relay_attempts") or 0) + 1
        job = self._update_job(
            job,
            state="relay_trying",
            chosen_relay=relay_call,
            relay_attempts=attempts,
            last_event=f"Parking VMail for {target} via explicit relay {relay_call} on {band}",
        )
        await self._emit_status_update()

        outcome, detail = await self._run_automated_connect_session(
            callsign=relay_call,
            band=band,
            freq_hz=freq_hz,
            mode="deliver_park",
            vmail_guid=vguid,
        )
        vmail_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vguid,))
        if outcome in ("parked", "delivered") or (vmail_after and int(vmail_after.get("folder_id") or 0) != FOLDER_OUTBOX):
            self._update_job(job, state="parked", chosen_relay=relay_call, last_error="", last_event=f"Parked via {relay_call} on {band}")
        elif outcome == "operator_takeover":
            self._update_job(
                job,
                state="pending",
                chosen_relay=relay_call,
                last_event=detail or "Yielded to live operator QSO",
            )
        elif outcome != "cancelled":
            self._update_job(
                job,
                state="failed",
                chosen_relay=relay_call,
                last_error=detail,
                last_event=f"Failed parking via explicit relay {relay_call}: {detail}",
            )
        await self._emit_status_update()

    async def _execute_relay_park_step(self, job: dict[str, Any]) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        target = base_callsign(str(job.get("target_callsign") or ""))
        recip_email = str(job.get("recipient_email") or "").strip()
        if recip_email and not target:
            await self._execute_email_gw_delivery(job)
            return
        tried = list(_safe_json_loads(str(job.get("tried_relays_json") or "[]"), []))
        max_relays = max(1, int(eng.config.vmail_auto_max_relay_attempts or 3))

        explicit_relay = base_callsign(str(job.get("chosen_relay") or ""))
        if explicit_relay and explicit_relay not in tried:
            await self._execute_explicit_relay_park(job, explicit_relay)
            return

        prior_relay_attempts = int(job.get("relay_attempts") or 0)
        if len(tried) >= max_relays or prior_relay_attempts >= max_relays:
            self._update_job(
                job,
                state="failed",
                last_error=f"Tried {max(len(tried), prior_relay_attempts)} relay(s) without success ({', '.join(tried) or 'none'})",
                last_event="Relay fallback exhausted; VMail remains in Outbox",
            )
            await self._emit_status_update()
            return

        ranked = await self.get_relay_candidates(target, refresh_psk=False, exclude_relays=tried)
        cands = ranked.get("candidates", [])
        if not cands:
            self._update_job(
                job,
                state="failed",
                relay_candidates_json="[]",
                last_error="No eligible <S:V> relay candidates found on allowed bands",
                last_event="No relay candidates available; VMail remains in Outbox",
            )
            await self._emit_status_update()
            return

        pick = cands[0]
        relay_call = str(pick["callsign"])
        band = str(pick["band"])
        freq_hz = int(pick["frequency_hz"])
        attempts = int(job.get("relay_attempts") or 0) + 1

        # Set via_callsign on Outbox VMail so SessionEngine builds the parked `<SM><TME:><TO:><FRM:>` frame
        eng.db.execute(
            "UPDATE vmail SET via_callsign = ? WHERE guid = ? AND folder_id = ?",
            (relay_call, vguid, FOLDER_OUTBOX),
        )
        job = self._update_job(
            job,
            state="relay_trying",
            chosen_relay=relay_call,
            relay_attempts=attempts,
            relay_candidates_json=json.dumps(cands[:10]),
            last_event=f"Parking for {target} via {relay_call} on {band} (score {pick['total_score']})",
        )
        eng.db.add_datastream_entry(
            3,
            relay_call,
            f"[VMAIL AUTO] Stage 4 parking VMail for {target} via {relay_call} on {band} (score {pick['total_score']}: {', '.join(pick.get('reasons', [])[:3])})",
        )
        await self._emit_status_update()

        outcome, detail = await self._run_automated_connect_session(
            callsign=relay_call,
            band=band,
            freq_hz=freq_hz,
            mode="deliver_park",
            vmail_guid=vguid,
        )

        vmail_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vguid,))
        if outcome in ("parked", "delivered") or (vmail_after and int(vmail_after.get("folder_id") or 0) != FOLDER_OUTBOX):
            self._update_job(
                job,
                state="parked",
                chosen_relay=relay_call,
                last_error="",
                last_event=f"Parked VMail for {target} at {relay_call} on {band}",
            )
            await self._emit_status_update()
            return

        if outcome == "cancelled":
            eng.db.execute("UPDATE vmail SET via_callsign = '' WHERE guid = ? AND folder_id = ?", (vguid, FOLDER_OUTBOX))
            return

        if outcome == "operator_takeover":
            eng.db.execute("UPDATE vmail SET via_callsign = '' WHERE guid = ? AND folder_id = ?", (vguid, FOLDER_OUTBOX))
            self._update_job(job, state="relay_trying", last_event=detail or "Yielded to live operator QSO")
            await self._emit_status_update()
            return

        # Failed or rejected (<SMJ>/<SMFP>) -> clear temporary via_callsign and advance to next candidate after pacing interval
        eng.db.execute("UPDATE vmail SET via_callsign = '' WHERE guid = ? AND folder_id = ?", (vguid, FOLDER_OUTBOX))
        if relay_call not in tried:
            tried.append(relay_call)
        next_state = "failed" if len(tried) >= max_relays else "relay_trying"
        self._update_job(
            job,
            state=next_state,
            chosen_relay="",
            tried_relays_json=json.dumps(tried),
            last_error=detail,
            last_event=(
                f"Relay {relay_call} failed ({detail}); will try next candidate"
                if next_state == "relay_trying"
                else f"All {len(tried)} relay attempt(s) failed ({detail})"
            ),
        )
        await self._emit_status_update()

    async def _execute_email_gw_delivery(self, job: dict[str, Any]) -> None:
        eng = self.engine
        vguid = str(job["vmail_guid"])
        recip_email = str(job.get("recipient_email") or "")
        tried = list(_safe_json_loads(str(job.get("tried_relays_json") or "[]"), []))
        max_attempts = max(1, int(eng.config.vmail_auto_max_relay_attempts or 3))

        prior_relay_attempts = int(job.get("relay_attempts") or 0)
        gateways = rank_email_gateways(
            eng.db,
            eng.config,
            active_band=eng.rig.state.band,
            exclude_gateways=tried,
        )
        if not gateways or len(tried) >= max_attempts or prior_relay_attempts >= max_attempts:
            self._update_job(
                job,
                state="failed",
                last_error="No reachable <S:E> Email Gateways available on allowed bands",
                last_event="Email Gateway auto-delivery could not find a working gateway",
            )
            await self._emit_status_update()
            return

        gw = gateways[0]
        gw_call = str(gw["callsign"])
        band = str(gw["band"])
        freq_hz = int(gw["frequency_hz"])
        attempts = int(job.get("relay_attempts") or 0) + 1
        job = self._update_job(
            job,
            state="relay_trying",
            chosen_relay=gw_call,
            relay_attempts=attempts,
            relay_candidates_json=json.dumps(gateways[:10]),
            last_event=f"Delivering email ({recip_email}) via Email Gateway {gw_call} on {band}",
        )
        eng.db.add_datastream_entry(
            3,
            gw_call,
            f"[VMAIL AUTO] Delivering email for {recip_email} via best Email GW {gw_call} on {band} (SNR {gw['my_snr']:+d} dB)",
        )
        await self._emit_status_update()

        outcome, detail = await self._run_automated_connect_session(
            callsign=gw_call,
            band=band,
            freq_hz=freq_hz,
            mode="deliver_email_gw",
            vmail_guid=vguid,
        )
        vmail_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vguid,))
        if outcome == "delivered" or (vmail_after and int(vmail_after.get("folder_id") or 0) != FOLDER_OUTBOX):
            self._update_job(
                job,
                state="delivered",
                chosen_relay=gw_call,
                last_error="",
                last_event=f"Email delivered via {gw_call} (<ER>)",
            )
        elif outcome == "operator_takeover":
            self._update_job(
                job,
                state="pending",
                chosen_relay="",
                last_event=detail or "Yielded to live operator QSO",
            )
        elif outcome != "cancelled":
            tried.append(gw_call)
            next_state = "failed" if len(tried) >= max_attempts else "pending"
            self._update_job(
                job,
                state=next_state,
                chosen_relay="",
                tried_relays_json=json.dumps(tried),
                last_error=detail,
                last_event=f"Email GW {gw_call} failed ({detail})" + ("; trying next gateway" if next_state == "pending" else ""),
            )
        await self._emit_status_update()

    async def _execute_inbound_pickup(self, req: dict[str, Any]) -> None:
        eng = self.engine
        relay_call = str(req["relay_callsign"])
        band = str(req.get("band") or eng.rig.state.band or "20m")
        freq_hz = int(req.get("frequency_hz") or 0)
        self._pickup_active_relay = relay_call
        self._pickup_last_attempt_by_relay[relay_call] = time.time()
        self._pickup_received_count = 0
        self._pickup_awaiting_ack_drain = False

        eng.db.add_datastream_entry(
            3,
            relay_call,
            f"[VMAIL AUTO-PICKUP] Connecting to {relay_call} on {band} to collect waiting VMail(s)...",
        )
        await self._emit_status_update()

        outcome, detail = await self._run_automated_connect_session(
            callsign=relay_call,
            band=band,
            freq_hz=freq_hz,
            mode="pickup",
            vmail_guid="",
        )
        received = self._pickup_received_count
        self._pickup_active_relay = ""
        if received > 0:
            eng.db.execute(
                "UPDATE vmail_relay_notification SET is_read = 1 WHERE UPPER(from_callsign) = ?",
                (relay_call,),
            )
        eng.db.add_datastream_entry(
            3,
            relay_call,
            (
                f"[VMAIL AUTO-PICKUP] Yielded pickup session with {relay_call} to operator (received {received} VMail(s); {detail})"
                if outcome == "operator_takeover"
                else f"[VMAIL AUTO-PICKUP] Completed pickup from {relay_call}: received {received} VMail(s) ({outcome}: {detail})"
            ),
        )
        await eng.emit_event(
            "vmail_auto_pickup_complete",
            {
                "relay_callsign": relay_call,
                "band": band,
                "received_count": received,
                "outcome": outcome,
                "detail": detail,
                "vmail_counts": eng.vmail.get_folder_counts(),
            },
        )
        await self._emit_status_update()

    # --- Status Serialization ---
    def _decorate_job(self, job: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        exp_ts = _parse_iso(str(job.get("watch_expires_at") or ""))
        watch_rem = max(0, int(exp_ts - now)) if (exp_ts is not None and str(job.get("state") or "") == "watching") else 0
        cands = _safe_json_loads(str(job.get("relay_candidates_json") or "[]"), [])
        tried = _safe_json_loads(str(job.get("tried_relays_json") or "[]"), [])
        return {
            **job,
            "watch_remaining_sec": watch_rem,
            "relay_candidates": cands,
            "tried_relays": tried,
        }

    def get_status_dict(self) -> dict[str, Any]:
        now = time.time()
        self._prune_tx_timestamps(now)
        raw_jobs = self.engine.db.list_vmail_delivery_jobs(limit=30)
        jobs = [self._decorate_job(j) for j in raw_jobs]
        active_jobs = [j for j in jobs if j.get("state") in ACTIVE_JOB_STATES or j.get("state") == "relay_ready"]
        primary = active_jobs[0] if active_jobs else None
        return {
            "enabled": bool(self.engine.config.vmail_auto_deliver_enabled),
            "pickup_enabled": bool(self.engine.config.vmail_auto_pickup_enabled),
            "auto_park_enabled": bool(self.engine.config.vmail_auto_park_enabled),
            "watch_minutes": int(self.engine.config.vmail_auto_watch_minutes or 120),
            "watch_follow_spots": bool(self.engine.config.vmail_auto_watch_follow_spots),
            "deliver_email_gw": bool(self.engine.config.vmail_auto_deliver_email_gw),
            "active_mode": self.active_mode,
            "active_partner": self.active_partner_call,
            "active_job_vmail_guid": self.active_job_vmail_guid,
            "pickup_active_relay": self._pickup_active_relay,
            "pickup_queue": list(self._pickup_queue),
            "holding_band": self.is_holding_band(),
            "tx_budget_used_1h": len(self._tx_timestamps),
            "tx_budget_max_1h": int(self.engine.config.vmail_auto_max_tx_per_hour or 8),
            "next_tx_allowed_in_sec": int(round(self.tx_pacing_wait_sec(now))),
            "primary_job": primary,
            "active_jobs": active_jobs,
            "jobs": jobs,
        }

    async def _emit_status_update(self) -> None:
        await self.engine.emit_event("vmail_auto_update", self.get_status_dict())
