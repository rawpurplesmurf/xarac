"""Callsign History Dossier, Path Analyzer, Stats, QSL Generator & Grid Map."""

from __future__ import annotations

import gzip
import heapq
import html
import math
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.file_transfer import sanitize_filename

if TYPE_CHECKING:
    from xarac.s3_store import XaracObjectStore


def locator_to_latlon(locator: str) -> tuple[float, float] | None:
    """Converts a 4- or 6-character Maidenhead grid locator (e.g. FN31pr) to (lat, lon)."""
    loc = locator.strip().upper()
    if len(loc) < 4:
        return None
    if not ("A" <= loc[0] <= "R" and "A" <= loc[1] <= "R" and loc[2].isdigit() and loc[3].isdigit()):
        return None
    lon = (ord(loc[0]) - ord("A")) * 20.0 - 180.0 + int(loc[2]) * 2.0
    lat = (ord(loc[1]) - ord("A")) * 10.0 - 90.0 + int(loc[3]) * 1.0
    if len(loc) >= 6 and "A" <= loc[4] <= "X" and "A" <= loc[5] <= "X":
        lon += (ord(loc[4]) - ord("A")) * (2.0 / 24.0) + (1.0 / 24.0)
        lat += (ord(loc[5]) - ord("A")) * (1.0 / 24.0) + (0.5 / 24.0)
    else:
        lon += 1.0
        lat += 0.5
    return round(lat, 4), round(lon, 4)


def latlon_to_locator6(lat: float, lon: float) -> str:
    """Converts GPS (lat, lon) to a 6-character Maidenhead grid locator."""
    adj_lon = max(0.0, min(359.999, lon + 180.0))
    adj_lat = max(0.0, min(179.999, lat + 90.0))
    f1 = chr(ord("A") + int(adj_lon // 20))
    f2 = chr(ord("A") + int(adj_lat // 10))
    s1 = str(int((adj_lon % 20) // 2))
    s2 = str(int((adj_lat % 10) // 1))
    sub1 = chr(ord("a") + int(((adj_lon % 2) / 2.0) * 24))
    sub2 = chr(ord("a") + int(((adj_lat % 1) / 1.0) * 24))
    return f"{f1}{f2}{s1}{s2}{sub1}{sub2}"


def compute_distance_and_bearing(loc1: str, loc2: str) -> dict[str, float]:
    """Calculates Haversine great-circle distance (km & miles) and initial azimuth bearing."""
    p1 = locator_to_latlon(loc1)
    p2 = locator_to_latlon(loc2)
    if not p1 or not p2:
        return {"distance_km": 0.0, "distance_miles": 0.0, "bearing_deg": 0.0}
    lat1, lon1 = math.radians(p1[0]), math.radians(p1[1])
    lat2, lon2 = math.radians(p2[0]), math.radians(p2[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    km = 6371.0 * c
    miles = km * 0.621371
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    brng = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return {
        "distance_km": round(km, 1),
        "distance_miles": round(miles, 1),
        "bearing_deg": round(brng, 1),
    }


class AnalyticsAndQslEngine:
    """Provides Callsign History Dossier, 24h UTC Path Analyzer, Statistics, Map & QSL Generator."""

    def __init__(
        self,
        config: StationConfig,
        db: XaracDatabase,
        object_store: XaracObjectStore | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.object_store = object_store
        self.qsl_dir = os.path.join(self.config.data_dir, "qsl")
        os.makedirs(self.qsl_dir, exist_ok=True)

    def get_callsign_history_dossier(self, callsign: str) -> dict[str, Any]:
        """5-tab Callsign History Dossier."""
        call = callsign.upper().strip()
        contact = self.db.query_one("SELECT * FROM contact WHERE callsign = ?", (call,)) or {}
        beacons = self.db.query_all(
            "SELECT * FROM cqframe WHERE from_callsign = ? AND cqframe_type_id = 1 ORDER BY id DESC LIMIT 100",
            (call,),
        )
        cqs = self.db.query_all(
            "SELECT * FROM cqframe WHERE from_callsign = ? AND cqframe_type_id = 2 ORDER BY id DESC LIMIT 100",
            (call,),
        )
        qsos = self.db.query_all(
            "SELECT * FROM qso WHERE callsign = ? OR clean_callsign = ? ORDER BY id DESC LIMIT 100",
            (call, call),
        )
        broadcasts = self.db.query_all(
            "SELECT * FROM broadcast WHERE from_callsign = ? OR to_callsign = ? ORDER BY id DESC LIMIT 100",
            (call, call),
        )
        chats = self.db.get_station_messages(partner_callsign=call, limit=200)
        return {
            "callsign": call,
            "contact": contact,
            "beacons": beacons,
            "cqs": cqs,
            "qsos": qsos,
            "broadcasts": broadcasts,
            "chats": chats,
        }

    def get_qso_snr_chart(self, qso_guid: str) -> dict[str, Any]:
        """Live & Historical SNR Chart data."""
        samples = self.db.query_all(
            "SELECT * FROM qso_snr_report WHERE qso_guid = ? ORDER BY id ASC",
            (qso_guid,),
        )
        sent = [s for s in samples if s["direction"] == "SENT"]
        rcvd = [s for s in samples if s["direction"] == "RCVD"]
        return {"qso_guid": qso_guid, "sent_series": sent, "rcvd_series": rcvd, "all_samples": samples}

    def run_path_analyzer(
        self,
        callsign: str = "",
        band: str = "",
        locator_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """24-Hour UTC Propagation Matrix (`00:00` to `23:00` UTC)."""
        rows = self.db.query_all("SELECT * FROM cqframe ORDER BY id DESC LIMIT 2000")
        buckets: dict[int, list[dict[str, Any]]] = {h: [] for h in range(24)}
        for r in rows:
            if callsign and r["from_callsign"].upper() != callsign.upper():
                continue
            if band and r["band"].lower() != band.lower():
                continue
            if locator_prefix and not str(r.get("locator", "")).upper().startswith(locator_prefix.upper()):
                continue
            ts = str(r.get("cqframe_time", ""))
            hour = 0
            if "T" in ts and len(ts.split("T")[1]) >= 2 and ts.split("T")[1][:2].isdigit():
                hour = int(ts.split("T")[1][:2]) % 24
            buckets[hour].append(r)

        matrix: list[dict[str, Any]] = []
        for h in range(24):
            items = buckets[h]
            if items:
                snrs = [int(i["snr"]) for i in items]
                avg_snr = round(sum(snrs) / len(snrs), 1)
                max_snr = max(snrs)
                unique_calls = len({i["from_callsign"] for i in items})
            else:
                avg_snr = 0.0
                max_snr = 0
                unique_calls = 0
            matrix.append(
                {
                    "utc_hour": f"{h:02d}:00",
                    "avg_snr": avg_snr,
                    "max_snr": max_snr,
                    "callsign_count": unique_calls,
                    "frame_count": len(items),
                }
            )
        return matrix

    def get_statistics_dashboard(self) -> dict[str, Any]:
        """Aggregate Statistics Dashboard."""
        qso_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM qso") or {}).get("c", 0)
        beacon_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM cqframe WHERE cqframe_type_id = 1") or {}).get("c", 0)
        cq_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM cqframe WHERE cqframe_type_id = 2") or {}).get("c", 0)
        bcast_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM broadcast") or {}).get("c", 0)
        vmail_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM vmail") or {}).get("c", 0)
        alert_cnt = (self.db.query_one("SELECT COUNT(*) AS c FROM alert") or {}).get("c", 0)
        unique_cnt = (
            self.db.query_one(
                "SELECT COUNT(*) AS c FROM (SELECT callsign FROM qso UNION SELECT from_callsign FROM cqframe) AS combined_calls"
            )
            or {}
        ).get("c", 0)
        by_band = self.db.query_all("SELECT band, COUNT(*) AS count FROM qso GROUP BY band ORDER BY count DESC")
        return {
            "total_qsos": int(qso_cnt),
            "unique_callsigns": int(unique_cnt),
            "total_beacons": int(beacon_cnt),
            "total_cqs": int(cq_cnt),
            "total_cq_beacon_frames": int(beacon_cnt) + int(cq_cnt),
            "total_broadcasts": int(bcast_cnt),
            "total_vmails": int(vmail_cnt),
            "total_alerts": int(alert_cnt),
            "qsos_by_band": by_band,
        }

    def get_map_stations(self, band: str = "", include_qsos: bool = True) -> list[dict[str, Any]]:
        """Interactive Station Map plotting heard RF stations & logged QSOs."""
        rows = self.db.query_all("SELECT * FROM cqframe WHERE locator != '' ORDER BY id DESC LIMIT 300")
        seen: set[str] = set()
        markers: list[dict[str, Any]] = []
        for r in rows:
            if band and str(r["band"]).lower() != band.lower():
                continue
            call = str(r["from_callsign"]).upper()
            if call in seen:
                continue
            coords = locator_to_latlon(str(r["locator"]))
            if not coords:
                continue
            seen.add(call)
            dist = compute_distance_and_bearing(self.config.locator, str(r["locator"]))
            markers.append(
                {
                    "callsign": call,
                    "locator": r["locator"],
                    "lat": coords[0],
                    "lon": coords[1],
                    "band": r["band"],
                    "frequency": r["frequency"],
                    "slot": int(r.get("slot") or 0),
                    "snr": int(r.get("snr") or 0),
                    "type": "Beacon" if int(r["cqframe_type_id"]) == 1 else "CQ",
                    "source": "Beacon" if int(r["cqframe_type_id"]) == 1 else "CQ",
                    "is_emcomm": bool(r.get("is_emcomm")),
                    "is_bbs": bool(r.get("is_bbs")),
                    "vmail_parking_allowed": bool(r.get("vmail_parking_allowed")),
                    "is_email_gateway": bool(r.get("is_email_gateway")),
                    "is_ai_gateway": bool(r.get("is_ai_gateway")),
                    "time": r["cqframe_time"],
                    **dist,
                }
            )
        if include_qsos:
            qso_rows = self.db.query_all(
                "SELECT * FROM qso WHERE is_ping = 0 AND locator != '' ORDER BY id DESC LIMIT 200"
            )
            for q in qso_rows:
                if band and str(q["band"]).lower() != band.lower():
                    continue
                call = str(q["callsign"]).upper()
                coords = locator_to_latlon(str(q["locator"]))
                if not coords:
                    continue
                if call in seen:
                    for m in markers:
                        if m["callsign"] == call:
                            m["worked_qso"] = True
                    continue
                seen.add(call)
                dist = compute_distance_and_bearing(self.config.locator, str(q["locator"]))
                raw_snr = str(q.get("snr_received") or q.get("snr_sent") or "0").replace("+", "").strip()
                try:
                    snr_int = int(float(raw_snr))
                except ValueError:
                    snr_int = 0
                markers.append(
                    {
                        "callsign": call,
                        "locator": q["locator"],
                        "lat": coords[0],
                        "lon": coords[1],
                        "band": q["band"],
                        "frequency": q["frequency"],
                        "slot": 0,
                        "snr": snr_int,
                        "type": "QSO",
                        "source": "QSO",
                        "worked_qso": True,
                        "is_emcomm": False,
                        "is_bbs": False,
                        "vmail_parking_allowed": False,
                        "is_email_gateway": False,
                        "is_ai_gateway": False,
                        "time": q["starttime"],
                        **dist,
                    }
                )
        return markers

    def get_map_data(
        self,
        band: str = "",
        psk_spots: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Full interactive map payload including Home QTH, heard/QSO stations, and PSKReporter VARAC spots."""
        home_coords = locator_to_latlon(self.config.locator) or (41.7147, -72.7272)
        home = {
            "callsign": self.config.full_callsign or self.config.callsign,
            "locator": self.config.locator,
            "lat": home_coords[0],
            "lon": home_coords[1],
        }
        stations = self.get_map_stations(band=band, include_qsos=True)
        my_grid4 = self.config.locator.strip().upper()[:4]
        psk_markers: list[dict[str, Any]] = []
        seen_psk: set[tuple[str, str]] = set()
        for sp in psk_spots or []:
            sp_band = str(sp.get("band") or sp.get("b") or "").lower()
            if band and sp_band != band.lower():
                continue
            sc = str(sp.get("sc") or "").upper().strip()
            rc = str(sp.get("rc") or "").upper().strip()
            sl = str(sp.get("sl") or "").upper().strip()
            rl = str(sp.get("rl") or "").upper().strip()
            # Plot the distant end of the corridor path (the station that is NOT in our home corridor grid)
            corridor_grid = str(sp.get("corridor_grid") or my_grid4).upper()[:4]
            if sl[:4] == corridor_grid and rl:
                dx_call, dx_grid, spotter = rc, rl, sc
            elif rl[:4] == corridor_grid and sl:
                dx_call, dx_grid, spotter = sc, sl, rc
            else:
                dx_call, dx_grid, spotter = sc or rc, sl or rl, rc or sc
            if not dx_call or not dx_grid:
                continue
            key = (dx_call, sp_band)
            if key in seen_psk:
                continue
            coords = locator_to_latlon(dx_grid)
            if not coords:
                continue
            seen_psk.add(key)
            dist = compute_distance_and_bearing(self.config.locator, dx_grid)
            try:
                snr_int = int(float(sp.get("rp", 0)))
            except (TypeError, ValueError):
                snr_int = 0
            ts_val = sp.get("t")
            iso_t = (
                datetime.fromtimestamp(int(ts_val), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if isinstance(ts_val, (int, float)) and ts_val > 0
                else ""
            )
            psk_markers.append(
                {
                    "callsign": dx_call,
                    "spotter": spotter,
                    "locator": dx_grid,
                    "lat": coords[0],
                    "lon": coords[1],
                    "band": sp_band,
                    "frequency": int(sp.get("f") or 0),
                    "snr": snr_int,
                    "type": "PSK",
                    "source": "PSK",
                    "corridor_grid": corridor_grid,
                    "is_home_corridor": bool(sp.get("is_home")),
                    "time": iso_t,
                    **dist,
                }
            )
        return {"home": home, "stations": stations, "psk_spots": psk_markers}

    @staticmethod
    def _format_snr_label(raw_snr: str) -> str:
        clean = str(raw_snr or "").strip()
        if not clean:
            return "+00"
        try:
            val = int(round(float(clean)))
            return f"{val:+03d}"
        except ValueError:
            return clean[:12]

    def generate_qsl_card(
        self,
        callsign: str,
        band: str = "20m",
        frequency_hz: int = 14105000,
        mode: str = "VARA HF",
        snr_sent: str = "+02",
        snr_rcvd: str = "+00",
        comments: str = "TNX FB XarAC QSO 73!",
    ) -> dict[str, Any]:
        """Generates a visual SVG QSL card saved in `/data/qsl/`."""
        safe_call = "".join(c for c in callsign.upper() if c.isalnum() or c in ("-", "_")) or "DX"
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        freq_mhz = f"{frequency_hz / 1_000_000:.4f} MHz"
        snr_s = self._format_snr_label(snr_sent)
        snr_r = self._format_snr_label(snr_rcvd)
        svg_content = f"""<svg xmlns="http://www.w3.org/2000/svg" width="640" height="400" viewBox="0 0 640 400">
  <rect width="640" height="400" fill="#0d1522" stroke="#38bdf8" stroke-width="4" rx="12"/>
  <text x="32" y="56" fill="#38bdf8" font-family="monospace" font-size="34" font-weight="bold">{html.escape(self.config.callsign)}</text>
  <text x="32" y="84" fill="#94a3b8" font-family="sans-serif" font-size="15">QTH: {html.escape(self.config.qth)} | Grid: {html.escape(self.config.locator)} | XarAC Linux Digital Console</text>
  <line x1="32" y1="104" x2="608" y2="104" stroke="#1e293b" stroke-width="2"/>
  <text x="32" y="148" fill="#f8fafc" font-family="monospace" font-size="24">CONFIRMING 2-WAY QSO WITH: <tspan fill="#22c55e">{html.escape(callsign.upper())}</tspan></text>
  <text x="32" y="195" fill="#e2e8f0" font-family="monospace" font-size="18">DATE/TIME : {html.escape(now_str)}</text>
  <text x="32" y="228" fill="#e2e8f0" font-family="monospace" font-size="18">BAND/FREQ : {html.escape(band)} ({html.escape(freq_mhz)})</text>
  <text x="32" y="261" fill="#e2e8f0" font-family="monospace" font-size="18">MODE      : {html.escape(mode)}   |   SNR SENT: {html.escape(snr_s)} dB   |   RCVD: {html.escape(snr_r)} dB</text>
  <text x="32" y="305" fill="#cbd5e1" font-family="sans-serif" font-size="16">RIG: {html.escape(self.config.rig)} ({html.escape(self.config.power)}) | ANT: {html.escape(self.config.antenna)}</text>
  <text x="32" y="345" fill="#facc15" font-family="sans-serif" font-size="16">{html.escape(comments)}</text>
</svg>"""
        fname = f"QSL_{safe_call}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.svg"
        fpath = os.path.join(self.qsl_dir, fname)
        svg_bytes = svg_content.encode("utf-8")
        gz_bytes = gzip.compress(svg_bytes, compresslevel=6)
        os.makedirs(self.qsl_dir, exist_ok=True)
        with open(fpath, "wb") as f:
            f.write(svg_bytes)
        if self.object_store is not None and self.object_store.is_enabled:
            self.object_store.put_file("qsl", fname, svg_bytes, content_type="image/svg+xml")
        return {
            "filename": fname,
            "path": fpath,
            "saved_path": fpath,
            "callsign": callsign.upper(),
            "svg": svg_content,
            "svg_size_bytes": len(svg_bytes),
            "gzip_size_bytes": len(gz_bytes),
        }

    def get_qsl_file_path(self, filename: str) -> tuple[str, str] | None:
        """Returns `(safe_filename, real_path)` confined strictly within `self.qsl_dir`, hydrating from S3 if needed."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        safe = sanitize_filename(filename)
        root = os.path.realpath(self.qsl_dir)
        os.makedirs(root, exist_ok=True)
        dest = os.path.realpath(os.path.join(root, safe))
        if os.path.commonpath([root, dest]) != root or dest == root:
            return None
        if not os.path.isfile(dest):
            if self.object_store is not None and self.object_store.is_enabled:
                if not self.object_store.hydrate_to_local("qsl", safe, dest):
                    return None
            else:
                return None
        return safe, dest

    def list_qsl_cards(self, limit: int = 30, max_scan: int = 2000) -> list[dict[str, Any]]:
        """Lists recently generated QSL cards from S3 + `self.qsl_dir` (newest first, bounded scan)."""
        os.makedirs(self.qsl_dir, exist_ok=True)
        safe_limit = max(1, min(int(limit or 30), 200))
        scan_cap = max(safe_limit, min(int(max_scan or 2000), 10000))
        by_name: dict[str, tuple[float, str, int]] = {}
        if self.object_store is not None and self.object_store.is_enabled:
            for obj in self.object_store.list_files("qsl"):
                name = str(obj["filename"])
                by_name[name] = (float(obj.get("mtime") or 0.0), name, int(obj.get("size") or 0))
        scanned = 0
        try:
            with os.scandir(self.qsl_dir) as it:
                for entry in it:
                    if scanned >= scan_cap:
                        break
                    if entry.name.startswith("."):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    scanned += 1
                    existing = by_name.get(entry.name)
                    if existing is None or st.st_mtime > existing[0]:
                        by_name[entry.name] = (st.st_mtime, entry.name, st.st_size)
        except OSError:
            if not by_name:
                return []
        top_items = heapq.nlargest(safe_limit, by_name.values(), key=lambda row: (row[0], row[1]))
        return [
            {
                "filename": name,
                "size": size,
                "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            }
            for mtime, name, size in top_items
        ]
