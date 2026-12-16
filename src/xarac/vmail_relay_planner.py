"""Two-hop VMail relay planner combining `cqframe` history, persisted Path Finder, PSKReporter, and Grid Buster VOACAP."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Any, Iterable

from xarac.analytics_qsl import compute_distance_and_bearing, locator_to_latlon
from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.scheduler_ale import BAND_CALLING_FREQ_MAP, base_callsign, freq_hz_to_band


def _parse_iso_ts(raw: str) -> float | None:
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


def _format_age_compact(age_sec: float | None) -> str:
    if age_sec is None or age_sec < 0:
        return ""
    mins = int(round(age_sec / 60.0))
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _allowed_bands(config: StationConfig) -> set[str]:
    return {
        str(b).strip().lower()
        for b in (config.auto_band_allowed or [])
        if str(b).strip().lower() in BAND_CALLING_FREQ_MAP
    }


def resolve_target_locator(
    db: XaracDatabase,
    callsign: str,
    *,
    psk_spots: list[dict[str, Any]] | None = None,
) -> str:
    """Resolves a station's Maidenhead grid locator across contacts, cqframe, pathfinder_report, and PSK spots."""
    base = base_callsign(callsign)
    if not base:
        return ""

    # 1. Contact book
    contact = db.query_one(
        """
        SELECT locator FROM contact
        WHERE (UPPER(callsign) = ? OR UPPER(callsign) LIKE ? OR UPPER(callsign) LIKE ?)
          AND TRIM(COALESCE(locator, '')) != ''
        ORDER BY id DESC LIMIT 1
        """,
        (base, f"{base}-%", f"{base}/%"),
    )
    if contact and locator_to_latlon(str(contact.get("locator") or "")):
        return str(contact["locator"]).strip().upper()

    # 2. Local RF cqframe decodes
    cq = db.query_one(
        """
        SELECT locator FROM cqframe
        WHERE (UPPER(from_callsign) = ? OR UPPER(from_callsign) LIKE ? OR UPPER(from_callsign) LIKE ?)
          AND TRIM(COALESCE(locator, '')) != ''
        ORDER BY id DESC LIMIT 1
        """,
        (base, f"{base}-%", f"{base}/%"),
    )
    if cq and locator_to_latlon(str(cq.get("locator") or "")):
        return str(cq["locator"]).strip().upper()

    # 3. Persisted pathfinder_report target_locator
    pf = db.query_one(
        """
        SELECT target_locator FROM pathfinder_report
        WHERE target_callsign = ? AND TRIM(COALESCE(target_locator, '')) != ''
        ORDER BY id DESC LIMIT 1
        """,
        (base,),
    )
    if pf and locator_to_latlon(str(pf.get("target_locator") or "")):
        return str(pf["target_locator"]).strip().upper()

    # 4. Live PSKReporter spots
    for sp in psk_spots or []:
        sender_base = base_callsign(str(sp.get("sender") or sp.get("sc") or ""))
        receiver_base = base_callsign(str(sp.get("receiver") or sp.get("rc") or ""))
        cand_loc = ""
        if sender_base == base:
            cand_loc = str(sp.get("sender_grid") or sp.get("sl") or "").strip().upper()
        elif receiver_base == base:
            cand_loc = str(sp.get("receiver_grid") or sp.get("rl") or "").strip().upper()
        if cand_loc and locator_to_latlon(cand_loc):
            return cand_loc

    return ""


def _get_blocked_callsigns(db: XaracDatabase) -> set[str]:
    rows = db.query_all("SELECT callsign FROM contact WHERE COALESCE(is_blocked, 0) = 1")
    return {base_callsign(str(r.get("callsign") or "")) for r in rows if r.get("callsign")}


def _collect_relay_pool(
    db: XaracDatabase,
    config: StationConfig,
    *,
    target_base: str,
    exclude_relays: set[str],
    lookback_days: int = 14,
    now_ts: float | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Collects full-history `<S:V>` relay candidates grouped by `(base_callsign, band)` within allowed bands."""
    ts = time.time() if now_ts is None else float(now_ts)
    my_base = base_callsign(config.callsign)
    blocked = _get_blocked_callsigns(db)
    allowed = _allowed_bands(config)
    days = max(1, min(90, int(lookback_days or 14)))
    cutoff_iso = datetime.fromtimestamp(ts - (days * 86400), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows = db.query_all(
        """
        SELECT from_callsign, LOWER(band) AS band, frequency, snr, locator,
               cqframe_time, creation_time, vmail_parking_allowed, is_email_gateway
        FROM cqframe
        WHERE COALESCE(vmail_parking_allowed, 0) = 1
          AND COALESCE(NULLIF(cqframe_time, ''), creation_time) >= ?
        ORDER BY id DESC
        LIMIT 5000
        """,
        (cutoff_iso,),
    )

    pool: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        call = base_callsign(str(row.get("from_callsign") or ""))
        if not call or call == my_base or call == target_base or call in blocked or call in exclude_relays:
            continue
        band = str(row.get("band") or "").strip().lower() or freq_hz_to_band(int(row.get("frequency") or 0))
        if band not in BAND_CALLING_FREQ_MAP:
            continue
        if allowed and band not in allowed:
            continue
        key = (call, band)
        row_iso = str(row.get("cqframe_time") or row.get("creation_time") or "")
        row_ts = _parse_iso_ts(row_iso)
        snr_val = int(row.get("snr") or 0)
        loc = str(row.get("locator") or "").strip().upper()
        if key not in pool:
            pool[key] = {
                "callsign": call,
                "band": band,
                "frequency_hz": BAND_CALLING_FREQ_MAP[band],
                "latest_snr": snr_val,
                "max_snr": snr_val,
                "snr_sum": float(snr_val),
                "beacon_count": 1,
                "last_heard_ts": row_ts,
                "last_heard_iso": row_iso,
                "locator": loc if locator_to_latlon(loc) else "",
                "utc_hours": set(),
            }
        else:
            bkt = pool[key]
            bkt["beacon_count"] += 1
            bkt["max_snr"] = max(int(bkt["max_snr"]), snr_val)
            bkt["snr_sum"] += float(snr_val)
            if not bkt["locator"] and loc and locator_to_latlon(loc):
                bkt["locator"] = loc
            if row_ts is not None and (bkt["last_heard_ts"] is None or row_ts > bkt["last_heard_ts"]):
                bkt["last_heard_ts"] = row_ts
                bkt["last_heard_iso"] = row_iso
                bkt["latest_snr"] = snr_val
        if row_ts is not None:
            pool[key]["utc_hours"].add(datetime.fromtimestamp(row_ts, tz=timezone.utc).hour)

    return pool


def build_relay_candidates(
    db: XaracDatabase,
    config: StationConfig,
    target_callsign: str,
    *,
    active_band: str = "",
    exclude_relays: Iterable[str] | None = None,
    psk_spots: list[dict[str, Any]] | None = None,
    voacap_results: dict[str, dict[str, Any]] | None = None,
    target_locator: str = "",
    lookback_days: int = 14,
    now_ts: float | None = None,
    limit: int = 15,
) -> dict[str, Any]:
    """Ranks candidate `<S:V>` relays across Hop 1 (us -> relay) and Hop 2 (relay -> target)."""
    ts = time.time() if now_ts is None else float(now_ts)
    target_base = base_callsign(target_callsign)
    if not target_base:
        return {"target_callsign": "", "target_locator": "", "candidates": []}

    excluded = {base_callsign(c) for c in (exclude_relays or []) if base_callsign(c)}
    resolved_loc = target_locator.strip().upper() if target_locator else resolve_target_locator(db, target_base, psk_spots=psk_spots)
    cur_band = str(active_band or "").strip().lower()

    pool = _collect_relay_pool(
        db,
        config,
        target_base=target_base,
        exclude_relays=excluded,
        lookback_days=lookback_days,
        now_ts=ts,
    )

    # Gather persisted RF Path Finder & PSKReporter hearing reports for target_base (last 72h)
    pf_rows = db.get_pathfinder_reports(target_callsign=target_base, max_age_hours=72, limit=300)
    rf_pf_by_relay_band: dict[tuple[str, str], dict[str, Any]] = {}
    rf_pf_by_relay_any: dict[str, dict[str, Any]] = {}
    psk_by_relay_band: dict[tuple[str, str], dict[str, Any]] = {}
    psk_by_relay_any: dict[str, dict[str, Any]] = {}
    target_active_bands: set[str] = set()

    for r in pf_rows:
        relay = base_callsign(str(r.get("relay_callsign") or ""))
        if not relay or relay == target_base or bool(r.get("direct")):
            continue
        band = str(r.get("band") or "").strip().lower()
        if band in BAND_CALLING_FREQ_MAP:
            target_active_bands.add(band)
        obs_ts = _parse_iso_ts(str(r.get("observed_time") or r.get("creation_time") or ""))
        age_h = max(0.0, (ts - obs_ts) / 3600.0) if obs_ts is not None else float(r.get("age_hours") or 0)
        # Include the relay's self-reported age_hours for RF Path Finder replies
        src = str(r.get("source") or "rf_pathfinder").lower()
        eff_age_h = age_h + (float(r.get("age_hours") or 0) if src.startswith("rf_pathfinder") else 0.0)
        entry = {
            "snr": int(r.get("snr") or 0),
            "age_hours": round(eff_age_h, 2),
            "band": band,
            "source": src,
            "observed_time": str(r.get("observed_time") or ""),
        }
        if src.startswith("rf_pathfinder"):
            prev = rf_pf_by_relay_band.get((relay, band))
            if prev is None or entry["age_hours"] < prev["age_hours"]:
                rf_pf_by_relay_band[(relay, band)] = entry
            prev_any = rf_pf_by_relay_any.get(relay)
            if prev_any is None or entry["age_hours"] < prev_any["age_hours"]:
                rf_pf_by_relay_any[relay] = entry
        elif src.startswith("psk"):
            prev = psk_by_relay_band.get((relay, band))
            if prev is None or entry["age_hours"] < prev["age_hours"]:
                psk_by_relay_band[(relay, band)] = entry
            prev_any = psk_by_relay_any.get(relay)
            if prev_any is None or entry["age_hours"] < prev_any["age_hours"]:
                psk_by_relay_any[relay] = entry

    # Merge any live in-flight PSK spots passed directly by caller (even before/beyond DB rows)
    for sp in psk_spots or []:
        sender_b = base_callsign(str(sp.get("sender") or sp.get("sc") or ""))
        receiver_b = base_callsign(str(sp.get("receiver") or sp.get("rc") or ""))
        band = str(sp.get("band") or sp.get("b") or "").strip().lower()
        if band in BAND_CALLING_FREQ_MAP:
            target_active_bands.add(band)
        if sender_b != target_base or not receiver_b or receiver_b == target_base:
            continue
        spot_ts = float(sp.get("timestamp") or sp.get("t") or 0.0)
        age_h = max(0.0, (ts - spot_ts) / 3600.0) if spot_ts > 0 else 0.25
        entry = {
            "snr": int(sp.get("snr") if sp.get("snr") is not None else sp.get("rp", 0) or 0),
            "age_hours": round(age_h, 2),
            "band": band,
            "source": "psk_varac" if sp.get("is_varac", True) else "psk_other",
            "observed_time": "",
        }
        prev = psk_by_relay_band.get((receiver_b, band))
        if prev is None or entry["age_hours"] < prev["age_hours"]:
            psk_by_relay_band[(receiver_b, band)] = entry
        prev_any = psk_by_relay_any.get(receiver_b)
        if prev_any is None or entry["age_hours"] < prev_any["age_hours"]:
            psk_by_relay_any[receiver_b] = entry

    voacap_map = voacap_results or {}
    best_per_call: dict[str, dict[str, Any]] = {}

    for (call, band), bkt in pool.items():
        reasons: list[str] = []

        # --- Hop 1: Us -> Relay (max ~48 pts) ---
        age_sec = max(0.0, ts - bkt["last_heard_ts"]) if bkt["last_heard_ts"] is not None else 999999.0
        age_min = age_sec / 60.0
        if age_min <= 30.0:
            recency_pts = 18.0
        elif age_min <= 120.0:
            recency_pts = 13.0
        elif age_min <= 1440.0:
            recency_pts = 7.0
        else:
            recency_pts = 2.0

        latest_snr = int(bkt["latest_snr"])
        avg_snr = round(bkt["snr_sum"] / max(1, bkt["beacon_count"]), 1)
        snr_pts = max(0.0, min(15.0, (latest_snr + 20.0) * 0.6))
        distinct_hours = len(bkt["utc_hours"])
        uptime_pts = min(12.0, (distinct_hours / 24.0) * 12.0)
        band_bonus = 3.0 if (band in target_active_bands or (cur_band and band == cur_band)) else 0.0
        hop1_score = round(recency_pts + snr_pts + uptime_pts + band_bonus, 1)

        reasons.append(f"Your RX {latest_snr:+d} dB ({_format_age_compact(age_sec)})")
        if distinct_hours >= 4:
            reasons.append(f"Uptime {distinct_hours}/24h UTC")

        # --- Hop 2: Relay -> Recipient ---
        hop2_score = 0.0
        pf_info = rf_pf_by_relay_band.get((call, band)) or rf_pf_by_relay_any.get(call)
        psk_info = psk_by_relay_band.get((call, band)) or psk_by_relay_any.get(call)

        pf_snr: int | None = None
        pf_age_h: float | None = None
        if pf_info and pf_info["age_hours"] <= 48.0:
            pf_snr = int(pf_info["snr"])
            pf_age_h = float(pf_info["age_hours"])
            pf_rec = max(0.0, 8.0 * (1.0 - (pf_age_h / 48.0)))
            pf_snr_bonus = max(0.0, min(8.0, (pf_snr + 18.0) * 0.35))
            pf_pts = 24.0 + pf_rec + pf_snr_bonus
            if pf_info["band"] == band:
                pf_pts += 2.0
            hop2_score += pf_pts
            pf_tag = "Passive PF" if pf_info["source"] == "rf_pathfinder_passive" else "RF PF"
            age_lbl = "<1h" if pf_age_h < 1.0 else f"{int(round(pf_age_h))}h"
            reasons.insert(0, f"{pf_tag} {pf_snr:+d} dB ({pf_info['band']}, {age_lbl})")

        psk_snr: int | None = None
        psk_age_h: float | None = None
        if psk_info and psk_info["age_hours"] <= 24.0:
            psk_snr = int(psk_info["snr"])
            psk_age_h = float(psk_info["age_hours"])
            psk_rec = max(0.0, 8.0 * (1.0 - (psk_age_h / 24.0)))
            psk_snr_bonus = max(0.0, min(6.0, (psk_snr + 20.0) * 0.25))
            base_psk = 16.0 if psk_info["source"] == "psk_varac" else 9.0
            # Avoid double-counting full points if RF PF already confirmed the exact same link
            scale = 0.5 if pf_snr is not None else 1.0
            hop2_score += (base_psk + psk_rec + psk_snr_bonus) * scale
            age_lbl = _format_age_compact(psk_age_h * 3600.0)
            reasons.insert(0 if pf_snr is None else 1, f"PSK spotter {psk_snr:+d} dB ({psk_info['band']}, {age_lbl})")

        voacap_key = f"{call}:{band}"
        voa = voacap_map.get(voacap_key) or voacap_map.get(call)
        voacap_snr: float | None = None
        voacap_mode = ""
        in_skip_zone = False
        target_dist_km = 0.0
        if isinstance(voa, dict) and voa.get("snr_db") is not None:
            voacap_snr = round(float(voa["snr_db"]), 1)
            voacap_mode = str(voa.get("propagation_mode") or "")
            in_skip_zone = bool(voa.get("in_skip_zone"))
            target_dist_km = round(float(voa.get("distance_km") or 0.0), 1)
            if in_skip_zone:
                hop2_score -= 15.0
                reasons.append(f"VOACAP skip zone ({int(round(target_dist_km))} km)")
            else:
                voa_pts = max(0.0, min(25.0, (voacap_snr + 24.0) * 0.65))
                hop2_score += voa_pts
                reasons.append(f"VOACAP {voacap_mode or 'hf'} {voacap_snr:+.1f} dB ({int(round(target_dist_km))} km)")
        elif resolved_loc and bkt["locator"]:
            dist_info = compute_distance_and_bearing(bkt["locator"], resolved_loc)
            target_dist_km = float(dist_info.get("distance_km") or 0.0)
            # Mild geometric fallback when offline (no Grid Buster VOACAP available)
            if 600.0 <= target_dist_km <= 3500.0:
                hop2_score += 6.0
                reasons.append(f"Good HF skip range ({int(round(target_dist_km))} km)")
            elif 0.0 < target_dist_km < 250.0:
                hop2_score += 4.0
                reasons.append(f"Regional/NVIS ({int(round(target_dist_km))} km)")

        hop2_score = round(hop2_score, 1)
        total_score = round(hop1_score + hop2_score, 1)

        candidate = {
            "callsign": call,
            "band": band,
            "frequency_hz": bkt["frequency_hz"],
            "locator": bkt["locator"],
            "total_score": total_score,
            "hop1_score": hop1_score,
            "hop2_score": hop2_score,
            "my_snr": latest_snr,
            "my_avg_snr": avg_snr,
            "my_last_heard": bkt["last_heard_iso"],
            "my_age_label": _format_age_compact(age_sec),
            "beacon_count": int(bkt["beacon_count"]),
            "distinct_utc_hours": distinct_hours,
            "pf_snr": pf_snr,
            "pf_age_hours": pf_age_h,
            "psk_snr": psk_snr,
            "psk_age_hours": psk_age_h,
            "voacap_snr_db": voacap_snr,
            "voacap_mode": voacap_mode,
            "in_skip_zone": in_skip_zone,
            "target_distance_km": target_dist_km,
            "verified_two_hop": bool(pf_snr is not None or psk_snr is not None),
            "reasons": reasons,
        }
        prev_best = best_per_call.get(call)
        if prev_best is None or candidate["total_score"] > prev_best["total_score"]:
            best_per_call[call] = candidate

    ranked = sorted(
        best_per_call.values(),
        key=lambda c: (-c["total_score"], -c["hop2_score"], -c["my_snr"], c["callsign"]),
    )[: max(1, int(limit or 15))]

    return {
        "target_callsign": target_base,
        "target_locator": resolved_loc,
        "candidates": ranked,
    }


async def rank_relay_candidates_async(
    db: XaracDatabase,
    config: StationConfig,
    integrations: Any,
    target_callsign: str,
    *,
    active_band: str = "",
    exclude_relays: Iterable[str] | None = None,
    psk_spots: list[dict[str, Any]] | None = None,
    lookback_days: int = 14,
    now_ts: float | None = None,
    limit: int = 15,
) -> dict[str, Any]:
    """Async wrapper that evaluates live Grid Buster VOACAP paths for candidate relays before ranking."""
    target_base = base_callsign(target_callsign)
    if not target_base:
        return {"target_callsign": "", "target_locator": "", "voacap_used": False, "solar_ssn": 0, "candidates": []}

    resolved_loc = resolve_target_locator(db, target_base, psk_spots=psk_spots)
    excluded = {base_callsign(c) for c in (exclude_relays or []) if base_callsign(c)}
    voacap_results: dict[str, dict[str, Any]] = {}
    voacap_used = False
    solar_ssn = 0.0

    target_coords = locator_to_latlon(resolved_loc) if resolved_loc else None
    if target_coords and integrations is not None and (config.grid_buster_url or "").strip():
        pool = _collect_relay_pool(
            db,
            config,
            target_base=target_base,
            exclude_relays=excluded,
            lookback_days=lookback_days,
            now_ts=now_ts,
        )
        voa_paths: list[dict[str, Any]] = []
        for (call, band), bkt in pool.items():
            if not bkt["locator"]:
                continue
            rc = locator_to_latlon(bkt["locator"])
            if not rc:
                continue
            voa_paths.append(
                {
                    "id": f"{call}:{band}",
                    "lat": rc[0],
                    "lon": rc[1],
                    "freq_mhz": round(bkt["frequency_hz"] / 1_000_000.0, 4),
                }
            )
        if voa_paths:
            voa_resp = await integrations.evaluate_voacap_paths(
                tx_lat=target_coords[0],
                tx_lon=target_coords[1],
                paths=voa_paths[:300],
            )
            if voa_resp.get("ok") and isinstance(voa_resp.get("results"), dict):
                voacap_results = voa_resp["results"]
                voacap_used = bool(voacap_results)
                solar_ssn = float(voa_resp.get("solar_ssn") or 0.0)

    ranked = build_relay_candidates(
        db,
        config,
        target_base,
        active_band=active_band,
        exclude_relays=excluded,
        psk_spots=psk_spots,
        voacap_results=voacap_results,
        target_locator=resolved_loc,
        lookback_days=lookback_days,
        now_ts=now_ts,
        limit=limit,
    )
    ranked["voacap_used"] = voacap_used
    ranked["solar_ssn"] = solar_ssn
    return ranked


def rank_email_gateways(
    db: XaracDatabase,
    config: StationConfig,
    *,
    active_band: str = "",
    exclude_gateways: Iterable[str] | None = None,
    lookback_days: int = 14,
    now_ts: float | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Ranks `<S:E>` Email Gateways from full `cqframe` history restricted to `auto_band_allowed`."""
    ts = time.time() if now_ts is None else float(now_ts)
    my_base = base_callsign(config.callsign)
    blocked = _get_blocked_callsigns(db)
    excluded = {base_callsign(c) for c in (exclude_gateways or []) if base_callsign(c)}
    allowed = _allowed_bands(config)
    cur_band = str(active_band or "").strip().lower()
    cutoff_iso = (datetime.fromtimestamp(ts, tz=timezone.utc) - timedelta(days=max(1, int(lookback_days or 14)))).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    rows = db.query_all(
        """
        SELECT from_callsign, LOWER(band) AS band, frequency, snr, locator, cqframe_time, creation_time
        FROM cqframe
        WHERE COALESCE(is_email_gateway, 0) = 1
          AND COALESCE(NULLIF(cqframe_time, ''), creation_time) >= ?
        ORDER BY id DESC
        LIMIT 3000
        """,
        (cutoff_iso,),
    )
    best: dict[str, dict[str, Any]] = {}
    per_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        call = base_callsign(str(row.get("from_callsign") or ""))
        if not call or call == my_base or call in blocked or call in excluded:
            continue
        band = str(row.get("band") or "").strip().lower() or freq_hz_to_band(int(row.get("frequency") or 0))
        if band not in BAND_CALLING_FREQ_MAP:
            continue
        if allowed and band not in allowed:
            continue
        iso = str(row.get("cqframe_time") or row.get("creation_time") or "")
        row_ts = _parse_iso_ts(iso)
        snr = int(row.get("snr") or 0)
        key = (call, band)
        if key not in per_pair:
            per_pair[key] = {
                "callsign": call,
                "band": band,
                "frequency_hz": BAND_CALLING_FREQ_MAP[band],
                "my_snr": snr,
                "last_heard_ts": row_ts,
                "last_heard_iso": iso,
                "utc_hours": set(),
            }
        else:
            bkt = per_pair[key]
            if row_ts is not None and (bkt["last_heard_ts"] is None or row_ts > bkt["last_heard_ts"]):
                bkt["last_heard_ts"] = row_ts
                bkt["last_heard_iso"] = iso
                bkt["my_snr"] = snr
        if row_ts is not None:
            per_pair[key]["utc_hours"].add(datetime.fromtimestamp(row_ts, tz=timezone.utc).hour)

    for (call, band), bkt in per_pair.items():
        age_sec = max(0.0, ts - bkt["last_heard_ts"]) if bkt["last_heard_ts"] is not None else 999999.0
        age_min = age_sec / 60.0
        rec_pts = 25.0 if age_min <= 30.0 else (18.0 if age_min <= 120.0 else (9.0 if age_min <= 1440.0 else 2.0))
        snr_pts = max(0.0, min(20.0, (int(bkt["my_snr"]) + 20.0) * 0.8))
        uptime_pts = min(12.0, (len(bkt["utc_hours"]) / 24.0) * 12.0)
        band_bonus = 6.0 if (cur_band and band == cur_band) else 0.0
        total = round(rec_pts + snr_pts + uptime_pts + band_bonus, 1)
        cand = {
            "callsign": call,
            "band": band,
            "frequency_hz": bkt["frequency_hz"],
            "total_score": total,
            "my_snr": int(bkt["my_snr"]),
            "my_last_heard": bkt["last_heard_iso"],
            "my_age_label": _format_age_compact(age_sec),
            "distinct_utc_hours": len(bkt["utc_hours"]),
            "reasons": [
                f"Email GW <S:E> on {band}",
                f"Your RX {int(bkt['my_snr']):+d} dB ({_format_age_compact(age_sec)})",
            ],
        }
        prev = best.get(call)
        if prev is None or cand["total_score"] > prev["total_score"]:
            best[call] = cand

    return sorted(best.values(), key=lambda c: (-c["total_score"], -c["my_snr"], c["callsign"]))[: max(1, int(limit or 10))]
