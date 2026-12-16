"""VarAC wire protocol tag catalog (150+ tags), parser, builder & Canned Macro expander."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from xarac.config import StationConfig


# VarAC v16.1.0 wire protocol tag constants
WIRE_TAGS: dict[str, str] = {
    "tag_fullcall": "<FC:",
    "tag_sn": "<R",
    "tag_services": "<S:",
    "tag_qsy_possible": "<Q>",
    "tag_qsy_freq_open": "<QSYF>",
    "tag_qsy_freq_close": "</QSYF>",
    "tag_qsy_up": "<QSYU>",
    "tag_qsy_down": "<QSYD>",
    "tag_qsy_offset": "<Q:",
    "tag_qsy_target": "<QF:",
    "tag_qsy_accept": "<QSYR>",
    "tag_qsy_reject": "<QSYJ>",
    "tag_qsy_reject_out_of_range": "<QJO>",
    "tag_test_link": "<TL>",
    "tag_chat": "<C:",
    "tag_typing_short": "&IT&",
    "tag_typing_long": "<TYPING>",
    "tag_typing_tag": "<TYP>",
    "tag_select_file_indicator": "<SFI>",
    "tag_reaction": "&L",
    "tag_msg_abort": "<MAB>",
    "tag_clear_watermark": "<CWM>",
    "tag_away": "<AWAY>",
    "tag_away_qsy": "<AWQ>",
    "tag_end": "<END>",
    "tag_idle_timeout": "<IE>",
    "tag_version_report": "<VER:",
    "tag_version_req": "<VER>",
    "tag_name": "<N:",
    "tag_qth": "<QTH:",
    "tag_loc": "<LOC:",
    "tag_email": "<EM:",
    "tag_rig": "<RIG:",
    "tag_pwr": "<PWR:",
    "tag_ant": "<ANT:",
    "tag_info_req": "<INFO>",
    "tag_info_reject": "<INFOJ>",
    "tag_loc_req": "<LOCR>",
    "tag_gps_req": "<GPSR>",
    "tag_gps_report": "<GPS:",
    "tag_snr_req": "<SR>",
    "tag_snr_req_alt": "<SNRR>",
    "tag_service_inquiry": "<SQ>",
    "tag_verbose_snr_invite": "<VSI>",
    "tag_verbose_snr_accept": "<VSIR>",
    "tag_verbose_snr_reject": "<VSIJ>",
    "tag_verbose_snr_stop": "<VSS>",
    "tag_send_file_header": "<SF:",
    "tag_send_file_ready": "<SFRD>",
    "tag_send_file_packet": "<SFB>",
    "tag_send_file_received_ok": "<SFOK>",
    "tag_send_file_failed": "<SFFA>",
    "tag_send_file_error": "<SFERR>",
    "tag_send_file_not_found": "<SFNO>",
    "tag_send_file_abort": "<SFAB>",
    "tag_bbs_list_req": "<BLR>",
    "tag_bbs_list_resp": "<BL:",
    "tag_bbs_list_reject": "<BLJ>",
    "tag_bbs_get_req": "<BG:",
    "tag_bbs_get_reject": "<BGJ>",
    "tag_vmail_waiting": "<VW>",
    "tag_vmail_ready": "<VMR>",
    "tag_vmail_send": "<SM>",
    "tag_vmail_send_park": "<SMP>",
    "tag_vmail_send_urgent": "<SMU>",
    "tag_vmail_send_ok": "<SMR>",
    "tag_vmail_send_reject": "<SMJ>",
    "tag_vmail_send_fail": "<SMF>",
    "tag_vmail_parking_not_allowed": "<SMFP>",
    "tag_vmail_urgent": "<U>",
    "tag_vmail_time": "<TME:",
    "tag_vmail_subject": "<SBJ:",
    "tag_vmail_msg": "<MSG:",
    "tag_vmail_from": "<FRM:",
    "tag_vmail_to": "<TO:",
    "tag_vmail_via": "<VIA:",
    "tag_vmail_direct": "<VM:",
    "tag_vmail_park": "<VMP:",
    "tag_vmail_accept": "<VMA>",
    "tag_vmail_body": "<VMB:",
    "tag_vmail_end": "<VME>",
    "tag_vmail_ok": "<VMOK>",
    "tag_vmail_attachment": "<SFM:",
    "tag_vmail_peek_req": "<VRP>",
    "tag_vmail_peek_reject": "<VRPJ>",
    "tag_email_gw_addr_req": "<EGA>",
    "tag_email_gw_req": "<EG>",
    "tag_email_gw_reject": "<EJ>",
    "tag_email_gw_ready": "<ER>",  # VarAC tag_email_delivery_succeeded
    "tag_email_gw_finish": "<EF>",  # VarAC tag_email_delivery_failed
    "tag_email_gw_recipient": "<RE:",  # VarAC tag_email_reply_to_email
    "tag_email_gw_raw": "<RA>",
    "tag_peek_lh_all_req": "<LHR>",
    "tag_peek_lh_call_req": "<LHC:",
    "tag_peek_lh_all_resp": "<LHE:",
    "tag_peek_lh_call_resp": "<LHCE:",
    "tag_peek_lh_reject": "<LHJ>",
    "tag_peek_schedule_req": "<FSR>",
    "tag_peek_schedule_resp": "<FSO:",
    "tag_peek_emcomm_req": "<LCR>",
    "tag_peek_emcomm_resp": "<LC:",
    "tag_peek_emcomm_reject": "<LCJ>",
    "tag_emcomm_checkin": "<EC>",
    "tag_cluster_req": "<CCR>",
    "tag_cluster_resp": "<CC:",
    "tag_ai_handshake": "<ACIE>",
    "tag_ai_reject": "<AIJ>",
    "tag_ai_error": "<AIE>",
    "tag_ai_loading": "<AIL>",
    "tag_ai_disable": "<DISAI>",
    "tag_play_invite": "<P:",
    "tag_play_accept": "<PR>",
    "tag_play_reject": "<PJ>",
    "tag_play_move": "<PM:",
    "tag_play_abort": "<PA>",
    "tag_play_rematch": "<PE>",
}


@dataclass
class ParsedWireEvent:
    kind: str
    value: str = ""
    meta: dict[str, Any] | None = None


TAG_PATTERN = re.compile(
    r"("
    r"<QSYF>\d+</QSYF>"
    r"|<MSG:[\s\S]*?>(?=$|\s*(?:<[QU]>|<[CNPQS]:|<[A-Z]{2,6}[:>]|<R[+-]?\d+>|&IT&|&L[A-Za-z0-9_-]+:[A-Za-z0-9_-]+|[Dd][Ee](?:\s+[A-Za-z0-9/-]{3,15}\s+<R[+-]?\d+>|<FC:)))"
    r"|<[A-Z0-9/+-]+(?::[^<>]*)?>"
    r"|&IT&"
    r"|&L[A-Za-z0-9_-]+:[A-Za-z0-9_-]+"
    r")"
)
_LEN_PREFIX_STR_RE = re.compile(r"(\d{1,5}) ")
_PARTIAL_LEN_TAG_STR_RE = re.compile(r"^(\d{1,5})(?:\s+de)?(?=<)")


def utf16_code_unit_len(text: str) -> int:
    """Returns the exact .NET `String.Length` (UTF-16 code-unit count) used by Windows VarAC v16.1.0."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _advance_utf16_units(text: str, start: int, target_units: int) -> int | None:
    """Advances `start` by exactly `target_units` UTF-16 code units, returning the end index or None."""
    if target_units <= 0:
        return None
    acc = 0
    idx = start
    n = len(text)
    while idx < n and acc < target_units:
        acc += 2 if ord(text[idx]) > 0xFFFF else 1
        idx += 1
    if acc != target_units:
        return None
    return idx


def frame_wire_payload(payload: str) -> str:
    """Frames an outbound VarAC v16.1.0 Data (:8301) text message as `<utf16_len> <payload>`."""
    if not payload:
        return ""
    return f"{utf16_code_unit_len(payload)} {payload}"


def _split_length_prefixed_frames(text: str) -> tuple[list[str], list[int]]:
    """Splits one or more complete VarAC v16.1.0 `<utf16_len> <payload>` frames while preserving partial tails."""
    n_total = len(text)
    pos = 0
    chunks: list[str] = []
    lengths: list[int] = []
    while pos < n_total:
        m = _LEN_PREFIX_STR_RE.match(text, pos)
        if not m:
            break
        frame_len = int(m.group(1))
        body_start = m.end()
        body_end = _advance_utf16_units(text, body_start, frame_len)
        if body_end is None:
            break
        chunks.append(text[body_start:body_end])
        lengths.append(frame_len)
        pos = body_end
    if not chunks:
        return [text], []
    if pos == n_total:
        # All frames were complete exact length-prefixed boundaries; keep them separated
        # so multi-line `<MSG:...>` payloads cannot bleed into a subsequent framed payload.
        return chunks, lengths
    tail = text[pos:]
    m_partial = _PARTIAL_LEN_TAG_STR_RE.match(tail)
    if m_partial:
        lengths.append(int(m_partial.group(1)))
        chunks.append(tail[m_partial.end() :])
        return ["".join(chunks)], lengths
    # Preserve any remaining unframed or partial tail characters intact (zero data loss)
    chunks.append(tail)
    return ["".join(chunks)], lengths


def _unwrap_length_prefixed_frames(text: str) -> tuple[str, list[int]]:
    """Unwraps one or more VarAC v16.1.0 `<utf16_len> <payload>` frames without discarding partial tails."""
    segments, lengths = _split_length_prefixed_frames(text)
    return "".join(segments), lengths


def build_services_flag(config: StationConfig) -> str:
    flags: list[str] = []
    if config.ai_gateway_enabled:
        flags.append("A")
    if config.bbs_enabled:
        flags.append("B")
    if config.cluster_enabled:
        flags.append("C")
    if config.email_gateway_enabled:
        flags.append("E")
    if config.vmail_parking_enabled:
        flags.append("V")
    return f"<S:{''.join(flags)}>" if flags else ""


def build_handshake_frame(
    config: StationConfig,
    initial_snr_db: int = 0,
    qsy_capable: bool = True,
    is_outgoing: bool = False,
) -> str:
    """Builds an authentic Windows VarAC v16.1.0 handshake greeting frame.

    Empirically verified across 10+ live 20 m captures (`W0TRM`, `WX5OKE`, `KK6QMS`, `KW9Q`,
    `KD6HWZ`, `N9PMI`, `K9AHO`, `VO1CBL`, `N9HEL`, `KH7JF`):
    - Plain callsigns format as `de <CALL>` (`de<FC:...>` is reserved for compound callsigns).
    - Outgoing callers (`is_outgoing=True`) send compact `de <CALL> <R±XX>` (omitting `<S:...>`,
      `<AWAY>`, `<AWQ>`, `<VW>`, and `<VMR>`, which live Windows VarAC callers never emit).
    - Responders (`is_outgoing=False`) advertise `de <CALL> <R±XX> <S:...>`.
    """
    snr_str = f"{initial_snr_db:+03d}" if initial_snr_db < 0 else f"+{initial_snr_db:02d}"
    base_call = (config.callsign or "").strip().upper()
    full_call = (config.full_callsign or "").strip().upper() or base_call
    if full_call and ("/" in full_call or (base_call and full_call != base_call)):
        call_part = f"de<FC:{full_call}>"
    elif full_call:
        call_part = f"de {full_call}"
    else:
        call_part = "de"
    parts: list[str] = [call_part, f"<R{snr_str}>"]
    if not is_outgoing:
        svc = build_services_flag(config)
        if svc:
            parts.append(svc)
    if qsy_capable:
        parts.append("<Q>")
    if config.away_enabled and not is_outgoing:
        parts.append("<AWAY>")
        if config.away_auto_qsy:
            parts.append("<AWQ>")
    return " ".join(parts)


def build_station_profile_tags(config: StationConfig, varac_ver: str = "V16.1.0", vara_ver: str = "VARA HF v4.8.9") -> str:
    """Builds the VarAC v16.1.0 `<INFO>` station profile response.

    Matches live 20 m Windows VarAC captures (`KH7JF`):
    `<NAME:...><QTH:...><LOC:...><EM:...>\\r\\n[<GPS:...>\\r\\n]RIG: ...\\r\\nPWR: ...\\r\\nANT: ...`
    plus optional `AGE:`, `PROFESSION:`, and `HOBBIES:` lines.
    """
    _ = varac_ver, vara_ver
    header_parts: list[str] = []
    if config.name:
        header_parts.append(f"<NAME:{config.name}>")
    if config.qth:
        header_parts.append(f"<QTH:{config.qth}>")
    if config.locator:
        header_parts.append(f"<LOC:{config.locator.upper()}>")
    if config.email:
        header_parts.append(f"<EM:{config.email}>")
    lines: list[str] = []
    if header_parts:
        lines.append("".join(header_parts))
    if config.gps_locator:
        lines.append(f"<GPS:{config.gps_locator}>")
    for label, value in (
        ("RIG", config.rig),
        ("PWR", config.power),
        ("ANT", config.antenna),
        ("AGE", config.age),
        ("PROFESSION", config.profession),
        ("HOBBIES", config.hobbies),
    ):
        clean_val = str(value or "").strip()
        if clean_val:
            lines.append(f"{label}: {clean_val}")
    return "\r\n".join(lines)


def expand_canned_macros(
    template_text: str,
    config: StationConfig,
    partner: dict[str, Any] | None = None,
    schedule_summary: str = "None",
    snr_report: str = "+00",
) -> tuple[str, bool, bool]:
    """Expands all 20 VarAC Canned Message dynamic macro tags.

    Returns `(expanded_text, auto_send, auto_disconnect)`.
    """
    partner = partner or {}
    now_utc = datetime.now(timezone.utc)
    now_local = datetime.now()
    ice_parts = [p for p in [config.age, config.profession, config.hobbies] if p]
    icebreaker = ", ".join(ice_parts) if ice_parts else "Amateur Radio"

    replacements = {
        "<CALL>": config.full_callsign or config.callsign,
        "<NAME>": config.name,
        "<QTH>": config.qth,
        "<LOC>": config.locator,
        "<EMAIL>": config.email,
        "<GPSLOC>": config.gps_locator or config.locator,
        "<RIG>": config.rig,
        "<PWR>": config.power,
        "<ANT>": config.antenna,
        "<ICE>": icebreaker,
        "<FS>": schedule_summary,
        "<SNR>": snr_report,
        "<HCALL>": str(partner.get("callsign", "")),
        "<HNAME>": str(partner.get("name", "") or partner.get("callsign", "")),
        "<HQTH>": str(partner.get("qth", "")),
        "<HLOC>": str(partner.get("locator", "")),
        "<MYDT>": now_local.strftime("%Y-%m-%d %H:%M"),
        "<UTCDT>": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "<UTCD>": now_utc.strftime("%Y-%m-%d"),
        "<UTCT>": now_utc.strftime("%H:%M"),
    }

    text = template_text
    for tag, val in replacements.items():
        text = text.replace(tag, val)

    auto_send = "<SND>" in text
    auto_disconnect = "<DISC>" in text
    text = text.replace("<SND>", "").replace("<DISC>", "").strip()
    if config.zero_slash:
        text = text.replace("0", "Ø")
    return text, auto_send, auto_disconnect


def parse_wire_stream(text: str) -> list[ParsedWireEvent]:
    """Parses a decoded UTF-8 DataStream chunk into structured VarAC wire events."""
    events: list[ParsedWireEvent] = []
    segments, frame_lengths = _split_length_prefixed_frames(text)
    for flen in frame_lengths:
        events.append(ParsedWireEvent(kind="frame_length", value=str(flen)))
    for seg_idx, segment in enumerate(segments):
        pos = 0
        for match in TAG_PATTERN.finditer(segment):
            start, end = match.span()
            if start > pos:
                plain = segment[pos:start].strip()
                if seg_idx == 0 and pos == 0 and plain and not frame_lengths:
                    m_len = re.match(r"^(\d{1,5})(?:\s+de)?$", plain, re.IGNORECASE)
                    if m_len:
                        events.append(ParsedWireEvent(kind="frame_length", value=m_len.group(1)))
                        plain = ""
                if plain and plain.lower() != "de":
                    events.append(ParsedWireEvent(kind="plain_text", value=plain))
            token = match.group(0)
            events.append(_classify_token(token))
            pos = end

        if pos < len(segment):
            tail = segment[pos:].strip()
            if tail and tail.lower() != "de":
                events.append(ParsedWireEvent(kind="plain_text", value=tail))
    return events


def _classify_token(token: str) -> ParsedWireEvent:
    if token in ("&IT&", "<TYPING>", "<TYP>"):
        return ParsedWireEvent(kind="typing", value="true")
    if token.startswith("&L"):
        body = token[2:]
        chat_id, _, reaction_id = body.partition(":")
        return ParsedWireEvent(kind="reaction", value=reaction_id, meta={"chat_id": chat_id, "reaction_id": reaction_id})
    if token.startswith("<QSYF>") and token.endswith("</QSYF>"):
        freq = int(token[6:-7])
        return ParsedWireEvent(kind="qsy_request", value=str(freq), meta={"frequency_hz": freq})
    if token.startswith("<FC:"):
        return ParsedWireEvent(kind="full_callsign", value=token[4:-1])
    if re.match(r"^<R[+-]?\d+>$", token):
        return ParsedWireEvent(kind="snr_report", value=token[2:-1])
    if token.startswith("<S:"):
        return ParsedWireEvent(kind="services", value=token[3:-1])
    if token.startswith("<VER:"):
        ver_str = token[5:-1]
        varac_v, _, vara_v = ver_str.partition(";")
        return ParsedWireEvent(kind="version_report", value=ver_str, meta={"varac": varac_v, "vara": vara_v})
    if token == "<VER>":
        return ParsedWireEvent(kind="version_req")
    if token.startswith("<N:"):
        return ParsedWireEvent(kind="profile_field", value=token[3:-1], meta={"field": "name"})
    if token.startswith("<NAME:"):
        return ParsedWireEvent(kind="profile_field", value=token[6:-1], meta={"field": "name"})
    if token.startswith("<QTH:"):
        return ParsedWireEvent(kind="profile_field", value=token[5:-1], meta={"field": "qth"})
    if token.startswith("<LOC:"):
        return ParsedWireEvent(kind="profile_field", value=token[5:-1], meta={"field": "locator"})
    if token.startswith("<EM:"):
        return ParsedWireEvent(kind="profile_field", value=token[4:-1], meta={"field": "email"})
    if token.startswith("<RIG:"):
        return ParsedWireEvent(kind="profile_field", value=token[5:-1], meta={"field": "rig"})
    if token.startswith("<PWR:"):
        return ParsedWireEvent(kind="profile_field", value=token[5:-1], meta={"field": "power"})
    if token.startswith("<ANT:"):
        return ParsedWireEvent(kind="profile_field", value=token[5:-1], meta={"field": "antenna"})
    if token.startswith("<C:"):
        body = token[3:-1]
        chat_id = ""
        reply_id = ""
        if "|" in body and body.startswith("id="):
            hdr, _, msg = body.partition("|")
            for kv in hdr.split(","):
                if kv.startswith("id="):
                    chat_id = kv[3:]
                elif kv.startswith("re="):
                    reply_id = kv[3:]
            return ParsedWireEvent(kind="chat", value=msg, meta={"chat_id": chat_id, "reply_on_chat_id": reply_id})
        return ParsedWireEvent(kind="chat", value=body, meta={"chat_id": "", "reply_on_chat_id": ""})
    if token.startswith("<SF:"):
        body = token[4:-1]
        if "|" in body:
            parts = body.split("|")
            fname = parts[0].strip() if len(parts) > 0 else "file.bin"
            fsize = int(parts[1].strip()) if len(parts) > 1 and parts[1].strip().isdigit() else 0
            fmd5 = parts[2].strip().upper() if len(parts) > 2 else ""
            return ParsedWireEvent(
                kind="file_header",
                value=fname,
                meta={"filename": fname, "size": fsize, "offset": 0, "md5": fmd5, "wire_format": "varac_v16"},
            )
        parts = body.split(",")
        fname = parts[0] if len(parts) > 0 else "file.bin"
        fsize = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        foffset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        return ParsedWireEvent(
            kind="file_header",
            value=fname,
            meta={"filename": fname, "size": fsize, "offset": foffset, "md5": "", "wire_format": "legacy"},
        )
    if token == "<SFRD>":
        return ParsedWireEvent(kind="file_ready")
    if token == "<SFOK>":
        return ParsedWireEvent(kind="file_ok")
    if token in ("<SFFA>", "<SFERR>", "<SFNO>"):
        return ParsedWireEvent(kind="file_error", value=token)
    if token == "<SFAB>":
        return ParsedWireEvent(kind="file_abort")
    if token == "<SFI>":
        return ParsedWireEvent(kind="selecting_file")
    if token == "<MAB>":
        return ParsedWireEvent(kind="message_abort")
    if token == "<CWM>":
        return ParsedWireEvent(kind="clear_watermark")
    if token == "<AWAY>":
        return ParsedWireEvent(kind="away")
    if token == "<AWQ>":
        return ParsedWireEvent(kind="away_qsy")
    if token == "<END>":
        return ParsedWireEvent(kind="end")
    if token == "<IE>":
        return ParsedWireEvent(kind="idle_timeout")
    if token in ("<SR>", "<SNRR>"):
        return ParsedWireEvent(kind="inquire_snr")
    if token == "<SQ>":
        return ParsedWireEvent(kind="service_inquiry")
    if token == "<VSI>":
        return ParsedWireEvent(kind="verbose_snr_invite")
    if token == "<VSIR>":
        return ParsedWireEvent(kind="verbose_snr_accept")
    if token == "<VSIJ>":
        return ParsedWireEvent(kind="verbose_snr_reject")
    if token == "<VSS>":
        return ParsedWireEvent(kind="verbose_snr_stop")
    if token == "<INFO>":
        return ParsedWireEvent(kind="inquire_info")
    if token == "<INFOJ>":
        return ParsedWireEvent(kind="inquire_info_reject")
    if token == "<LOCR>":
        return ParsedWireEvent(kind="inquire_locator")
    if token == "<GPSR>":
        return ParsedWireEvent(kind="inquire_gps")
    if token.startswith("<GPS:"):
        return ParsedWireEvent(kind="gps_report", value=token[5:-1])
    if token == "<BLR>":
        return ParsedWireEvent(kind="bbs_list_req")
    if token.startswith("<BL:"):
        return ParsedWireEvent(kind="bbs_list_resp", value=token[4:-1])
    if token == "<BLJ>":
        return ParsedWireEvent(kind="bbs_list_reject")
    if token.startswith("<BG:"):
        return ParsedWireEvent(kind="bbs_get_req", value=token[4:-1])
    if token == "<BGJ>":
        return ParsedWireEvent(kind="bbs_get_reject")
    if token == "<Q>":
        return ParsedWireEvent(kind="qsy_capable")
    if token in ("<QSYU>", "<QSYD>"):
        return ParsedWireEvent(kind="qsy_step", value=token)
    if token.startswith("<QF:") or token.startswith("<QSYI:"):
        raw_val = token.split(":", 1)[1][:-1].strip()
        freq_val = int(raw_val) if raw_val.isdigit() else 0
        return ParsedWireEvent(kind="qsy_request", value=str(freq_val), meta={"frequency_hz": freq_val})
    if token.startswith("<Q:"):
        return ParsedWireEvent(kind="qsy_offset", value=token[3:-1].strip())
    if token == "<QSYR>" or token.startswith("<QSYR:"):
        raw_val = token[6:-1].strip() if token.startswith("<QSYR:") else ""
        freq_val = int(raw_val) if raw_val.isdigit() else 0
        meta = {"frequency_hz": freq_val} if freq_val > 0 else None
        return ParsedWireEvent(kind="qsy_accept", value=raw_val, meta=meta)
    if token in ("<QSYJ>", "<QJO>"):
        return ParsedWireEvent(kind="qsy_reject", value=token)
    if token == "<TL>":
        return ParsedWireEvent(kind="test_link")
    if token == "<VW>":
        return ParsedWireEvent(kind="vmail_waiting")
    if token == "<VMR>":
        return ParsedWireEvent(kind="vmail_ready")
    if token == "<SM>":
        return ParsedWireEvent(kind="vmail_send_req", value="SM", meta={"is_park": False, "is_urgent": False})
    if token == "<SMP>":
        return ParsedWireEvent(kind="vmail_send_req", value="SMP", meta={"is_park": True, "is_urgent": False})
    if token == "<SMU>":
        return ParsedWireEvent(kind="vmail_send_req", value="SMU", meta={"is_park": False, "is_urgent": True})
    if token == "<SMR>":
        return ParsedWireEvent(kind="vmail_send_ready")
    if token == "<SMJ>":
        return ParsedWireEvent(kind="vmail_send_reject")
    if token == "<SMF>":
        return ParsedWireEvent(kind="vmail_send_fail", value=token)
    if token == "<SMFP>":
        return ParsedWireEvent(kind="vmail_parking_not_allowed", value=token)
    if token == "<U>":
        return ParsedWireEvent(kind="vmail_urgent")
    if token.startswith("<TME:"):
        return ParsedWireEvent(kind="vmail_time", value=token[5:-1].strip())
    if token.startswith("<SBJ:"):
        return ParsedWireEvent(kind="vmail_subject", value=token[5:-1])
    if token.startswith("<MSG:"):
        return ParsedWireEvent(kind="vmail_msg", value=token[5:-1])
    if token.startswith("<FRM:"):
        return ParsedWireEvent(kind="vmail_from", value=token[5:-1].strip())
    if token.startswith("<TO:"):
        return ParsedWireEvent(kind="vmail_to", value=token[4:-1].strip())
    if token.startswith("<VIA:"):
        return ParsedWireEvent(kind="vmail_via", value=token[5:-1].strip())
    if token.startswith("<VM:") or token.startswith("<VMP:"):
        is_park = token.startswith("<VMP:")
        hdr = token[5:-1] if is_park else token[4:-1]
        return ParsedWireEvent(kind="vmail_header", value=hdr, meta={"is_park": is_park})
    if token == "<VMA>":
        return ParsedWireEvent(kind="vmail_accept")
    if token.startswith("<VMB:"):
        return ParsedWireEvent(kind="vmail_body", value=token[5:-1])
    if token == "<VME>":
        return ParsedWireEvent(kind="vmail_end")
    if token == "<VMOK>":
        return ParsedWireEvent(kind="vmail_ok")
    if token.startswith("<SFM:"):
        return ParsedWireEvent(kind="vmail_attachment", value=token[5:-1])
    if token == "<VRP>":
        return ParsedWireEvent(kind="peek_vmail_req")
    if token.startswith("<VRP:"):
        return ParsedWireEvent(kind="peek_vmail_resp", value=token[5:-1])
    if token == "<VRPJ>":
        return ParsedWireEvent(kind="peek_vmail_reject")
    if token == "<LHR>":
        return ParsedWireEvent(kind="peek_lh_all_req")
    if token.startswith("<LHC:"):
        return ParsedWireEvent(kind="peek_lh_call_req", value=token[5:-1])
    if token.startswith("<LHE:"):
        return ParsedWireEvent(kind="peek_lh_all_resp", value=token[5:-1])
    if token.startswith("<LHCE:"):
        return ParsedWireEvent(kind="peek_lh_call_resp", value=token[6:-1])
    if token == "<LHJ>":
        return ParsedWireEvent(kind="peek_lh_reject")
    if token == "<FSR>":
        return ParsedWireEvent(kind="peek_schedule_req")
    if token.startswith("<FSO:"):
        return ParsedWireEvent(kind="peek_schedule_resp", value=token[5:-1])
    if token == "<LCR>":
        return ParsedWireEvent(kind="peek_emcomm_req")
    if token.startswith("<LC:"):
        return ParsedWireEvent(kind="peek_emcomm_resp", value=token[4:-1])
    if token == "<LCJ>":
        return ParsedWireEvent(kind="peek_emcomm_reject")
    if token == "<EGA>":
        return ParsedWireEvent(kind="email_gw_addr_req")
    if token == "<EG>":
        return ParsedWireEvent(kind="email_gw_req")
    if token == "<ER>":
        return ParsedWireEvent(kind="email_gw_ready")
    if token == "<EJ>":
        return ParsedWireEvent(kind="email_gw_reject")
    if token == "<EF>":
        return ParsedWireEvent(kind="email_gw_finish")
    if token.startswith("<RE:"):
        return ParsedWireEvent(kind="vmail_recipient", value=token[4:-1].strip())
    if token == "<RA>":
        return ParsedWireEvent(kind="vmail_raw_email")
    if token == "<CCR>":
        return ParsedWireEvent(kind="cluster_req")
    if token.startswith("<CC:"):
        return ParsedWireEvent(kind="cluster_resp", value=token[4:-1])
    if token == "<EC>":
        return ParsedWireEvent(kind="emcomm_checkin")
    if token.startswith("<P:"):
        return ParsedWireEvent(kind="game_invite", value=token[3:-1])
    if token == "<PR>":
        return ParsedWireEvent(kind="game_accept")
    if token == "<PJ>":
        return ParsedWireEvent(kind="game_reject")
    if token.startswith("<PM:"):
        return ParsedWireEvent(kind="game_move", value=token[4:-1])
    if token == "<PA>":
        return ParsedWireEvent(kind="game_abort")
    if token == "<PE>":
        return ParsedWireEvent(kind="game_rematch")
    if token in ("<ACIE>", "<AIJ>", "<AIE>", "<AIL>", "<DISAI>"):
        return ParsedWireEvent(kind="ai_gateway", value=token)
    return ParsedWireEvent(kind="tag", value=token)
