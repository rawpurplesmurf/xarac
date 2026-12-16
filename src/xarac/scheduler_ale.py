"""PSKReporter VarAC Auto-Band Engine, Daily UTC Frequency Scheduler, Multi-Band Scanner, and ALE."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from xarac.config import DEFAULT_BAND_CALLING_FREQS, StationConfig
from xarac.db import XaracDatabase, utc_now_iso

BAND_CALLING_FREQ_MAP: dict[str, int] = {
    str(item["band"]).lower(): int(item["calling_freq_hz"]) for item in DEFAULT_BAND_CALLING_FREQS
}

VALID_ALE_MODES = {"smart", "call_direct", "passive_only"}


def base_callsign(callsign: str) -> str:
    """Normalizes a callsign to its uppercase base call without SSID or portable suffixes."""
    return str(callsign or "").strip().upper().split("/")[0].split("-")[0].strip()


def _parse_iso_ts(iso_str: str) -> float | None:
    clean = str(iso_str or "").strip()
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


def _utc_hour_distance(hour_a: int, hour_b: int) -> int:
    diff = abs(hour_a - hour_b) % 24
    return min(diff, 24 - diff)


def _format_age_short(age_min: float | None) -> str:
    if age_min is None or age_min < 0:
        return ""
    mins = int(round(age_min))
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def freq_hz_to_band(freq_hz: int) -> str:
    """Maps a frequency in Hz to its amateur band name from `DEFAULT_BAND_CALLING_FREQS`."""
    for item in DEFAULT_BAND_CALLING_FREQS:
        if int(item["lower_limit_hz"]) <= int(freq_hz) <= int(item["upper_limit_hz"]):
            return str(item["band"]).lower()
    return ""


def calculate_varac_band_score(stats: dict[str, Any], local_rx_count: int = 0) -> float:
    """Grid Buster JS8Call-style band score for VarAC corridor propagation + local RF decodes."""
    count = float(stats.get("count") or 0)
    avg_dist = float(stats.get("avg_distance") or 0)
    wanted = float(stats.get("wanted_count") or 0)
    prop_score = count * (avg_dist / 1000.0)
    wanted_bonus = wanted * 5000.0
    local_bonus = float(max(0, local_rx_count)) * 250.0
    return round(prop_score + wanted_bonus + local_bonus, 1)


class SchedulerAndAleEngine:
    """Manages PSKReporter-driven Auto-Band, time-based UTC frequency schedules, multi-band scanning, and ALE."""

    def __init__(self, config: StationConfig, db: XaracDatabase) -> None:
        self.config = config
        self.db = db
        self.schedule_entries: list[dict[str, Any]] = list(config.schedule_entries)
        self.scanner_frequencies_hz: list[int] = [int(f) for f in config.scanner_frequencies_hz]
        self.scan_interval_sec: int = 15
        self.busy_hold_sec: int = 30
        self.send_beacon_on_step: bool = False
        self.scanner_active: bool = False
        self.scanner_index: int = 0

        # PSKReporter VarAC corridor cache & Auto-Band state
        self.psk_my_grid: str = config.locator[:4].upper()
        self.psk_summary: dict[str, dict[str, Any]] = {}
        self.psk_spots: list[dict[str, Any]] = []
        self.psk_updated_at: str = ""
        self.psk_error: str = ""
        self.band_since_ts: float = time.time()
        self.tracked_band: str = ""
        self.last_band_scores: dict[str, dict[str, Any]] = {}
        self.last_autoband_decision: dict[str, Any] = {
            "source": "idle",
            "reason": "Auto-Band idle",
            "best_band": "",
            "switched_to": "",
            "evaluated_at": "",
        }

        # ALE active state
        self.ale_active: bool = False
        self.ale_target_callsign: str = ""
        self.ale_mode: str = "smart"
        self.ale_phase: str = "idle"
        self.ale_attempt_index: int = 0
        self.ale_candidates: list[dict[str, Any]] = []
        self.ale_plan: list[dict[str, Any]] = []
        self.ale_current_band: str = ""
        self.ale_current_freq_hz: int = 0
        self.ale_dwell_until_ts: float = 0.0
        self.ale_dwell_total_sec: int = 0
        self.ale_started_at: str = ""
        self.ale_last_message: str = ""
        self.ale_start_freq_hz: int = 0
        self.ale_start_band: str = ""
        self.ale_psk_spots_found: int = 0
        self.ale_bandwidth: int = 2300
        self.ale_is_ping: bool = False
        self.ale_probe_pathfinder: bool = False
        self.ale_restore_start_freq: bool = True
        self.ale_listen_dwell_sec: int = 20

    def sync_from_config(self) -> None:
        """Refreshes schedule & scanner lists from `StationConfig` after reload/update."""
        if self.config.schedule_entries:
            self.schedule_entries = list(self.config.schedule_entries)
        if self.config.scanner_frequencies_hz:
            self.scanner_frequencies_hz = [int(f) for f in self.config.scanner_frequencies_hz]

    def update_psk_corridor_data(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Stores the latest Grid Buster PSKReporter `VARAC` corridor spot response."""
        if payload.get("ok"):
            self.psk_my_grid = str(payload.get("my_grid") or self.config.locator[:4].upper())
            raw_sum = payload.get("summary") or {}
            self.psk_summary = {str(k).lower(): dict(v) for k, v in raw_sum.items() if isinstance(v, dict)}
            self.psk_spots = list(payload.get("spots") or [])
            self.psk_updated_at = utc_now_iso()
            self.psk_error = ""
            self.compute_band_scores()
        else:
            self.psk_error = str(payload.get("error") or "Unavailable")
        return self.get_psk_status_dict()

    def get_allowed_bands_set(self) -> set[str]:
        """Returns normalized allowed bands restricted to known amateur bands."""
        out: set[str] = set()
        for b in self.config.auto_band_allowed or []:
            bl = str(b).strip().lower()
            if bl in BAND_CALLING_FREQ_MAP:
                out.add(bl)
        return out

    def get_recent_local_rx_counts(self, window_minutes: int = 15) -> dict[str, int]:
        """Counts distinct stations heard locally on RF (`cqframe`) per band in recent window."""
        cutoff_iso = datetime.fromtimestamp(
            time.time() - (max(1, int(window_minutes)) * 60),
            tz=timezone.utc,
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self.db.query_all(
            """
            SELECT LOWER(band) AS band, COUNT(DISTINCT from_callsign) AS cnt
            FROM cqframe
            WHERE creation_time >= ?
            GROUP BY LOWER(band)
            """,
            (cutoff_iso,),
        )
        return {str(r["band"]).lower(): int(r["cnt"] or 0) for r in rows if r.get("band")}

    def compute_band_scores(self, local_rx_by_band: dict[str, int] | None = None) -> dict[str, dict[str, Any]]:
        """Computes per-band Auto-Band scores across PSKReporter VARAC spots and local decodes."""
        local_counts = local_rx_by_band if local_rx_by_band is not None else self.get_recent_local_rx_counts()
        allowed = self.get_allowed_bands_set()
        all_bands = set(self.psk_summary.keys()) | set(local_counts.keys()) | allowed
        scores: dict[str, dict[str, Any]] = {}
        for b in sorted(all_bands):
            if b not in BAND_CALLING_FREQ_MAP:
                continue
            stats = self.psk_summary.get(b, {})
            local_cnt = int(local_counts.get(b, 0))
            score = calculate_varac_band_score(stats, local_rx_count=local_cnt)
            scores[b] = {
                "band": b,
                "calling_freq_hz": BAND_CALLING_FREQ_MAP[b],
                "allowed": b in allowed,
                "count": int(stats.get("count") or 0),
                "home_count": int(stats.get("home_count") or 0),
                "adjacent_count": int(stats.get("adjacent_count") or 0),
                "avg_distance": int(stats.get("avg_distance") or 0),
                "max_distance": int(stats.get("max_distance") or 0),
                "avg_snr": int(stats.get("avg_snr") or 0),
                "wanted_count": int(stats.get("wanted_count") or 0),
                "local_rx_count": local_cnt,
                "score": score,
            }
        self.last_band_scores = scores
        return scores

    def note_band_observed(self, band: str, now_ts: float | None = None) -> None:
        bl = str(band or "").strip().lower()
        ts = time.time() if now_ts is None else now_ts
        if bl and bl != self.tracked_band:
            self.tracked_band = bl
            self.band_since_ts = ts

    def _resolve_active_schedule_band(self, utc_hhmm: str, allowed: set[str]) -> tuple[str | None, int | None, bool]:
        """Finds the most recent active UTC schedule entry allowed by `auto_band_allowed`."""
        valid: list[tuple[str, str, int, bool]] = []
        for entry in self.schedule_entries:
            hhmm = str(entry.get("utc_time") or "").strip()
            band = str(entry.get("band") or "").strip().lower()
            freq = int(entry.get("frequency_hz") or BAND_CALLING_FREQ_MAP.get(band, 0))
            if not band and freq:
                band = freq_hz_to_band(freq)
            if len(hhmm) == 5 and hhmm[2] == ":" and band in allowed and freq > 0:
                valid.append((hhmm, band, freq, bool(entry.get("send_beacon", False))))
        if not valid:
            return None, None, False
        valid.sort(key=lambda x: x[0])
        chosen = valid[-1]
        for item in valid:
            if item[0] <= utc_hhmm:
                chosen = item
        return chosen[1], chosen[2], chosen[3]

    def evaluate_autoband(
        self,
        *,
        current_band: str,
        now_ts: float | None = None,
        utc_hhmm: str = "",
        local_rx_by_band: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Evaluates whether Auto-Band should pivot bands using PSKReporter VARAC spots + UTC schedule fallback.

        Mirrors Grid Buster's JS8Call Auto-Band scoring, 15m dampener, 30m anti-camping forced pivot,
        and 1.2x challenger hysteresis — strictly restricted to `config.auto_band_allowed`.
        """
        ts = time.time() if now_ts is None else now_ts
        cur_band = str(current_band or "").strip().lower()
        self.note_band_observed(cur_band, now_ts=ts)
        allowed = self.get_allowed_bands_set()
        scores = self.compute_band_scores(local_rx_by_band=local_rx_by_band)

        if not allowed:
            decision = {
                "target_band": None,
                "target_freq_hz": None,
                "send_beacon": False,
                "source": "idle",
                "reason": "No allowed bands selected",
                "best_band": cur_band,
                "switched_to": "",
                "evaluated_at": utc_now_iso(),
            }
            self.last_autoband_decision = decision
            return decision

        allowed_scores = {b: info for b, info in scores.items() if b in allowed}
        has_psk_activity = any(info["score"] > 0 for info in allowed_scores.values())

        if has_psk_activity:
            time_on_band = max(0.0, ts - self.band_since_ts)
            cur_info = allowed_scores.get(cur_band)
            cur_local_rx = int(cur_info["local_rx_count"]) if cur_info else 0
            cur_wanted = int(cur_info["wanted_count"]) if cur_info else 0
            has_active_targets = cur_local_rx > 0 or cur_wanted > 0

            forced_pivot = False
            best_band: str | None = cur_band if cur_band in allowed else None
            best_score = 0.0

            if best_band is None:
                # Current band is outside allowed bands — move immediately to highest-scoring allowed band
                forced_pivot = True
                best_score = 0.0
            elif time_on_band >= 30 * 60 and not has_active_targets:
                # 30-minute anti-camping forced pivot
                forced_pivot = True
                best_band = None
                best_score = 0.0
            else:
                best_score = float(cur_info["score"]) if cur_info else 0.0
                if cur_local_rx > 0:
                    best_score += 2000.0
                elif cur_wanted > 0:
                    best_score += 1000.0
                elif time_on_band >= 15 * 60:
                    best_score *= 0.5

            challenger_band = best_band
            challenger_score = best_score
            for b, info in sorted(allowed_scores.items()):
                if forced_pivot and b == cur_band and len(allowed_scores) > 1:
                    continue
                sc = float(info["score"])
                if sc <= 0:
                    continue
                if challenger_band is None or sc > (challenger_score * 1.2) or (challenger_score == 0 and sc > 0):
                    challenger_band = b
                    challenger_score = sc

            if challenger_band and challenger_band != cur_band:
                c_info = allowed_scores[challenger_band]
                reason = (
                    f"PSKReporter VARAC pivot to {challenger_band} "
                    f"(spots={c_info['count']}, wanted={c_info['wanted_count']}, score={c_info['score']})"
                )
                decision = {
                    "target_band": challenger_band,
                    "target_freq_hz": BAND_CALLING_FREQ_MAP[challenger_band],
                    "send_beacon": False,
                    "source": "pskreporter",
                    "reason": reason,
                    "best_band": challenger_band,
                    "switched_to": challenger_band,
                    "evaluated_at": utc_now_iso(),
                }
                self.last_autoband_decision = decision
                return decision

            decision = {
                "target_band": None,
                "target_freq_hz": None,
                "send_beacon": False,
                "source": "pskreporter",
                "reason": f"Holding {cur_band or 'band'} (score={round(best_score, 1)})",
                "best_band": challenger_band or cur_band,
                "switched_to": "",
                "evaluated_at": utc_now_iso(),
            }
            self.last_autoband_decision = decision
            return decision

        # Fallback: UTC Frequency Schedule (strictly filtered by allowed bands)
        hhmm = utc_hhmm or time.strftime("%H:%M", time.gmtime(ts))
        sch_band, sch_freq, sch_beacon = self._resolve_active_schedule_band(hhmm, allowed)
        if sch_band and sch_freq and sch_band != cur_band:
            decision = {
                "target_band": sch_band,
                "target_freq_hz": sch_freq,
                "send_beacon": sch_beacon,
                "source": "schedule",
                "reason": f"UTC schedule fallback ({hhmm} UTC -> {sch_band})",
                "best_band": sch_band,
                "switched_to": sch_band,
                "evaluated_at": utc_now_iso(),
            }
            self.last_autoband_decision = decision
            return decision

        decision = {
            "target_band": None,
            "target_freq_hz": None,
            "send_beacon": False,
            "source": "schedule" if sch_band else "idle",
            "reason": f"Holding {cur_band or 'band'} (no stronger allowed VarAC band)",
            "best_band": sch_band or cur_band,
            "switched_to": "",
            "evaluated_at": utc_now_iso(),
        }
        self.last_autoband_decision = decision
        return decision

    def update_scheduler(
        self,
        schedule_entries: list[dict[str, Any]],
        scanner_frequencies_hz: list[int],
        scan_interval_sec: int = 15,
        busy_hold_sec: int = 30,
        send_beacon_on_step: bool = False,
        auto_band_allowed: list[str] | None = None,
        auto_band_cooldown_sec: int | None = None,
    ) -> dict[str, Any]:
        if schedule_entries is not None:
            self.schedule_entries = list(schedule_entries)
            self.config.schedule_entries = list(schedule_entries)
        if scanner_frequencies_hz:
            freqs = [int(f) for f in scanner_frequencies_hz if int(f) > 0]
            if freqs:
                self.scanner_frequencies_hz = freqs
                self.config.scanner_frequencies_hz = list(freqs)
        self.scan_interval_sec = max(5, int(scan_interval_sec))
        self.busy_hold_sec = max(5, int(busy_hold_sec))
        self.send_beacon_on_step = bool(send_beacon_on_step)
        if auto_band_allowed is not None:
            cleaned = [str(b).strip().lower() for b in auto_band_allowed if str(b).strip().lower() in BAND_CALLING_FREQ_MAP]
            self.config.auto_band_allowed = cleaned
        if auto_band_cooldown_sec is not None:
            self.config.auto_band_cooldown_sec = max(30, int(auto_band_cooldown_sec))
        self.compute_band_scores()
        return self.get_status_dict()

    def set_scanner_active(self, active: bool) -> dict[str, Any]:
        self.scanner_active = bool(active)
        self.scanner_index = 0
        return self.get_status_dict()

    def next_scanner_frequency(self) -> int | None:
        if not self.scanner_active or not self.scanner_frequencies_hz:
            return None
        allowed = self.get_allowed_bands_set()
        candidates = [
            f for f in self.scanner_frequencies_hz if (not allowed or freq_hz_to_band(f) in allowed)
        ]
        if not candidates:
            return None
        freq = candidates[self.scanner_index % len(candidates)]
        self.scanner_index = (self.scanner_index + 1) % len(candidates)
        return freq

    def format_schedule_summary(self) -> str:
        if not self.schedule_entries:
            return "None"
        return ";".join(f"{e['utc_time']}|{e.get('band', '')}|{e['frequency_hz']}" for e in self.schedule_entries)

    def build_schedule_peek_response(self) -> str:
        if not self.config.allow_schedule_peeking:
            return "<FSJ>"
        return f"<FSO:{self.format_schedule_summary()}>"

    # --- ALE (Automatic Link Establishment) ---
    def get_ale_candidates(
        self,
        callsign: str,
        lookback_days: int = 14,
        *,
        psk_callsign_spots: list[dict[str, Any]] | None = None,
        pathfinder_results: list[dict[str, Any]] | None = None,
        current_band: str = "",
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Ranks candidate bands using local RF history, UTC diurnal matching, PSKReporter, and Path Finder."""
        clean_call = str(callsign or "").strip().upper()
        base_call = base_callsign(clean_call)
        if not base_call:
            return []

        ts = time.time() if now_ts is None else float(now_ts)
        now_utc_hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
        days = max(1, min(365, int(lookback_days)))
        allowed = self.get_allowed_bands_set()
        corridor_scores = self.last_band_scores or self.compute_band_scores()
        cur_band = str(current_band or "").strip().lower()
        cutoff_iso = datetime.fromtimestamp(ts - (days * 86400), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1. Local RF cqframe decodes within lookback_days
        cq_rows = self.db.query_all(
            """
            SELECT frequency, LOWER(band) AS band, snr, cqframe_time, creation_time, from_callsign
            FROM cqframe
            WHERE (UPPER(from_callsign) = ? OR UPPER(from_callsign) LIKE ? OR UPPER(from_callsign) LIKE ?)
              AND COALESCE(NULLIF(cqframe_time, ''), creation_time) >= ?
            ORDER BY id DESC
            LIMIT 500
            """,
            (base_call, f"{base_call}-%", f"{base_call}/%", cutoff_iso),
        )

        # 2. Local RF broadcasts within lookback_days
        bcast_rows = self.db.query_all(
            """
            SELECT frequency, LOWER(band) AS band, snr, broadcast_time, creation_time
            FROM broadcast
            WHERE (UPPER(from_callsign) = ? OR UPPER(from_callsign) LIKE ? OR UPPER(from_callsign) LIKE ?)
              AND COALESCE(NULLIF(broadcast_time, ''), creation_time) >= ?
            ORDER BY id DESC
            LIMIT 200
            """,
            (base_call, f"{base_call}-%", f"{base_call}/%", cutoff_iso),
        )

        # 3. Completed QSOs within lookback_days
        qso_rows = self.db.query_all(
            """
            SELECT frequency, LOWER(band) AS band, snr_received, starttime
            FROM qso
            WHERE is_ping = 0
              AND (UPPER(callsign) = ? OR UPPER(callsign) LIKE ? OR UPPER(callsign) LIKE ?)
              AND starttime >= ?
            ORDER BY id DESC
            LIMIT 200
            """,
            (base_call, f"{base_call}-%", f"{base_call}/%", cutoff_iso),
        )

        per_band: dict[str, dict[str, Any]] = {}

        def _bucket(band_name: str) -> dict[str, Any] | None:
            bn = str(band_name or "").strip().lower()
            if bn not in BAND_CALLING_FREQ_MAP:
                return None
            if bn not in per_band:
                per_band[bn] = {
                    "band": bn,
                    "frequency_hz": BAND_CALLING_FREQ_MAP[bn],
                    "heard_count": 0,
                    "max_snr": None,
                    "snr_sum": 0.0,
                    "snr_cnt": 0,
                    "last_heard_ts": None,
                    "last_heard_iso": "",
                    "utc_window_hits": 0,
                    "qso_count": 0,
                    "qso_utc_hits": 0,
                    "psk_varac_count": 0,
                    "psk_varac_age_min": None,
                    "psk_varac_snr": None,
                    "psk_other_count": 0,
                    "psk_other_age_min": None,
                    "psk_other_mode": "",
                    "pf_count": 0,
                    "pf_direct": False,
                    "pf_snr": None,
                }
            return per_band[bn]

        # Seed every allowed band so unseen callsigns still get a propagation-ordered plan
        for b in allowed:
            _bucket(b)
        if not per_band:
            fallback_band = cur_band if cur_band in BAND_CALLING_FREQ_MAP else freq_hz_to_band(self.config.rigctld_default_cf_hz) or "20m"
            _bucket(fallback_band)

        for r in cq_rows:
            bn = str(r.get("band") or "").strip().lower() or freq_hz_to_band(int(r.get("frequency") or 0))
            bkt = _bucket(bn)
            if not bkt:
                continue
            bkt["heard_count"] += 1
            snr_val = int(r.get("snr") or 0)
            bkt["max_snr"] = snr_val if bkt["max_snr"] is None else max(bkt["max_snr"], snr_val)
            bkt["snr_sum"] += float(snr_val)
            bkt["snr_cnt"] += 1
            iso = str(r.get("cqframe_time") or r.get("creation_time") or "")
            row_ts = _parse_iso_ts(iso)
            if row_ts is not None:
                if bkt["last_heard_ts"] is None or row_ts > bkt["last_heard_ts"]:
                    bkt["last_heard_ts"] = row_ts
                    bkt["last_heard_iso"] = iso
                row_hour = datetime.fromtimestamp(row_ts, tz=timezone.utc).hour
                if _utc_hour_distance(row_hour, now_utc_hour) <= 2:
                    bkt["utc_window_hits"] += 1

        for r in bcast_rows:
            bn = str(r.get("band") or "").strip().lower() or freq_hz_to_band(int(r.get("frequency") or 0))
            bkt = _bucket(bn)
            if not bkt:
                continue
            bkt["heard_count"] += 1
            iso = str(r.get("broadcast_time") or r.get("creation_time") or "")
            row_ts = _parse_iso_ts(iso)
            if row_ts is not None:
                if bkt["last_heard_ts"] is None or row_ts > bkt["last_heard_ts"]:
                    bkt["last_heard_ts"] = row_ts
                    bkt["last_heard_iso"] = iso
                row_hour = datetime.fromtimestamp(row_ts, tz=timezone.utc).hour
                if _utc_hour_distance(row_hour, now_utc_hour) <= 2:
                    bkt["utc_window_hits"] += 1

        for r in qso_rows:
            bn = str(r.get("band") or "").strip().lower() or freq_hz_to_band(int(r.get("frequency") or 0))
            bkt = _bucket(bn)
            if not bkt:
                continue
            bkt["qso_count"] += 1
            iso = str(r.get("starttime") or "")
            row_ts = _parse_iso_ts(iso)
            if row_ts is not None:
                if bkt["last_heard_ts"] is None or row_ts > bkt["last_heard_ts"]:
                    bkt["last_heard_ts"] = row_ts
                    bkt["last_heard_iso"] = iso
                row_hour = datetime.fromtimestamp(row_ts, tz=timezone.utc).hour
                if _utc_hour_distance(row_hour, now_utc_hour) <= 2:
                    bkt["qso_utc_hits"] += 1

        for sp in psk_callsign_spots or []:
            bn = str(sp.get("band") or "").strip().lower() or freq_hz_to_band(int(sp.get("frequency_hz") or 0))
            bkt = _bucket(bn)
            if not bkt:
                continue
            spot_ts = float(sp.get("timestamp") or 0.0)
            age_min = max(0.0, (ts - spot_ts) / 60.0) if spot_ts > 0 else 15.0
            snr_val = int(sp.get("snr") or 0)
            if sp.get("is_varac"):
                bkt["psk_varac_count"] += 1
                if bkt["psk_varac_age_min"] is None or age_min < bkt["psk_varac_age_min"]:
                    bkt["psk_varac_age_min"] = age_min
                bkt["psk_varac_snr"] = snr_val if bkt["psk_varac_snr"] is None else max(bkt["psk_varac_snr"], snr_val)
            else:
                bkt["psk_other_count"] += 1
                if bkt["psk_other_age_min"] is None or age_min < bkt["psk_other_age_min"]:
                    bkt["psk_other_age_min"] = age_min
                    bkt["psk_other_mode"] = str(sp.get("mode") or "DIGI")

        for pf in pathfinder_results or []:
            if base_callsign(str(pf.get("target_callsign") or "")) != base_call:
                continue
            bn = str(pf.get("band") or "").strip().lower()
            bkt = _bucket(bn)
            if not bkt:
                continue
            bkt["pf_count"] += 1
            if pf.get("direct"):
                bkt["pf_direct"] = True
            pf_snr = int(pf.get("snr") or 0)
            bkt["pf_snr"] = pf_snr if bkt["pf_snr"] is None else max(bkt["pf_snr"], pf_snr)

        candidates: list[dict[str, Any]] = []
        max_corr_score = max(
            (float((corridor_scores.get(bn) or {}).get("score") or 0.0) for bn in per_band),
            default=0.0,
        )
        for bn, bkt in per_band.items():
            score = 0.0
            sources: list[str] = []
            reasons: list[str] = []

            local_age_min = (
                max(0.0, (ts - bkt["last_heard_ts"]) / 60.0)
                if bkt["last_heard_ts"] is not None
                else None
            )
            fresh_local_rf = local_age_min is not None and local_age_min <= 5.0

            # 1. Live local RF recency (< 30 min)
            if local_age_min is not None and local_age_min <= 30.0:
                score += 2500.0 + (1000.0 if fresh_local_rf else 0.0)
                sources.append("local_rf_live")
                snr_txt = f" ({bkt['max_snr']:+d} dB)" if bkt["max_snr"] is not None else ""
                reasons.append(f"Local RF {_format_age_short(local_age_min)}{snr_txt}")

            # 2. Live PSKReporter spots for target callsign
            if bkt["psk_varac_count"] > 0:
                age_m = bkt["psk_varac_age_min"]
                recency_bonus = 600.0 if (age_m is not None and age_m <= 15.0) else 250.0
                snr_bonus = max(0.0, float((bkt["psk_varac_snr"] or 0) + 20) * 6.0)
                score += 2200.0 + recency_bonus + snr_bonus
                sources.append("psk_varac")
                snr_txt = f" ({bkt['psk_varac_snr']:+d} dB)" if bkt["psk_varac_snr"] is not None else ""
                reasons.append(f"PSKReporter VARAC {_format_age_short(age_m)}{snr_txt}")
            elif bkt["psk_other_count"] > 0:
                age_m = bkt["psk_other_age_min"]
                recency_bonus = 300.0 if (age_m is not None and age_m <= 20.0) else 100.0
                score += 900.0 + recency_bonus
                sources.append("psk_other")
                reasons.append(f"PSKReporter {bkt['psk_other_mode'] or 'HF'} {_format_age_short(age_m)}")

            # 3. Path Finder replies
            if bkt["pf_count"] > 0:
                score += 2000.0 if bkt["pf_direct"] else 1600.0
                sources.append("pathfinder")
                pf_lbl = "Direct PF" if bkt["pf_direct"] else f"Path Finder ({bkt['pf_count']} relay)"
                snr_txt = f" ({bkt['pf_snr']:+d} dB)" if bkt["pf_snr"] is not None else ""
                reasons.append(f"{pf_lbl}{snr_txt}")

            # 4. Historical local RF (lookback_days + UTC diurnal window)
            if bkt["heard_count"] > 0:
                max_snr_val = int(bkt["max_snr"] if bkt["max_snr"] is not None else -15)
                score += max(0.0, float(max_snr_val + 24) * 12.0) + float(min(bkt["heard_count"], 25) * 18)
                sources.append("history_rf")
                if local_age_min is None or local_age_min > 30.0:
                    reasons.append(f"Heard {bkt['heard_count']}x (max {max_snr_val:+d} dB)")
                if bkt["utc_window_hits"] > 0:
                    score += 450.0
                    sources.append("history_utc")
                    reasons.append("±2h UTC match")

            # 5. Historical QSOs
            if bkt["qso_count"] > 0:
                score += 350.0 + (200.0 if bkt["qso_utc_hits"] > 0 else 0.0)
                sources.append("qso")
                reasons.append(f"{bkt['qso_count']} prior QSO")

            # 6. Live PSKReporter VARAC corridor propagation score (normalized across bands)
            corr = corridor_scores.get(bn) or {}
            corr_score = float(corr.get("score") or 0.0)
            corr_spots = int(corr.get("count") or 0)
            if corr_score > 0 and max_corr_score > 0:
                score += round(400.0 * (corr_score / max_corr_score), 1) + min(200.0, corr_spots * 3.0)
                sources.append("corridor")
                if not reasons:
                    reasons.append(f"PSK corridor open ({corr_spots} spots)")
            if bn == cur_band:
                score += 5.0

            if not reasons:
                reasons.append("Allowed band (no recent spots)")

            is_allowed = (not allowed) or (bn in allowed)
            avg_snr = round(bkt["snr_sum"] / bkt["snr_cnt"], 1) if bkt["snr_cnt"] > 0 else 0.0
            candidates.append(
                {
                    "rank": 0,
                    "callsign": clean_call,
                    "frequency_hz": bkt["frequency_hz"],
                    "band": bn,
                    "allowed": is_allowed,
                    "max_snr": int(bkt["max_snr"]) if bkt["max_snr"] is not None else 0,
                    "avg_snr": avg_snr,
                    "heard_count": int(bkt["heard_count"]),
                    "qso_count": int(bkt["qso_count"]),
                    "last_heard": bkt["last_heard_iso"],
                    "fresh_local_rf": fresh_local_rf,
                    "psk_varac_count": int(bkt["psk_varac_count"]),
                    "psk_other_count": int(bkt["psk_other_count"]),
                    "corridor_spots": corr_spots,
                    "score": round(score, 1),
                    "sources": sources,
                    "reason": " · ".join(reasons),
                    "status": "pending" if is_allowed else "locked",
                    "detail": "",
                    "lookback_days": days,
                }
            )

        # Allowed bands first (by descending score), then locked bands (view-only intel)
        candidates.sort(key=lambda c: (not c["allowed"], -c["score"], c["band"]))
        for idx, c in enumerate(candidates, start=1):
            c["rank"] = idx
        return candidates

    def start_ale(
        self,
        callsign: str,
        lookback_days: int = 14,
        *,
        candidates: list[dict[str, Any]] | None = None,
        mode: str = "smart",
        bandwidth: int = 2300,
        listen_dwell_sec: int | None = None,
        max_bands: int = 4,
        is_ping: bool = False,
        probe_pathfinder: bool = False,
        restore_start_freq: bool = True,
        start_freq_hz: int = 0,
        start_band: str = "",
        psk_spots_found: int = 0,
    ) -> dict[str, Any]:
        norm_mode = str(mode or "smart").strip().lower()
        if norm_mode not in VALID_ALE_MODES:
            raise ValueError(f"Unsupported ALE mode '{mode}'. Choose smart, call_direct, or passive_only.")
        clean_call = str(callsign or "").strip().upper()
        if not base_callsign(clean_call):
            raise ValueError("Target callsign is required for ALE.")

        cands = (
            [dict(c) for c in candidates]
            if candidates is not None
            else self.get_ale_candidates(clean_call, lookback_days=lookback_days, current_band=start_band)
        )
        allowed_plan = [dict(c) for c in cands if c.get("allowed")][: max(1, int(max_bands))]
        if not allowed_plan:
            raise ValueError("No allowed bands available for ALE (check Allowed Bands in Auto-Band / Scan).")

        for item in allowed_plan:
            item["status"] = "pending"
            item["detail"] = ""

        default_dwell = 60 if norm_mode == "passive_only" else (20 if norm_mode == "smart" else 0)
        dwell = default_dwell if listen_dwell_sec is None else max(5, min(300, int(listen_dwell_sec)))

        self.ale_active = True
        self.ale_target_callsign = clean_call
        self.ale_mode = norm_mode
        self.ale_phase = "scanning" if norm_mode in ("smart", "passive_only") else "calling"
        self.ale_attempt_index = 0
        self.ale_candidates = cands
        self.ale_plan = allowed_plan
        self.ale_current_band = str(allowed_plan[0]["band"])
        self.ale_current_freq_hz = int(allowed_plan[0]["frequency_hz"])
        self.ale_dwell_until_ts = 0.0
        self.ale_dwell_total_sec = dwell
        self.ale_listen_dwell_sec = dwell
        self.ale_started_at = utc_now_iso()
        self.ale_last_message = f"Starting ALE ({norm_mode}) for {clean_call} across {len(allowed_plan)} allowed band(s)"
        self.ale_start_freq_hz = int(start_freq_hz or self.config.rigctld_default_cf_hz)
        resolved_start_band = (start_band or "").strip().lower() or (freq_hz_to_band(self.ale_start_freq_hz) or "20m")
        self.ale_start_band = resolved_start_band
        self.ale_psk_spots_found = int(psk_spots_found)
        self.ale_bandwidth = int(bandwidth or 2300)
        self.ale_is_ping = bool(is_ping)
        self.ale_probe_pathfinder = bool(probe_pathfinder)
        self.ale_restore_start_freq = bool(restore_start_freq)
        return {
            "ale_active": self.ale_active,
            "target_callsign": self.ale_target_callsign,
            "mode": self.ale_mode,
            "phase": self.ale_phase,
            "attempt": 1,
            "total_attempts": len(allowed_plan),
            "current_candidate": allowed_plan[0],
            "plan": list(allowed_plan),
            "candidates": cands,
        }

    def update_ale_candidate_status(self, band: str, status: str, detail: str = "") -> None:
        bn = str(band or "").strip().lower()
        for coll in (self.ale_plan, self.ale_candidates):
            for c in coll:
                if str(c.get("band") or "").lower() == bn:
                    c["status"] = status
                    if detail:
                        c["detail"] = detail

    def stop_ale(self, phase: str = "stopped", message: str = "ALE hunt stopped") -> dict[str, Any]:
        self.ale_active = False
        self.ale_phase = phase
        self.ale_dwell_until_ts = 0.0
        self.ale_last_message = message
        return {
            "ale_active": False,
            "phase": self.ale_phase,
            "message": self.ale_last_message,
        }

    def get_psk_status_dict(self) -> dict[str, Any]:
        return {
            "ok": not bool(self.psk_error),
            "my_grid": self.psk_my_grid,
            "updated_at": self.psk_updated_at,
            "error": self.psk_error,
            "spots_count": len(self.psk_spots),
            "summary": self.psk_summary,
            "band_scores": self.last_band_scores or self.compute_band_scores(),
            "spots": self.psk_spots,
        }

    def get_ale_status_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        ts = time.time() if now_ts is None else float(now_ts)
        dwell_rem = max(0, int(round(self.ale_dwell_until_ts - ts))) if self.ale_dwell_until_ts > ts else 0
        return {
            "active": self.ale_active,
            "target_callsign": self.ale_target_callsign,
            "mode": self.ale_mode,
            "phase": self.ale_phase,
            "attempt_index": self.ale_attempt_index,
            "total_attempts": len(self.ale_plan),
            "current_band": self.ale_current_band,
            "current_freq_hz": self.ale_current_freq_hz,
            "dwell_remaining_sec": dwell_rem,
            "dwell_total_sec": self.ale_dwell_total_sec,
            "started_at": self.ale_started_at,
            "message": self.ale_last_message,
            "psk_spots_found": self.ale_psk_spots_found,
            "bandwidth": self.ale_bandwidth,
            "is_ping": self.ale_is_ping,
            "probe_pathfinder": self.ale_probe_pathfinder,
            "plan": [dict(c) for c in self.ale_plan],
        }

    def get_status_dict(self) -> dict[str, Any]:
        ale_st = self.get_ale_status_dict()
        return {
            "auto_band_enabled": self.config.auto_band_enabled,
            "auto_band_allowed": list(self.config.auto_band_allowed),
            "auto_band_cooldown_sec": self.config.auto_band_cooldown_sec,
            "schedule_entries": list(self.schedule_entries),
            "scanner_frequencies_hz": list(self.scanner_frequencies_hz),
            "scan_interval_sec": self.scan_interval_sec,
            "busy_hold_sec": self.busy_hold_sec,
            "send_beacon_on_step": self.send_beacon_on_step,
            "scanner_active": self.scanner_active,
            "scanner_index": self.scanner_index,
            "psk_updated_at": self.psk_updated_at,
            "psk_spots_count": len(self.psk_spots),
            "psk_error": self.psk_error,
            "band_scores": self.last_band_scores or self.compute_band_scores(),
            "last_autoband_decision": dict(self.last_autoband_decision),
            "ale_active": self.ale_active,
            "ale_target_callsign": self.ale_target_callsign,
            "ale_attempt_index": self.ale_attempt_index,
            "ale_candidates": list(self.ale_candidates),
            "ale": ale_st,
        }
