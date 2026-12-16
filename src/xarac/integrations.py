"""External integrations: ADIF export, Grid Buster (Wavelog QSO + PSKReporter), Postfix SMTP Email Gateway, AI Gateway (Ollama/OpenAI), GPS NMEA & Translation."""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
import logging
import re
import smtplib
from typing import Any
import uuid

import httpx

from xarac.analytics_qsl import latlon_to_locator6
from xarac.config import DEFAULT_AI_MODEL_NAME, StationConfig
from xarac.db import XaracDatabase

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", flags=re.IGNORECASE | re.DOTALL)


def format_adif_record(qso: dict[str, Any]) -> str:
    """Formats a single QSO dictionary as a standard Amateur Radio ADIF 3.1.4 record."""

    def tag(name: str, val: Any) -> str:
        s = str(val or "").strip()
        return f"<{name}:{len(s)}>{s}" if s else ""

    call = qso.get("callsign", "")
    band = qso.get("band", "20m")
    submode = "VARA FM" if str(band).lower() in ("2m", "70cm") else "VARA HF"
    freq_mhz = f"{int(qso.get('frequency', 14105000)) / 1_000_000:.6f}"
    start_iso = str(qso.get("starttime", "2026-11-12T00:00:00Z"))
    qso_date = start_iso[:10].replace("-", "")
    time_on = start_iso[11:19].replace(":", "") if len(start_iso) >= 19 else "000000"
    fields = [
        tag("CALL", call),
        tag("BAND", band),
        tag("FREQ", freq_mhz),
        tag("MODE", "DYNAMIC"),
        tag("SUBMODE", submode),
        tag("QSO_DATE", qso_date),
        tag("TIME_ON", time_on),
        tag("RST_SENT", qso.get("snr_sent", "+00")),
        tag("RST_RCVD", qso.get("snr_received", "+00")),
        tag("NAME", qso.get("name", "")),
        tag("QTH", qso.get("qth", "")),
        tag("GRIDSQUARE", qso.get("locator", "")),
        tag("COMMENT", qso.get("comments", "")),
        tag("STATION_CALLSIGN", qso.get("my_callsign", "")),
    ]
    return "".join(f for f in fields if f) + "<eor>\n"


def sanitize_ai_reply(raw_text: str, max_chars: int = 380) -> str:
    """Strips `<think>` reasoning traces & markdown and bounds text for narrowband HF VARA."""
    text = _THINK_BLOCK_RE.sub("", str(raw_text or ""))
    text = _UNCLOSED_THINK_RE.sub("", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\s+", " ", text).strip()
    # Keep printable ASCII / safe UTF-8 without control chars
    text = "".join(ch for ch in text if ch >= " ")
    cap = max(80, int(max_chars))
    if len(text) > cap:
        clipped = text[: cap - 3].rsplit(" ", 1)[0].strip() or text[: cap - 3]
        text = clipped + "..."
    return text


class ExternalIntegrations:
    """Handles ADIF export, Grid Buster Wavelog & PSKReporter, Postfix SMTP Email Gateway, AI Gateway, GPS & Translate."""

    def __init__(self, config: StationConfig, db: XaracDatabase) -> None:
        self.config = config
        self.db = db
        self.interlock_owner_id: str = f"xarac-{uuid.uuid4().hex[:12]}"
        self.grid_buster_logs: list[dict[str, Any]] = []
        self.emails_sent: list[dict[str, Any]] = []
        self.ai_queries: list[dict[str, Any]] = []

    def export_all_adif(self) -> str:
        header = "XarAC ADIF Export\n<ADIF_VER:5>3.1.4<PROGRAMID:5>XarAC<eoh>\n"
        rows = self.db.query_all("SELECT * FROM qso WHERE is_ping = 0 ORDER BY id DESC")
        return header + "".join(format_adif_record(r) for r in rows)

    # --- Grid Buster -> Wavelog QSO Logging ---
    async def push_qso_to_grid_buster(self, qso: dict[str, Any]) -> dict[str, Any]:
        """Forwards a completed QSO to Grid Buster `POST /api/qso` for Wavelog logging."""
        if not self.config.grid_buster_log_enabled:
            return {"pushed": False, "status_code": None, "error": "Grid Buster logging disabled"}
        base_url = (self.config.grid_buster_url or "").strip().rstrip("/")
        if not base_url:
            return {"pushed": False, "status_code": None, "error": "Grid Buster URL not configured"}
        if int(qso.get("is_ping") or 0) == 1:
            return {"pushed": False, "status_code": None, "error": "Skipped ping QSO"}

        dx_call = str(qso.get("callsign") or "").strip().upper()
        if not dx_call:
            return {"pushed": False, "status_code": None, "error": "Missing dx_call"}

        band = str(qso.get("band") or "20m").strip().lower()
        submode = "VARA FM" if band in ("2m", "70cm") else "VARA HF"
        base_comment = str(qso.get("comments") or "").strip()
        comments = base_comment if base_comment else f"{submode} QSO via XarAC"
        payload = {
            "port": int(self.config.grid_buster_radio_port or 2238),
            "radio_id": self.config.rig or f"Port {self.config.grid_buster_radio_port}",
            "dx_call": dx_call,
            "dx_grid": str(qso.get("locator") or "").strip().upper(),
            "my_call": str(qso.get("my_callsign") or self.config.callsign).split("/")[0].split("-")[0].strip().upper(),
            "my_grid": str(self.config.locator or "").strip().upper(),
            "mode": "DYNAMIC",
            "submode": submode,
            "freq": int(qso.get("frequency") or 14105000),
            "band": band,
            "rpt_sent": str(qso.get("snr_sent") or "+00").strip(),
            "rpt_rcvd": str(qso.get("snr_received") or "+00").strip(),
            "comments": comments,
            "timestamp": str(qso.get("starttime") or ""),
        }
        url = f"{base_url}/api/qso"
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                verify=self.config.grid_buster_verify_ssl,
            ) as client:
                resp = await client.post(url, json=payload)
            pushed = 200 <= resp.status_code < 300
            err = "" if pushed else f"HTTP {resp.status_code}: {resp.text[:160]}"
            rec = {"pushed": pushed, "status_code": resp.status_code, "error": err, "payload": payload}
            if not pushed:
                logger.warning("Grid Buster Wavelog push failed (%s): %s", url, err)
            else:
                logger.info("Grid Buster Wavelog push OK: %s -> %s (%s %s)", payload["my_call"], dx_call, band, submode)
        except Exception as exc:
            rec = {"pushed": False, "status_code": None, "error": str(exc), "payload": payload}
            logger.warning("Grid Buster Wavelog push error (%s): %s", url, exc)
        self.grid_buster_logs.append(rec)
        return rec

    # --- Grid Buster PSKReporter VARAC Corridor Spots ---
    async def fetch_grid_buster_varac_spots(self) -> dict[str, Any]:
        """Fetches live VARAC corridor PSKReporter spots & band summaries from Grid Buster."""
        base_url = (self.config.grid_buster_url or "").strip().rstrip("/")
        if not base_url:
            return {"ok": False, "my_grid": self.config.locator[:4].upper(), "summary": {}, "spots": [], "error": "Grid Buster URL unset"}
        url = f"{base_url}/api/psk/spots-from-grid"
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                verify=self.config.grid_buster_verify_ssl,
            ) as client:
                resp = await client.get(url, params={"mode": "VARAC"})
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "my_grid": self.config.locator[:4].upper(),
                    "summary": {},
                    "spots": [],
                    "error": f"HTTP {resp.status_code}",
                }
            data = resp.json()
            if not isinstance(data, dict):
                return {"ok": False, "my_grid": self.config.locator[:4].upper(), "summary": {}, "spots": [], "error": "Invalid JSON"}
            return {
                "ok": bool(data.get("ok", True)),
                "my_grid": str(data.get("my_grid") or self.config.locator[:4].upper()),
                "summary": data.get("summary") or {},
                "spots": data.get("spots") or [],
                "error": "",
            }
        except Exception as exc:
            logger.debug("Grid Buster VARAC PSKReporter poll unavailable (%s): %s", url, exc)
            return {
                "ok": False,
                "my_grid": self.config.locator[:4].upper(),
                "summary": {},
                "spots": [],
                "error": str(exc),
            }

    async def fetch_grid_buster_callsign_spots(self, callsign: str, minutes: int = 120) -> dict[str, Any]:
        """Fetches recent PSKReporter spots mentioning `callsign` from Grid Buster `/api/psk/spots`."""
        clean_call = str(callsign or "").strip().upper()
        base_call = clean_call.split("/")[0].split("-")[0].strip()
        if not base_call:
            return {"ok": False, "callsign": "", "spots": [], "error": "Callsign required"}
        base_url = (self.config.grid_buster_url or "").strip().rstrip("/")
        if not base_url:
            return {"ok": False, "callsign": base_call, "spots": [], "error": "Grid Buster URL unset"}

        window_min = max(5, min(1440, int(minutes)))
        url = f"{base_url}/api/psk/spots"
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                verify=self.config.grid_buster_verify_ssl,
            ) as client:
                resp = await client.get(
                    url,
                    params={"search": base_call, "minutes": window_min, "limit": 100},
                )
            if resp.status_code != 200:
                return {"ok": False, "callsign": base_call, "spots": [], "error": f"HTTP {resp.status_code}"}
            data = resp.json()
            raw_spots = data.get("spots", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            matched: list[dict[str, Any]] = []
            for sp in raw_spots:
                if not isinstance(sp, dict):
                    continue
                sender = str(sp.get("sc") or sp.get("sender") or sp.get("senderCallsign") or "").strip().upper()
                receiver = str(sp.get("rc") or sp.get("receiver") or sp.get("receiverCallsign") or "").strip().upper()
                sender_base = sender.split("/")[0].split("-")[0].strip()
                receiver_base = receiver.split("/")[0].split("-")[0].strip()
                if sender_base != base_call and receiver_base != base_call:
                    continue
                mode = str(sp.get("md") or sp.get("mode") or "").strip().upper()
                band = str(sp.get("b") or sp.get("band") or "").strip().lower()
                freq_raw = sp.get("f") or sp.get("frequency") or 0
                try:
                    freq_hz = int(float(freq_raw))
                except (TypeError, ValueError):
                    freq_hz = 0
                snr_raw = sp.get("rp") if sp.get("rp") is not None else sp.get("snr", 0)
                try:
                    snr_db = int(float(snr_raw))
                except (TypeError, ValueError):
                    snr_db = 0
                ts_raw = sp.get("t") or sp.get("timestamp") or 0
                try:
                    spot_ts = float(ts_raw)
                except (TypeError, ValueError):
                    spot_ts = 0.0
                matched.append(
                    {
                        "sender": sender,
                        "receiver": receiver,
                        "role": "tx" if sender_base == base_call else "rx",
                        "mode": mode,
                        "is_varac": "VARA" in mode,
                        "band": band,
                        "frequency_hz": freq_hz,
                        "snr": snr_db,
                        "timestamp": spot_ts,
                        "sender_grid": str(sp.get("sl") or sp.get("senderLocator") or "").strip().upper(),
                        "receiver_grid": str(sp.get("rl") or sp.get("receiverLocator") or "").strip().upper(),
                    }
                )
            return {"ok": True, "callsign": base_call, "spots": matched, "error": ""}
        except Exception as exc:
            logger.debug("Grid Buster callsign PSKReporter lookup unavailable (%s): %s", url, exc)
            return {"ok": False, "callsign": base_call, "spots": [], "error": str(exc)}

    async def evaluate_voacap_paths(
        self,
        *,
        tx_lat: float,
        tx_lon: float,
        paths: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Evaluates point-to-point HF propagation via Grid Buster `POST /api/voacap/api/paths`."""
        base_url = (self.config.grid_buster_url or "").strip().rstrip("/")
        if not base_url:
            return {"ok": False, "solar_ssn": 0, "results": {}, "error": "Grid Buster URL unset"}
        if not paths:
            return {"ok": True, "solar_ssn": 0, "results": {}, "error": ""}
        capped_paths = [
            {
                "id": str(p["id"])[:128],
                "lat": float(p["lat"]),
                "lon": float(p["lon"]),
                "freq_mhz": float(p["freq_mhz"]),
            }
            for p in paths[:300]
            if p.get("id") and p.get("lat") is not None and p.get("lon") is not None and float(p.get("freq_mhz") or 0) > 0.1
        ]
        if not capped_paths:
            return {"ok": True, "solar_ssn": 0, "results": {}, "error": ""}
        candidate_urls = [
            f"{base_url}/api/voacap/api/paths",
            f"{base_url}/api/voacap/paths",
        ]
        payload = {"tx_lat": float(tx_lat), "tx_lon": float(tx_lon), "paths": capped_paths}
        last_url = candidate_urls[0]
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                verify=self.config.grid_buster_verify_ssl,
            ) as client:
                resp = None
                for url in candidate_urls:
                    last_url = url
                    resp = await client.post(url, json=payload)
                    if resp.status_code != 404:
                        break
            if resp is None or resp.status_code != 200:
                code = resp.status_code if resp is not None else 0
                return {"ok": False, "solar_ssn": 0, "results": {}, "error": f"HTTP {code}"}
            data = resp.json()
            if not isinstance(data, dict):
                return {"ok": False, "solar_ssn": 0, "results": {}, "error": "Invalid JSON"}
            return {
                "ok": True,
                "solar_ssn": float(data.get("solar_ssn") or 0.0),
                "solar_flux_f107": float(data.get("solar_flux_f107") or 0.0),
                "utc_time": str(data.get("utc_time") or ""),
                "results": data.get("results") if isinstance(data.get("results"), dict) else {},
                "error": "",
            }
        except Exception as exc:
            logger.debug("Grid Buster VOACAP path lookup unavailable (%s): %s", last_url, exc)
            return {"ok": False, "solar_ssn": 0, "results": {}, "error": str(exc)}

    # --- Grid Buster Bidirectional Multi-Radio TX Interlock ---
    MIN_INTERLOCK_LEASE_TTL_SEC: int = 15
    MAX_INTERLOCK_LEASE_TTL_SEC: int = 300
    DEFAULT_INTERLOCK_LEASE_TTL_SEC: int = 60

    def _interlock_config_snapshot(self, *, ttl_override: int | None = None, port_override: int | None = None) -> dict[str, Any]:
        """Captures an atomic snapshot of Grid Buster interlock config fields for a single operation."""
        cfg = self.config
        base_url = (getattr(cfg, "grid_buster_url", "") or "").strip().rstrip("/")
        raw_port = getattr(cfg, "grid_buster_radio_port", 2238) if port_override is None else port_override
        try:
            port = int(raw_port or 2238)
        except (TypeError, ValueError):
            port = 2238
        rig = str(getattr(cfg, "rig", "") or f"port-{port}").strip()
        source = f"xarac-{rig}"[:64]
        raw_ttl = getattr(cfg, "grid_buster_interlock_lease_ttl_sec", self.DEFAULT_INTERLOCK_LEASE_TTL_SEC) if ttl_override is None else ttl_override
        try:
            ttl_val = int(raw_ttl or self.DEFAULT_INTERLOCK_LEASE_TTL_SEC)
        except (TypeError, ValueError):
            ttl_val = self.DEFAULT_INTERLOCK_LEASE_TTL_SEC
        ttl_sec = max(self.MIN_INTERLOCK_LEASE_TTL_SEC, min(self.MAX_INTERLOCK_LEASE_TTL_SEC, ttl_val))
        return {
            "base_url": base_url,
            "port": port,
            "source": source,
            "ttl_sec": ttl_sec,
            "verify_ssl": bool(getattr(cfg, "grid_buster_verify_ssl", False)),
            "fail_closed": bool(getattr(cfg, "grid_buster_interlock_fail_closed", False)),
        }

    def _interlock_port(self) -> int:
        return int(self._interlock_config_snapshot()["port"])

    def _interlock_source(self) -> str:
        return str(self._interlock_config_snapshot()["source"])

    def _interlock_ttl_sec(self, ttl_sec: int | None = None) -> int:
        return int(self._interlock_config_snapshot(ttl_override=ttl_sec)["ttl_sec"])

    @staticmethod
    def _evaluate_legacy_interlock_status(data: dict[str, Any], my_port: int) -> dict[str, Any]:
        """Evaluates older Grid Buster `/api/interlock/status` payloads when `/can-transmit` or `/lease` returns 404."""
        if data.get("winlink_active") and data.get("winlink_port") != my_port:
            p = data.get("winlink_port")
            call = data.get("winlink_call") or ""
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": p,
                "blocking_protocol": "winlink",
                "reason": f"Active Winlink session{f' with {call}' if call else ''} on Radio {p}",
                "action_taken": "BLOCKED",
            }
        if data.get("sstv_active") and data.get("sstv_port") != my_port:
            p = data.get("sstv_port")
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": p,
                "blocking_protocol": "sstv",
                "reason": f"Active SSTV transmission on Radio {p}",
                "action_taken": "BLOCKED",
            }
        if data.get("cw_active") and data.get("cw_port") != my_port:
            p = data.get("cw_port")
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": p,
                "blocking_protocol": "cw",
                "reason": f"Active CW transmission on Radio {p}",
                "action_taken": "BLOCKED",
            }
        if data.get("external_active") and data.get("external_port") != my_port:
            p = data.get("external_port")
            proto = str(data.get("external_protocol") or "external").upper()
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": p,
                "blocking_protocol": proto.lower(),
                "reason": f"Active {proto} session on Radio {p}",
                "action_taken": "BLOCKED",
            }
        if data.get("ft8_qso_active") and data.get("ft8_qso_port") != my_port:
            p = data.get("ft8_qso_port")
            call = data.get("ft8_qso_call") or ""
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": p,
                "blocking_protocol": "ft8",
                "reason": f"Active FT8 QSO{f' with {call}' if call else ''} on Radio {p}",
                "action_taken": "BLOCKED",
            }
        js8_ports = [p for p in (data.get("js8_qso_ports") or []) if p != my_port]
        if js8_ports:
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": js8_ports[0],
                "blocking_protocol": "js8call",
                "reason": f"Active JS8Call QSO on Radio {js8_ports[0]}",
                "action_taken": "BLOCKED",
            }
        fldigi_ports = [p for p in (data.get("fldigi_qso_ports") or []) if p != my_port]
        if fldigi_ports:
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": fldigi_ports[0],
                "blocking_protocol": "fldigi",
                "reason": f"Active FLDIGI QSO on Radio {fldigi_ports[0]}",
                "action_taken": "BLOCKED",
            }
        tx_ports = [p for p in (data.get("transmitting_ports") or []) if p != my_port]
        if tx_ports:
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": tx_ports[0],
                "blocking_protocol": "tx",
                "reason": f"Radio {tx_ports[0]} is actively transmitting",
                "action_taken": "BLOCKED",
            }
        global_lock = data.get("global_tx_lock")
        if global_lock is not None and int(global_lock) != my_port:
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": int(global_lock),
                "blocking_protocol": "lock",
                "reason": f"Radio {global_lock} holds the Global TX Lock",
                "action_taken": "BLOCKED",
            }
        if data.get("any_local_tx_now"):
            return {
                "allowed": False,
                "blocked": True,
                "blocking_port": None,
                "blocking_protocol": "tx",
                "reason": "Another shack radio is currently transmitting",
                "action_taken": "BLOCKED",
            }
        return {
            "allowed": True,
            "blocked": False,
            "blocking_port": None,
            "blocking_protocol": None,
            "reason": "",
            "action_taken": "ALLOWED",
        }

    def _unreachable_interlock_result(self, err: str, *, fail_closed: bool | None = None) -> dict[str, Any]:
        is_fail_closed = (
            bool(self.config.grid_buster_interlock_fail_closed)
            if fail_closed is None
            else bool(fail_closed)
        )
        if is_fail_closed:
            reason = f"Grid Buster TX interlock unreachable (fail-closed): {err}"
        else:
            reason = f"Grid Buster TX interlock unreachable — operating fail-open ({err})"
        return {
            "ok": False,
            "reachable": False,
            "acquired": False,
            "allowed": not is_fail_closed,
            "blocked": is_fail_closed,
            "fail_open_active": not is_fail_closed,
            "blocking_port": None,
            "blocking_protocol": None,
            "action_taken": "BLOCKED_UNREACHABLE" if is_fail_closed else "FAIL_OPEN",
            "reason": reason,
            "error": err,
            "legacy_fallback": False,
        }

    async def fetch_grid_buster_interlock_status(self, *, operator_initiated: bool = False) -> dict[str, Any]:
        """Read-only TX clearance check against Grid Buster `/api/interlock/can-transmit` (with `/status` fallback)."""
        snap = self._interlock_config_snapshot()
        base_url = snap["base_url"]
        port = snap["port"]
        fail_closed = snap["fail_closed"]
        if not base_url:
            return self._unreachable_interlock_result("Grid Buster URL not configured", fail_closed=fail_closed)
        can_tx_url = f"{base_url}/api/interlock/can-transmit"
        status_url = f"{base_url}/api/interlock/status"
        try:
            async with httpx.AsyncClient(
                timeout=2.5,
                verify=snap["verify_ssl"],
            ) as client:
                resp = await client.get(
                    can_tx_url,
                    params={
                        "port": port,
                        "protocol": "xarac",
                        "operatorInitiated": "true" if operator_initiated else "false",
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if not isinstance(data, dict):
                        return self._unreachable_interlock_result(
                            "Invalid JSON from /api/interlock/can-transmit",
                            fail_closed=fail_closed,
                        )
                    allowed = bool(data.get("allowed", data.get("canTransmit", True)))
                    reason = str(data.get("reason") or data.get("blockingReason") or "")
                    return {
                        "ok": True,
                        "reachable": True,
                        "acquired": False,
                        "allowed": allowed,
                        "blocked": not allowed,
                        "fail_open_active": False,
                        "port": port,
                        "blocking_port": data.get("blockingPort"),
                        "blocking_protocol": data.get("blockingProtocol"),
                        "action_taken": str(data.get("actionTaken") or ("ALLOWED" if allowed else "BLOCKED")),
                        "reason": reason,
                        "error": "",
                        "legacy_fallback": False,
                    }
                if resp.status_code == 404:
                    # Graceful fallback for older Grid Buster Gateways without /can-transmit
                    legacy_resp = await client.get(status_url, params={"excludePort": port})
                    if legacy_resp.status_code != 200:
                        return self._unreachable_interlock_result(
                            f"HTTP {legacy_resp.status_code}",
                            fail_closed=fail_closed,
                        )
                    legacy_data = legacy_resp.json()
                    if not isinstance(legacy_data, dict):
                        return self._unreachable_interlock_result(
                            "Invalid JSON from /api/interlock/status",
                            fail_closed=fail_closed,
                        )
                    eval_res = self._evaluate_legacy_interlock_status(legacy_data, port)
                    return {
                        "ok": True,
                        "reachable": True,
                        "acquired": False,
                        "fail_open_active": False,
                        "port": port,
                        "error": "",
                        "legacy_fallback": True,
                        **eval_res,
                    }
                return self._unreachable_interlock_result(f"HTTP {resp.status_code}", fail_closed=fail_closed)
        except Exception as exc:
            logger.warning("Grid Buster TX interlock probe failed (%s): %s", can_tx_url, exc)
            return self._unreachable_interlock_result(str(exc), fail_closed=fail_closed)

    async def acquire_grid_buster_tx_lease(
        self,
        *,
        callsign: str = "",
        operator_initiated: bool = False,
        transmitting: bool = True,
        ttl_sec: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Acquires or refreshes a TTL-bounded external TX/QSO interlock lease in Grid Buster."""
        snap = self._interlock_config_snapshot(ttl_override=ttl_sec)
        base_url = snap["base_url"]
        port = snap["port"]
        resolved_ttl = snap["ttl_sec"]
        fail_closed = snap["fail_closed"]
        if not base_url:
            return self._unreachable_interlock_result("Grid Buster URL not configured", fail_closed=fail_closed)
        url = f"{base_url}/api/interlock/lease"
        payload = {
            "port": port,
            "protocol": "xarac",
            "source": snap["source"],
            "callsign": str(callsign or "").strip().upper()[:24],
            "owner_id": self.interlock_owner_id,
            "ttl_sec": resolved_ttl,
            "transmitting": bool(transmitting),
            "operator_initiated": bool(operator_initiated),
            "force": bool(force),
        }
        try:
            async with httpx.AsyncClient(
                timeout=2.5,
                verify=snap["verify_ssl"],
            ) as client:
                resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                return {
                    "ok": True,
                    "reachable": True,
                    "acquired": True,
                    "allowed": True,
                    "blocked": False,
                    "fail_open_active": False,
                    "port": port,
                    "ttl_sec": int(data.get("ttl_sec") or resolved_ttl) if isinstance(data, dict) else resolved_ttl,
                    "preempted_port": data.get("preempted_port") if isinstance(data, dict) else None,
                    "blocking_port": None,
                    "blocking_protocol": None,
                    "action_taken": "PREEMPT_FT8" if (isinstance(data, dict) and data.get("preempted_port")) else "ALLOWED",
                    "reason": "",
                    "error": "",
                    "legacy_fallback": False,
                }
            if resp.status_code == 409:
                data = {}
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        data = parsed
                except Exception:
                    data = {}
                reason = str(data.get("reason") or "Blocked by Grid Buster multi-radio TX interlock")
                return {
                    "ok": False,
                    "reachable": True,
                    "acquired": False,
                    "allowed": False,
                    "blocked": True,
                    "fail_open_active": False,
                    "port": port,
                    "ttl_sec": resolved_ttl,
                    "preempted_port": None,
                    "blocking_port": data.get("blockingPort"),
                    "blocking_protocol": data.get("blockingProtocol"),
                    "action_taken": "BLOCKED",
                    "reason": reason,
                    "error": reason,
                    "legacy_fallback": False,
                }
            if resp.status_code == 404:
                # Older Grid Buster Gateway without /api/interlock/lease: fall back to read-only check
                return await self.fetch_grid_buster_interlock_status(operator_initiated=operator_initiated)
            return self._unreachable_interlock_result(f"HTTP {resp.status_code}", fail_closed=fail_closed)
        except Exception as exc:
            logger.warning("Grid Buster TX interlock lease request failed (%s): %s", url, exc)
            return self._unreachable_interlock_result(str(exc), fail_closed=fail_closed)

    async def release_grid_buster_tx_lease(
        self,
        *,
        port: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Releases XarAC's external TX interlock lease in Grid Buster (best-effort)."""
        snap = self._interlock_config_snapshot(port_override=port)
        base_url = snap["base_url"]
        target_port = snap["port"]
        if not base_url:
            return {"ok": False, "released": False, "error": "Grid Buster URL not configured"}
        url = f"{base_url}/api/interlock/lease/{target_port}"
        params: dict[str, str] = {"owner_id": self.interlock_owner_id}
        if force:
            params["force"] = "true"
        try:
            async with httpx.AsyncClient(
                timeout=2.5,
                verify=snap["verify_ssl"],
            ) as client:
                resp = await client.delete(url, params=params)
            ok = 200 <= resp.status_code < 300 or resp.status_code == 404
            return {"ok": ok, "released": ok, "port": target_port, "status_code": resp.status_code, "error": "" if ok else f"HTTP {resp.status_code}"}
        except Exception as exc:
            logger.debug("Grid Buster TX interlock lease release failed (%s): %s", url, exc)
            return {"ok": False, "released": False, "port": target_port, "status_code": None, "error": str(exc)}

    # --- Postfix SMTP VMail Email Gateway ---
    def _send_smtp_sync(self, msg: EmailMessage, host: str, port: int, use_tls: bool) -> None:
        with smtplib.SMTP(host, port, timeout=10.0) as server:
            server.ehlo()
            if use_tls:
                server.starttls()
                server.ehlo()
            server.send_message(msg)

    def _test_smtp_sync(self, host: str, port: int, use_tls: bool) -> str:
        with smtplib.SMTP(host, port, timeout=6.0) as server:
            code, banner = server.ehlo()
            if use_tls:
                server.starttls()
                code, banner = server.ehlo()
            server.noop()
            banner_txt = banner.decode("utf-8", errors="replace").splitlines()[0] if isinstance(banner, bytes) else str(banner)
            return f"{code} {banner_txt}".strip()

    async def send_vmail_email(
        self,
        *,
        from_callsign: str,
        recipient_email: str,
        subject: str,
        body: str,
        is_raw_email: bool = False,
        reply_to_email: str | None = None,
    ) -> dict[str, Any]:
        """Relays an RF VMail to Internet email through the configured Postfix SMTP relay."""
        host = (self.config.smtp_host or "").strip()
        port = int(self.config.smtp_port or 25)
        recipient = str(recipient_email or "").strip()
        if not self.config.email_gateway_enabled:
            return {"sent": False, "recipient": recipient, "host": host, "error": "Email gateway disabled"}
        if not host:
            return {"sent": False, "recipient": recipient, "host": host, "error": "SMTP host not configured"}
        recipients = [addr.strip() for addr in re.split(r"[,;]+", recipient) if addr.strip()]
        if not recipients or any(not _EMAIL_RE.match(addr) for addr in recipients):
            return {"sent": False, "recipient": recipient, "host": host, "error": f"Invalid recipient email: {recipient!r}"}

        sender_addr = (self.config.smtp_from or self.config.email or "").strip()
        if not _EMAIL_RE.match(sender_addr):
            safe_local = re.sub(r"[^a-z0-9._+-]", "", (self.config.callsign or "").lower()).strip(".") or "xarac"
            sender_addr = f"{safe_local}@xarac.local"
        if not _EMAIL_RE.match(sender_addr):
            return {"sent": False, "recipient": recipient, "host": host, "error": f"Invalid sender email: {sender_addr!r}"}

        clean_call = str(from_callsign or "UNKNOWN").strip().upper()
        clean_subj = str(subject or "(No Subject)").replace("\r", " ").replace("\n", " ").strip()
        msg = EmailMessage()
        msg["From"] = f"{self.config.callsign.upper()} XarAC Gateway <{sender_addr}>"
        msg["To"] = ", ".join(recipients)
        clean_reply_to = str(reply_to_email or "").strip()
        if clean_reply_to and _EMAIL_RE.match(clean_reply_to):
            msg["Reply-To"] = clean_reply_to
        msg["Subject"] = clean_subj if is_raw_email else f"[XarAC VMail from {clean_call}] {clean_subj}"
        msg["X-XarAC-From-Callsign"] = clean_call
        msg["X-XarAC-Gateway"] = self.config.callsign.upper()
        footer = (
            ""
            if is_raw_email
            else f"\n\n---\nRelayed over HF radio via {self.config.callsign.upper()} XarAC Email Gateway (Grid {self.config.locator}).\n"
        )
        msg.set_content(f"{body}{footer}")

        try:
            await asyncio.to_thread(self._send_smtp_sync, msg, host, port, self.config.smtp_use_tls)
            rec = {"sent": True, "recipient": recipient, "host": f"{host}:{port}", "subject": msg["Subject"], "error": ""}
            logger.info("SMTP Email Gateway delivered VMail from %s to %s via %s:%d", clean_call, recipient, host, port)
        except Exception as exc:
            rec = {"sent": False, "recipient": recipient, "host": f"{host}:{port}", "subject": msg["Subject"], "error": str(exc)}
            logger.warning("SMTP Email Gateway failed (%s:%d -> %s): %s", host, port, recipient, exc)
        self.emails_sent.append(rec)
        return rec

    async def test_smtp_relay(self) -> dict[str, Any]:
        """Tests Postfix SMTP relay reachability with EHLO + NOOP (sends no mail)."""
        host = (self.config.smtp_host or "").strip()
        port = int(self.config.smtp_port or 25)
        if not host:
            return {"ok": False, "host": "", "port": port, "banner": "", "error": "SMTP host not configured"}
        try:
            banner = await asyncio.to_thread(self._test_smtp_sync, host, port, self.config.smtp_use_tls)
            return {"ok": True, "host": host, "port": port, "banner": banner, "error": ""}
        except Exception as exc:
            return {"ok": False, "host": host, "port": port, "banner": "", "error": str(exc)}

    # --- AI Chat Gateway (`AI:` / `<ACIE>`) via ai-gateway OpenAI `/v1/chat/completions` ---
    async def query_ai_gateway(self, prompt: str, from_callsign: str = "", force: bool = False) -> dict[str, Any]:
        """Queries the configured Ollama/OpenAI ai-gateway (default `qwen3.5:0.8b`)."""
        if not force and not self.config.ai_gateway_enabled:
            return {"ok": False, "reply": "", "wire_error": "<AIJ>", "model": self.config.ai_model_name, "error": "AI gateway disabled"}

        clean_q = str(prompt or "").strip()
        if clean_q.upper().startswith("AI:"):
            clean_q = clean_q[3:].strip()
        if not clean_q:
            return {"ok": False, "reply": "", "wire_error": "<AIE>", "model": self.config.ai_model_name, "error": "Empty AI prompt"}

        base_url = (self.config.ai_gateway_url or "").strip().rstrip("/")
        if not base_url:
            return {"ok": False, "reply": "", "wire_error": "<AIE>", "model": self.config.ai_model_name, "error": "AI gateway URL not configured"}

        model = (self.config.ai_model_name or DEFAULT_AI_MODEL_NAME).strip() or DEFAULT_AI_MODEL_NAME
        max_chars = max(80, int(self.config.ai_max_response_chars or 380))
        system_prompt = (
            f"You are an amateur radio HF XarAC AI assistant hosted by station {self.config.callsign.upper()} "
            f"({self.config.qth}, Grid {self.config.locator}). "
            f"Answer concisely in plain text with no markdown or bullet lists, strictly under {max_chars} characters, "
            "suitable for slow low-bandwidth HF VARA radio transmission."
        )
        user_msg = f"Operator {from_callsign.upper()} asks: {clean_q}" if from_callsign else clean_q
        url = f"{base_url}/v1/chat/completions"
        req_body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ],
            "reasoning_effort": "none",
            "max_tokens": 1024,
            "temperature": 0.4,
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=45.0, verify=self.config.ai_gateway_verify_ssl) as client:
                resp = await client.post(url, json=req_body)
            if resp.status_code != 200:
                err = f"HTTP {resp.status_code}: {resp.text[:160]}"
                logger.warning("AI Gateway error (%s, model=%s): %s", url, model, err)
                return {"ok": False, "reply": "", "wire_error": "<AIE>", "model": model, "error": err}
            data = resp.json()
            choices = data.get("choices") or []
            raw_content = ""
            if choices and isinstance(choices[0], dict):
                raw_content = str((choices[0].get("message") or {}).get("content") or "")
            reply = sanitize_ai_reply(raw_content, max_chars=max_chars)
            if not reply:
                return {"ok": False, "reply": "", "wire_error": "<AIE>", "model": model, "error": "Empty model completion"}
            rec = {"ok": True, "reply": reply, "wire_error": "", "model": model, "prompt": clean_q, "error": ""}
            self.ai_queries.append(rec)
            return rec
        except Exception as exc:
            logger.warning("AI Gateway request failed (%s, model=%s): %s", url, model, exc)
            return {"ok": False, "reply": "", "wire_error": "<AIE>", "model": model, "error": str(exc)}

    def parse_nmea_sentence(self, sentence: str) -> str | None:
        """Parses an NMEA `$GPGGA` or `$GPRMC` sentence and updates `config.gps_locator`."""
        clean = sentence.strip()
        if not clean.startswith(("$GPGGA", "$GNGGA", "$GPRMC", "$GNRMC")):
            return None
        parts = clean.split(",")
        try:
            if "GGA" in parts[0] and len(parts) >= 6:
                raw_lat, ns, raw_lon, ew = parts[2], parts[3], parts[4], parts[5]
            elif "RMC" in parts[0] and len(parts) >= 7:
                raw_lat, ns, raw_lon, ew = parts[3], parts[4], parts[5], parts[6]
            else:
                return None
            lat_deg = float(raw_lat[:2]) + float(raw_lat[2:]) / 60.0
            if ns.upper() == "S":
                lat_deg = -lat_deg
            lon_deg = float(raw_lon[:3]) + float(raw_lon[3:]) / 60.0
            if ew.upper() == "W":
                lon_deg = -lon_deg
            grid = latlon_to_locator6(lat_deg, lon_deg)
            self.config.gps_locator = grid
            return grid
        except (ValueError, IndexError):
            return None

    @staticmethod
    def translate_text(text: str, target_lang: str = "en") -> dict[str, str]:
        return {
            "original": text,
            "target_lang": target_lang,
            "translated": f"[{target_lang.upper()}] {text}",
        }
