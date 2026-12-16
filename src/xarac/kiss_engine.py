"""AX.25 UI / KISS (:8100) framing engine for CQ, Beacons, Broadcasts, Relay Notifications & Path Finder."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD
KISS_DATA_CMD = 0x00
KISS_AX25_LONG_CMD = 0x01
KISS_GENERIC_CMD = 0x02

_GRID_RE = re.compile(r"\b([A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2})?)\b")
_COMPACT_BEACON_RE = re.compile(r"^([0-9A-Za-z]{2})([@-\x7f])([A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2}|  ))([A-Za-z0-9/\- ]{3,15})$")
_COMPACT_CQ_RE = re.compile(
    r"^([123])(-[1-9]|[0-9]{2})([A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2}|  ))([A-Za-z0-9/\-]{3,7}) *([A-Za-z0-9/\-]{0,6}) *$"
)
_COMPACT_CQ_BW: dict[str, int] = {"1": 500, "2": 2300, "3": 2750}
_EXACT_GRID_RE = re.compile(r"^[A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2})?$")
DIRECT_PF_REPLY_RE = re.compile(r"^[«<]\s*R\s*([+-]?\d{1,2})\s*[»>]$", re.IGNORECASE)
COMPACT_PF_REPLY_RE = re.compile(r"^~(\d{2})([A-Za-z])(\d)$")

VARAC_BAND_TO_CODE: dict[str, str] = {
    "160m": "A",
    "80m": "B",
    "60m": "C",
    "40m": "D",
    "30m": "E",
    "20m": "F",
    "17m": "G",
    "15m": "H",
    "12m": "I",
    "10m": "J",
    "6m": "K",
    "2m": "L",
    "70cm": "M",
}
VARAC_CODE_TO_BAND: dict[str, str] = {code: band for band, code in VARAC_BAND_TO_CODE.items()}


@dataclass
class DecodedKissFrame:
    frame_type: str  # BEACON | CQ | BROADCAST | RELAY_NOTIFY | PATHFINDER_REQ | PATHFINDER_RESP | EMCOMM_CHECKIN
    from_callsign: str
    to_callsign: str
    via_callsign: str = ""
    locator: str = ""
    slot: int = 0
    bandwidth: int = 500
    cq_type: str = "CQ"
    message: str = ""
    flags: dict[str, bool] | None = None
    kiss_cmd: int = KISS_DATA_CMD


def kiss_escape(payload: bytes, cmd: int = KISS_DATA_CMD) -> bytes:
    out = bytearray([FEND, cmd & 0xFF])
    for b in payload:
        if b == FEND:
            out.extend([FESC, TFEND])
        elif b == FESC:
            out.extend([FESC, TFESC])
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


def kiss_unescape_with_cmd(frame: bytes) -> tuple[int, bytes]:
    cleaned = frame.strip(bytes([FEND]))
    if not cleaned:
        return KISS_DATA_CMD, b""
    cmd = cleaned[0]
    if cmd in (KISS_DATA_CMD, KISS_AX25_LONG_CMD, KISS_GENERIC_CMD):
        cleaned = cleaned[1:]
    else:
        cmd = KISS_DATA_CMD
    out = bytearray()
    i = 0
    while i < len(cleaned):
        b = cleaned[i]
        if b == FESC and i + 1 < len(cleaned):
            nxt = cleaned[i + 1]
            if nxt == TFEND:
                out.append(FEND)
            elif nxt == TFESC:
                out.append(FESC)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(b)
            i += 1
    return cmd, bytes(out)


def kiss_unescape(frame: bytes) -> bytes:
    _, payload = kiss_unescape_with_cmd(frame)
    return payload


def _encode_ax25_addr(callsign: str, is_last: bool = False, call_len: int = 6) -> bytes:
    base, _, ssid_str = callsign.upper().strip().partition("-")
    ssid = int(ssid_str) if ssid_str.isdigit() else 0
    padded = base[:call_len].ljust(call_len)
    addr = bytearray((ord(c) << 1) & 0xFE for c in padded)
    ssid_byte = 0x60 | ((ssid & 0x0F) << 1) | (0x01 if is_last else 0x00)
    addr.append(ssid_byte)
    return bytes(addr)


def _decode_ax25_addr(raw: bytes, call_len: int = 6) -> tuple[str, bool]:
    chars = "".join(chr((b >> 1) & 0x7F) for b in raw[:call_len]).strip()
    ssid = (raw[call_len] & 0x1E) >> 1
    is_last = bool(raw[call_len] & 0x01)
    call = f"{chars}-{ssid}" if ssid > 0 else chars
    return call, is_last


def encode_ax25_ui_kiss(from_call: str, to_call: str, info_text: str, via_call: str = "", long_call: bool = False) -> bytes:
    call_len = 7 if long_call else 6
    cmd = KISS_AX25_LONG_CMD if long_call else KISS_DATA_CMD
    vias = [v.strip() for v in via_call.split(",") if v.strip()]
    header = bytearray()
    header.extend(_encode_ax25_addr(to_call, is_last=False, call_len=call_len))
    header.extend(_encode_ax25_addr(from_call, is_last=(len(vias) == 0), call_len=call_len))
    for idx, vc in enumerate(vias):
        header.extend(_encode_ax25_addr(vc, is_last=(idx == len(vias) - 1), call_len=call_len))
    # AX.25 UI Control (0x03) + No Layer 3 PID (0xF0)
    header.extend([0x03, 0xF0])
    header.extend(info_text.encode("utf-8", errors="replace"))
    return kiss_escape(bytes(header), cmd=cmd)


def _decode_cq_slot_dest(to_call: str) -> tuple[bool, int]:
    """Decodes VarAC CQ destination callsigns (`CQ`, `CQF1`..`CQFU`, `CQ1`..`CQU`)."""
    up = to_call.upper().strip().split("-")[0]
    if up == "CQ":
        return True, 0
    if up.startswith("CQF") and len(up) == 4:
        ch = up[3]
        if ch.isdigit() and ch != "0":
            return True, int(ch)
        if "A" <= ch <= "U":
            return True, 10 + (ord(ch) - ord("A"))
    if up.startswith("CQ") and len(up) == 3:
        ch = up[2]
        if ch.isdigit() and ch != "0":
            return True, -int(ch)
        if "A" <= ch <= "U":
            return True, -(10 + (ord(ch) - ord("A")))
    return False, 0


def _decode_generic_varac_kiss(raw: bytes) -> DecodedKissFrame | None:
    """Decodes VARA KISS Command 0x02 Generic frames (20-byte VarAC compact beacons & slot CQs)."""
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    if "\ufffd" in text or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in text):
        return None
    m_cq = _COMPACT_CQ_RE.match(text) if len(text) <= 32 else None
    if m_cq:
        bw_code, slot_str, grid_raw, call_raw, cq_tag_raw = m_cq.groups()
        call = call_raw.strip().upper()
        loc = grid_raw.strip().upper()
        cq_tag = cq_tag_raw.strip().upper()
        if call:
            slot = int(slot_str)
            bw_hz = _COMPACT_CQ_BW.get(bw_code, 500)
            msg = f"CQ {cq_tag} {loc}".strip() if cq_tag else f"CQ {loc}".strip()
            return DecodedKissFrame(
                frame_type="CQ",
                from_callsign=call,
                to_callsign="CQ",
                locator=loc,
                slot=slot,
                bandwidth=bw_hz,
                cq_type=cq_tag or "CQ",
                flags={},
                message=msg,
            )
    m = _COMPACT_BEACON_RE.match(text) if len(text) <= 32 else None
    if m:
        hdr2, flag_ch, grid_raw, call_raw = m.groups()
        call = call_raw.strip().upper()
        loc = grid_raw.strip().upper()
        if call:
            # Empirically verified across 2,274 live 20 m Windows VarAC v16.1.0 0x02 beacons:
            # Byte 0 = max BW ('1'=500, '2'=2300, '3'=2750); Byte 1 = '0' (idle) / '1' (scanning)
            # or 'A'..'Z' (CQ slot); Byte 2 = chr(0x41 + mask) ('A'..'P'):
            #   0x01=EmComm, 0x02=VMail Parking, 0x04=Email/AI Gateway, 0x08=BBS.
            mask = max(0, ord(flag_ch) - 0x41)
            is_cq = hdr2[1].isalpha()
            is_scanning = (not is_cq) and (hdr2[1] == "1")
            flags = {
                "is_emcomm": bool(mask & 0x01),
                "vmail_parking_allowed": bool(mask & 0x02),
                "is_email_gateway": bool(mask & 0x04),
                "is_bbs": bool(mask & 0x08),
                "is_ai_gateway": bool(mask & 0x10),
                "is_scanning": is_scanning,
            }
            slot = 0
            if is_cq and "A" <= hdr2[1].upper() <= "Z":
                slot = (ord(hdr2[1].upper()) - ord("A")) + 1
            return DecodedKissFrame(
                frame_type="CQ" if is_cq else "BEACON",
                from_callsign=call,
                to_callsign="CQ",
                locator=loc,
                slot=slot,
                bandwidth=2300 if is_cq else 500,
                flags=flags,
                message=f"{'CQ' if is_cq else 'BEACON'} {loc}",
            )
    return parse_varac_kiss_info("UNKNOWN", "CQ", "", text.strip())


def decode_ax25_ui_kiss(kiss_frame: bytes) -> DecodedKissFrame | None:
    """Decodes KISS `0x02` compact frames via `_decode_generic_varac_kiss` and `0x00`/`0x01` AX.25 UI frames
    (broadcasts, Path Finder, `<SMP>`/`<SMU>` VMail relay notifications, `<EC>`) via `parse_varac_kiss_info`."""
    cmd, raw = kiss_unescape_with_cmd(kiss_frame)
    if not raw:
        return None
    if cmd == KISS_GENERIC_CMD:
        decoded = _decode_generic_varac_kiss(raw)
        if decoded is None:
            return None
        decoded.kiss_cmd = cmd
        return decoded

    call_len = 7 if cmd == KISS_AX25_LONG_CMD else 6
    step = call_len + 1
    if len(raw) < 2 * step + 2:
        return None
    to_call, _ = _decode_ax25_addr(raw[0:step], call_len=call_len)
    from_call, is_last = _decode_ax25_addr(raw[step : 2 * step], call_len=call_len)
    offset = 2 * step
    digis: list[str] = []
    while not is_last and len(digis) < 8 and offset + step <= len(raw):
        d_call, is_last = _decode_ax25_addr(raw[offset : offset + step], call_len=call_len)
        if d_call:
            digis.append(d_call)
        offset += step
    via_call = ",".join(digis)
    if len(raw) < offset + 2:
        return None
    info = raw[offset + 2 :].decode("utf-8", errors="replace")
    decoded = parse_varac_kiss_info(from_call, to_call, via_call, info)
    if decoded is None:
        return None
    decoded.kiss_cmd = cmd
    return decoded


def build_beacon_frame(
    from_call: str,
    locator: str,
    is_emcomm: bool = False,
    is_email_gw: bool = False,
    is_ai_gw: bool = False,
    is_bbs: bool = False,
    vmail_parking: bool = True,
    is_scanning: bool = False,
) -> bytes:
    call_clean = from_call.upper().strip()
    loc_clean = locator.strip()
    if call_clean and len(call_clean) <= 11 and _EXACT_GRID_RE.match(loc_clean):
        mask = 0
        if is_emcomm:
            mask |= 0x01
        if vmail_parking:
            mask |= 0x02
        if is_email_gw or is_ai_gw:
            mask |= 0x04
        if is_bbs:
            mask |= 0x08
        hdr_scan = "1" if is_scanning else "0"
        flag_ch = chr(0x41 + mask)
        grid6 = loc_clean.upper().ljust(6)[:6]
        call11 = call_clean.ljust(11)[:11]
        payload = f"2{hdr_scan}{flag_ch}{grid6}{call11}".encode("ascii", errors="ignore")
        return kiss_escape(payload, cmd=KISS_GENERIC_CMD)

    flags = []
    if is_emcomm:
        flags.append("M")
    if is_email_gw:
        flags.append("E")
    if is_ai_gw:
        flags.append("A")
    if is_bbs:
        flags.append("B")
    if vmail_parking:
        flags.append("V")
    if is_scanning:
        flags.append("S")
    flag_str = "".join(flags)
    info = f"BEACON|{call_clean}|{loc_clean}|flags={flag_str}"
    return encode_ax25_ui_kiss(from_call, "CQ", info)


def build_cq_frame(
    from_call: str,
    locator: str,
    bandwidth: int = 2300,
    slot: int = 0,
    cq_type: str = "CQ",
    free_text: str = "",
) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) CQ frame."""
    info = f"CQ|{from_call.upper()}|bw={bandwidth}|slot={slot}|loc={locator}|type={cq_type}|{free_text}"
    return encode_ax25_ui_kiss(from_call, "CQ", info, long_call=True)


def build_broadcast_frame(from_call: str, to_call: str, message: str, via_call: str = "") -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) broadcast carrying raw UTF-8 text."""
    return encode_ax25_ui_kiss(from_call, to_call, message, via_call=via_call, long_call=True)


def build_vmail_relay_notification_frame(from_call: str, to_call: str, count: int = 1) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) VMail Relay Notification (`<SMP>`)."""
    _ = count
    return encode_ax25_ui_kiss(from_call, to_call, "<SMP>", long_call=True)


def build_pathfinder_request_frame(from_call: str, target_call: str) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) Path Finder query (`^<TARGET>`)."""
    return encode_ax25_ui_kiss(from_call, "ALL", f"^{target_call.upper().strip()}", long_call=True)


def build_pathfinder_response_frame(
    from_call: str,
    requester_call: str,
    target_call: str,
    snr: int,
    band: str,
    last_seen: str,
    age_hours: int = 0,
) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) relay Path Finder reply (`~<SNR+50><BAND><HOURS>`)."""
    _ = target_call, last_seen
    snr_code = max(0, min(99, int(snr) + 50))
    band_code = VARAC_BAND_TO_CODE.get(band.lower().strip(), "F")
    age_digit = max(0, min(9, int(age_hours)))
    info = f"~{snr_code:02d}{band_code}{age_digit}"
    return encode_ax25_ui_kiss(from_call, requester_call, info, long_call=True)


def build_pathfinder_direct_response_frame(from_call: str, requester_call: str, snr: int) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) direct Path Finder target reply (`«R±XX»`)."""
    snr_str = f"{int(snr):+03d}"
    return encode_ax25_ui_kiss(from_call, requester_call, f"«R{snr_str}»", long_call=True)


def build_emcomm_checkin_frame(from_call: str) -> bytes:
    """Encodes a VarAC v16.1.0 7-char AX.25 UI (`0x01`) EmComm Check-In (`<EC>`)."""
    return encode_ax25_ui_kiss(from_call, "ALL", "<EC>", long_call=True)


def parse_varac_kiss_info(from_call: str, to_call: str, via_call: str, info: str) -> DecodedKissFrame:
    if info.strip() == "<EC>":
        return DecodedKissFrame(frame_type="EMCOMM_CHECKIN", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message="<EC>")
    parts = info.split("|")
    prefix = parts[0] if parts else ""
    if prefix == "BEACON":
        call = parts[1] if len(parts) > 1 else from_call
        loc = parts[2] if len(parts) > 2 else ""
        flag_str = parts[3].replace("flags=", "") if len(parts) > 3 else ""
        flags = {
            "is_emcomm": "M" in flag_str,
            "is_email_gateway": "E" in flag_str,
            "is_ai_gateway": "A" in flag_str,
            "is_bbs": "B" in flag_str,
            "vmail_parking_allowed": "V" in flag_str,
            "is_scanning": "S" in flag_str,
        }
        return DecodedKissFrame(
            frame_type="BEACON",
            from_callsign=call,
            to_callsign=to_call,
            via_callsign=via_call,
            locator=loc,
            flags=flags,
            message=info,
        )
    if prefix == "CQ":
        call = parts[1] if len(parts) > 1 else from_call
        meta: dict[str, Any] = {}
        for p in parts[2:]:
            if "=" in p:
                k, _, v = p.partition("=")
                meta[k] = v
        bw = int(meta.get("bw", 2300)) if str(meta.get("bw", "2300")).isdigit() else 2300
        slot = int(meta.get("slot", 0)) if str(meta.get("slot", "0")).lstrip("-").isdigit() else 0
        loc = str(meta.get("loc", ""))
        cq_t = str(meta.get("type", "CQ"))
        free_text = parts[-1] if parts and "=" not in parts[-1] else ""
        return DecodedKissFrame(
            frame_type="CQ",
            from_callsign=call,
            to_callsign=to_call,
            via_callsign=via_call,
            locator=loc,
            slot=slot,
            bandwidth=bw,
            cq_type=cq_t,
            message=free_text,
            flags={"is_emcomm": "EMCOMM" in cq_t.upper()},
        )
    if prefix == "BCAST":
        call = parts[1] if len(parts) > 1 else from_call
        dest = parts[2] if len(parts) > 2 else to_call
        msg = "|".join(parts[3:]) if len(parts) > 3 else ""
        return DecodedKissFrame(frame_type="BROADCAST", from_callsign=call, to_callsign=dest, via_callsign=via_call, message=msg)
    if prefix == "VMAIL_NOTIFY":
        call = parts[1] if len(parts) > 1 else from_call
        dest = parts[2] if len(parts) > 2 else to_call
        msg = parts[3] if len(parts) > 3 else "count=1"
        return DecodedKissFrame(frame_type="RELAY_NOTIFY", from_callsign=call, to_callsign=dest, via_callsign=via_call, message=msg)
    if prefix == "PF_REQ":
        call = parts[1] if len(parts) > 1 else from_call
        target = parts[2] if len(parts) > 2 else ""
        return DecodedKissFrame(frame_type="PATHFINDER_REQ", from_callsign=call, to_callsign=to_call, message=target)
    if prefix == "PF_RESP":
        call = parts[1] if len(parts) > 1 else from_call
        target = "|".join(parts[2:])
        return DecodedKissFrame(frame_type="PATHFINDER_RESP", from_callsign=call, to_callsign=to_call, message=target)

    # Real over-the-air Windows VarAC v16.1.0 AX.25 UI / KISS wire formats
    stripped = info.strip()
    if stripped.startswith("<EC>"):
        return DecodedKissFrame(frame_type="EMCOMM_CHECKIN", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped)
    if stripped.startswith("^") and len(stripped) > 1:
        return DecodedKissFrame(frame_type="PATHFINDER_REQ", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped[1:].strip())
    if stripped.startswith("<PF>"):
        target = stripped[4:].split("|")[0].strip()
        return DecodedKissFrame(frame_type="PATHFINDER_REQ", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=target)
    if stripped.startswith("~") and len(stripped) > 1:
        return DecodedKissFrame(frame_type="PATHFINDER_RESP", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped)
    if DIRECT_PF_REPLY_RE.match(stripped):
        return DecodedKissFrame(frame_type="PATHFINDER_RESP", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped)
    if stripped.startswith("<PFR>"):
        return DecodedKissFrame(frame_type="PATHFINDER_RESP", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped[5:].strip())
    if stripped.startswith((">", "<VM>", "<SMP>", "<SMU>")):
        return DecodedKissFrame(frame_type="RELAY_NOTIFY", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=stripped)

    if to_call.upper().startswith("BEACON") or stripped.startswith("<B>"):
        body = stripped[3:].strip() if stripped.startswith("<B>") else stripped
        g_match = _GRID_RE.search(body)
        loc = g_match.group(1) if g_match else ""
        return DecodedKissFrame(
            frame_type="BEACON",
            from_callsign=from_call,
            to_callsign=to_call,
            via_callsign=via_call,
            locator=loc,
            flags={"vmail_parking_allowed": "!" in body},
            message=body,
        )

    is_cq_dest, slot = _decode_cq_slot_dest(to_call)
    if is_cq_dest or stripped.upper().startswith("CQ "):
        g_match = _GRID_RE.search(stripped)
        loc = g_match.group(1) if g_match else ""
        bw = 500 if slot == 0 and "500" in stripped else (2750 if "2750" in stripped else 2300)
        return DecodedKissFrame(
            frame_type="CQ",
            from_callsign=from_call,
            to_callsign=to_call,
            via_callsign=via_call,
            locator=loc,
            slot=slot,
            bandwidth=bw,
            cq_type="CQ EMCOMM" if "EMCOMM" in stripped.upper() else "CQ",
            message=stripped,
            flags={"is_emcomm": "EMCOMM" in stripped.upper()},
        )

    return DecodedKissFrame(frame_type="BROADCAST", from_callsign=from_call, to_callsign=to_call, via_callsign=via_call, message=info)
