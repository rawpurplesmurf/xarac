"""Unit tests for VarAC wire protocol tags, stream parser, Canned Macros, and AX.25 UI / KISS framing."""

from __future__ import annotations

from xarac.config import StationConfig
from xarac.kiss_engine import (
    build_beacon_frame,
    build_broadcast_frame,
    build_cq_frame,
    build_emcomm_checkin_frame,
    build_pathfinder_request_frame,
    build_pathfinder_response_frame,
    build_vmail_relay_notification_frame,
    decode_ax25_ui_kiss,
    kiss_escape,
    kiss_unescape,
)
from xarac.protocol_tags import (
    WIRE_TAGS,
    build_handshake_frame,
    build_services_flag,
    build_station_profile_tags,
    expand_canned_macros,
    frame_wire_payload,
    parse_wire_stream,
    utf16_code_unit_len,
)


def test_wire_tags_catalog_and_handshake_builders() -> None:
    assert len(WIRE_TAGS) >= 85
    cfg = StationConfig(
        callsign="K1ABC",
        full_callsign="K1ABC/P",
        locator="FN42ab",
        name="Alice",
        qth="Boston",
        ai_gateway_enabled=True,
        bbs_enabled=True,
        cluster_enabled=True,
        email_gateway_enabled=True,
        vmail_parking_enabled=True,
        away_enabled=True,
        away_auto_qsy=True,
    )
    svc = build_services_flag(cfg)
    assert svc == "<S:ABCEV>"

    hs = build_handshake_frame(cfg, initial_snr_db=-7, qsy_capable=True)
    assert "de<FC:K1ABC/P>" in hs
    assert "<R-07>" in hs
    assert "<S:ABCEV>" in hs
    assert "<Q>" in hs
    assert "<AWAY>" in hs
    assert "<AWQ>" in hs
    assert "<VW>" not in hs and "<VMR>" not in hs

    prof = build_station_profile_tags(cfg)
    assert "<NAME:Alice>" in prof
    assert "<QTH:Boston>" in prof
    assert "<LOC:FN42AB>" in prof
    assert "RIG: " in prof and "PWR: " in prof and "ANT: " in prof
    assert "<N:" not in prof and "<VER:" not in prof

    # Live-captured VarAC v16.1.0 <SM> VMail with multiline <MSG:...> and embedded '>'
    sm_events = parse_wire_stream(
        "134 <SM><SBJ:great sig><MSG:Grat sig > +12 dB into Joshua Tree.\r\nClifford - KK6QMS>"
    )
    sm_by_kind = {ev.kind: ev.value for ev in sm_events}
    assert sm_by_kind["vmail_send_req"] == "SM"
    assert sm_by_kind["vmail_subject"] == "great sig"
    assert sm_by_kind["vmail_msg"] == "Grat sig > +12 dB into Joshua Tree.\r\nClifford - KK6QMS"

    # Parked/urgent SM variants with routing tags + trailing <RE:> and <U>/<SMF>/<SMFP>
    sm_park_events = parse_wire_stream(
        "<SMP><TO:K6RKY><FRM:W1AW><VIA:K7NGS><U><SBJ:Net><MSG:Line1><RE:op@example.org><SMU><SMF><SMFP>"
    )
    sm_park_kinds = {ev.kind for ev in sm_park_events}
    assert {
        "vmail_send_req",
        "vmail_to",
        "vmail_from",
        "vmail_via",
        "vmail_urgent",
        "vmail_subject",
        "vmail_msg",
        "vmail_recipient",
        "vmail_send_fail",
        "vmail_parking_not_allowed",
    } <= sm_park_kinds

    # Live-captured Windows VarAC v16.1.0 Email Gateway VMail (W0TRM -> WX5OKE, 20m Slot +1):
    # `<TME:...><TO:email1,email2><SBJ:...><MSG:...><EG>` (trailing `<EG>` AFTER `<MSG:...>`)
    eg_events = parse_wire_stream(
        "149 <SM><TME:2026-11-28 17:45:51><TO:TOM@DENVERTOM.COM,SEENSATURDAY@GMAIL.COM>"
        "<SBJ:SEEN Saturday Check-In><MSG:W0TRM, Tom, Aurora, Arapahoe, CO (HF)><EG>"
    )
    eg_by_kind = {ev.kind: ev.value for ev in eg_events}
    assert eg_by_kind["frame_length"] == "149"
    assert eg_by_kind["vmail_send_req"] == "SM"
    assert eg_by_kind["vmail_time"] == "2026-11-28 17:45:51"
    assert eg_by_kind["vmail_to"] == "TOM@DENVERTOM.COM,SEENSATURDAY@GMAIL.COM"
    assert eg_by_kind["vmail_subject"] == "SEEN Saturday Check-In"
    assert eg_by_kind["vmail_msg"] == "W0TRM, Tom, Aurora, Arapahoe, CO (HF)"
    assert "email_gw_req" in eg_by_kind

    # Live-captured relayed VMail (DL4VCW -> VO1CBL, 20m Slot +1): `<SM><TME:...><FRM:...><SBJ:...><MSG:...>`
    relayed_events = parse_wire_stream(
        "<SM><TME:2026-11-25 13:53:57><FRM:DL4VCW><SBJ:Weak Signal><MSG:73, Daniel\r\nDL4VCW>"
    )
    rel_by_kind = {ev.kind: ev.value for ev in relayed_events}
    assert rel_by_kind["vmail_time"] == "2026-11-25 13:53:57"
    assert rel_by_kind["vmail_from"] == "DL4VCW"
    assert rel_by_kind["vmail_subject"] == "Weak Signal"
    assert rel_by_kind["vmail_msg"] == "73, Daniel\r\nDL4VCW"


def test_expand_all_20_canned_macros_and_zero_slash() -> None:
    cfg = StationConfig(
        callsign="W0XYZ",
        full_callsign="W0XYZ",
        name="Bob",
        qth="Denver",
        locator="DM79",
        email="bob@example.org",
        rig="IC-7300",
        power="50W",
        antenna="EFHW",
        age="42",
        profession="Engineer",
        hobbies="POTA",
        zero_slash=True,
    )
    partner = {"callsign": "G0ABC", "name": "Charlie", "qth": "London", "locator": "IO91"}
    tpl = (
        "Hello <HCALL> (<HNAME> in <HQTH> <HLOC>) de <CALL> (<NAME> <QTH> <LOC> <GPSLOC> <EMAIL>) "
        "Rig: <RIG> <PWR> <ANT> | <ICE> | <FS> | SNR:<SNR> | <MYDT> <UTCDT> <UTCD> <UTCT> <SND><DISC>"
    )
    expanded, auto_send, auto_disc = expand_canned_macros(
        tpl,
        cfg,
        partner=partner,
        schedule_summary="14:00|20m|14105000",
        snr_report="+05",
    )
    assert auto_send is True
    assert auto_disc is True
    assert "WØXYZ" in expanded
    assert "GØABC" in expanded
    assert "Charlie" in expanded
    assert "IC-73ØØ" in expanded
    assert "Engineer" in expanded


def test_parse_wire_stream_covers_all_token_categories() -> None:
    sample = (
        "de<FC:W1AW><R+08><S:BV><Q><VER:V16.1.0;VARA HF v4.8.9><VER>"
        "<N:Hiram><QTH:Newington><LOC:FN31pr><EM:w1aw@arrl.org><RIG:K4><PWR:100W><ANT:Yagi>"
        "&IT&&Labcd1234:1F44D<C:id=abcd1234,re=0000|Hello World><C:Plain chat>"
        "<QSYF>14106500</QSYF><QF:14107250><QSYU><QSYD><QSYR><QSYJ><QJO><TL>"
        "<SF:test.txt,120,0><SFRD><SFOK><SFFA><SFAB><SFI><MAB><CWM><AWAY><END><IE>"
        "<SR><SQ><VSI><VSIR><VSIJ><VSS><INFO><INFOJ><LOCR><GPSR><GPS:FN31pr>"
        "<BLR><BL:a.txt|10|2026-11-12><BLJ><BG:a.txt><BGJ>"
        "<VW><VMR><VM:g1,W1AW,K1ABC,Subj><VMP:g2,W1AW,K2DEF,Park><VMA><VMB:Body><VME><VMOK><SFM:att><VRP><VRPJ>"
        "<LHR><LHC:W1AW><LHE:W1AW|20m|-5|now><LHCE:W1AW|20m|14105000|-5|now><LHJ>"
        "<FSR><FSO:14:00|20m><LCR><LC:W1AW|now><LCJ><EGA><CCR><CC:W1AW|20m|14105000><EC>"
        "<P:TTT><PR><PJ><PM:4><PA><PE><ACIE><UNKNOWNTAG> Trailing text"
    )
    events = parse_wire_stream(sample)
    kinds = {e.kind for e in events}
    expected_kinds = {
        "full_callsign",
        "snr_report",
        "services",
        "qsy_capable",
        "version_report",
        "version_req",
        "profile_field",
        "typing",
        "reaction",
        "chat",
        "qsy_request",
        "qsy_step",
        "qsy_accept",
        "qsy_reject",
        "test_link",
        "file_header",
        "file_ready",
        "file_ok",
        "file_error",
        "file_abort",
        "selecting_file",
        "message_abort",
        "clear_watermark",
        "away",
        "end",
        "idle_timeout",
        "inquire_snr",
        "service_inquiry",
        "verbose_snr_invite",
        "verbose_snr_accept",
        "verbose_snr_reject",
        "verbose_snr_stop",
        "inquire_info",
        "inquire_info_reject",
        "inquire_locator",
        "inquire_gps",
        "gps_report",
        "bbs_list_req",
        "bbs_list_resp",
        "bbs_list_reject",
        "bbs_get_req",
        "bbs_get_reject",
        "vmail_waiting",
        "vmail_ready",
        "vmail_header",
        "vmail_accept",
        "vmail_body",
        "vmail_end",
        "vmail_ok",
        "vmail_attachment",
        "peek_vmail_req",
        "peek_vmail_reject",
        "peek_lh_all_req",
        "peek_lh_call_req",
        "peek_lh_all_resp",
        "peek_lh_call_resp",
        "peek_lh_reject",
        "peek_schedule_req",
        "peek_schedule_resp",
        "peek_emcomm_req",
        "peek_emcomm_resp",
        "peek_emcomm_reject",
        "email_gw_addr_req",
        "cluster_req",
        "cluster_resp",
        "emcomm_checkin",
        "game_invite",
        "game_accept",
        "game_reject",
        "game_move",
        "game_abort",
        "game_rematch",
        "ai_gateway",
        "tag",
        "plain_text",
    }
    assert expected_kinds.issubset(kinds)

    # VarAC v16.1.0 <utf16_len> <payload> framing (.NET String.Length — verified live on KH7JF & KD6HWZ)
    assert frame_wire_payload("") == ""
    assert frame_wire_payload("<AWQ>") == "5 <AWQ>"
    assert frame_wire_payload("<R+01>") == "6 <R+01>"
    # Non-BMP SMP surrogate-pair emoji '📡' (U+1F4E1) is 2 UTF-16 code units (.NET String.Length = 6, not 8 UTF-8 bytes)
    assert utf16_code_unit_len("Hi 📡!") == 6
    assert frame_wire_payload("Hi 📡!") == "6 Hi 📡!"
    assert [(e.kind, e.value) for e in parse_wire_stream("6 Hi 📡!5 <AWQ>")] == [
        ("frame_length", "6"),
        ("frame_length", "5"),
        ("plain_text", "Hi 📡!"),
        ("away_qsy", ""),
    ]
    # Malformed length landing mid-surrogate-pair ("2 A😀" where A=1, 😀=2 -> total 3) must NOT overshoot
    assert [(e.kind, e.value) for e in parse_wire_stream("2 A😀")] == [("plain_text", "2 A😀")]
    assert [(e.kind, e.value) for e in parse_wire_stream("3 A😀5 <AWQ>")] == [
        ("frame_length", "3"),
        ("frame_length", "5"),
        ("plain_text", "A😀"),
        ("away_qsy", ""),
    ]

    # Default StationConfig.away_message uses plain ASCII '-' while explicit Unicode em-dash '—' frames as UTF-16 units
    default_away = StationConfig().away_message
    assert "—" not in default_away and "-" in default_away
    assert utf16_code_unit_len(default_away) == len(default_away.encode("utf-8"))
    unicode_emdash_msg = "Currently away from the keyboard — feel free to leave a VMail!"
    emdash_u16 = utf16_code_unit_len(unicode_emdash_msg)
    assert emdash_u16 == 62 and len(unicode_emdash_msg.encode("utf-8")) == 64
    assert frame_wire_payload(unicode_emdash_msg) == f"{emdash_u16} {unicode_emdash_msg}"

    # Live-captured KH7JF Windows VarAC <INFO> frame with two '°' (U+00B0): 224 UTF-16 units, 226 UTF-8 bytes
    kh7jf_body = (
        "<NAME:Jeff><QTH:Ewa Beach, HI><LOC:BL01XH><EM:kh7jf@icloud.com>\r\n"
        "<GPS:21°18.95671 N 158°02.19501 W>\r\n"
        "RIG: IC-718/IC-880 HF/2m Cluster\r\nPWR: 60W\r\nANT: EFHW\r\n"
        "AGE: 63\r\nPROFESSION: Retired\r\nHOBBIES: Licensed since the late 80's."
    )
    assert utf16_code_unit_len(kh7jf_body) == 224
    assert len(kh7jf_body.encode("utf-8")) == 226
    assert frame_wire_payload(kh7jf_body) == f"224 {kh7jf_body}"
    # Unwrapping concatenated KH7JF frame + trailing 5 <AWQ> must stay aligned with zero dropped tail chars
    kh7jf_evs = parse_wire_stream(f"224 {kh7jf_body}5 <AWQ>")
    assert [e.value for e in kh7jf_evs if e.kind == "frame_length"] == ["224", "5"]
    assert any(e.kind == "away_qsy" for e in kh7jf_evs)
    assert any(e.kind == "plain_text" and "late 80's." in e.value for e in kh7jf_evs)

    ping_evs = parse_wire_stream("6 <R-01>")
    assert [(e.kind, e.value) for e in ping_evs] == [("frame_length", "6"), ("snr_report", "-01")]

    awq_evs = parse_wire_stream("5 <AWQ>3 <Q>")
    assert [(e.kind, e.value) for e in awq_evs] == [
        ("frame_length", "5"),
        ("frame_length", "3"),
        ("away_qsy", ""),
        ("qsy_capable", ""),
    ]

    greet_evs = parse_wire_stream("6 de<FC:K6RKY> <R+13>")
    assert [(e.kind, e.value) for e in greet_evs] == [
        ("frame_length", "6"),
        ("full_callsign", "K6RKY"),
        ("snr_report", "+13"),
    ]

    # Multi-byte Unicode length-framed plain text unwraps cleanly; regular numbers stay plain_text
    assert [(e.kind, e.value) for e in parse_wire_stream("6 Hi 📡!")] == [
        ("frame_length", "6"),
        ("plain_text", "Hi 📡!"),
    ]
    assert [(e.kind, e.value) for e in parse_wire_stream(f"{emdash_u16} {unicode_emdash_msg}")] == [
        ("frame_length", str(emdash_u16)),
        ("plain_text", unicode_emdash_msg),
    ]
    assert [(e.kind, e.value) for e in parse_wire_stream("73 de W1AW")] == [("plain_text", "73 de W1AW")]
    assert [(e.kind, e.value) for e in parse_wire_stream("6")] == [("plain_text", "6")]

    # Partial tail after a complete length-prefixed frame is preserved with zero data loss
    tail_evs = parse_wire_stream("5 <AWQ>hello")
    assert [(e.kind, e.value) for e in tail_evs] == [
        ("frame_length", "5"),
        ("away_qsy", ""),
        ("plain_text", "hello"),
    ]

    # Extended QSY (decahertz <Q:75>, <Q:-75>, <TL>), <NAME:...>, & VMail peek response tags
    ext_evs = parse_wire_stream("<NAME:Jeff><AWQ><QSYR:14105750><QSYI:14106500>6 <Q:75>7 <Q:-75>4 <TL><VRP:K6RKY:Hello:PARKED>")
    assert [(e.kind, e.value) for e in ext_evs] == [
        ("profile_field", "Jeff"),
        ("away_qsy", ""),
        ("qsy_accept", "14105750"),
        ("qsy_request", "14106500"),
        ("plain_text", "6"),
        ("qsy_offset", "75"),
        ("plain_text", "7"),
        ("qsy_offset", "-75"),
        ("plain_text", "4"),
        ("test_link", ""),
        ("peek_vmail_resp", "K6RKY:Hello:PARKED"),
    ]
    framed_qsy_evs = parse_wire_stream("6 <Q:75>7 <Q:-75>4 <TL>")
    assert [(e.kind, e.value) for e in framed_qsy_evs] == [
        ("frame_length", "6"),
        ("frame_length", "7"),
        ("frame_length", "4"),
        ("qsy_offset", "75"),
        ("qsy_offset", "-75"),
        ("test_link", ""),
    ]

    # VarAC v16.1.0 pipe-delimited <SF:filename.VarAC_gzip|size|md5> file header (live-captured from N5YYF)
    sf_v16 = parse_wire_stream("63 <SF:Welcome.txt.VarAC_gzip|64|65989C940CBD1A1AD4A3440B6DA3CB5D>")
    sf_ev = next(e for e in sf_v16 if e.kind == "file_header")
    assert sf_ev.value == "Welcome.txt.VarAC_gzip"
    assert sf_ev.meta == {
        "filename": "Welcome.txt.VarAC_gzip",
        "size": 64,
        "offset": 0,
        "md5": "65989C940CBD1A1AD4A3440B6DA3CB5D",
        "wire_format": "varac_v16",
    }


def test_kiss_escaping_and_all_frame_types() -> None:
    raw_with_specials = bytes([0x01, 0xC0, 0xDB, 0x02])
    escaped = kiss_escape(raw_with_specials)
    assert kiss_unescape(escaped) == raw_with_specials

    # Beacon (6-char and 4-char grid compact 0x02 frames matching live 20 m Windows format: 20/21 + A..P + UPPER GRID6)
    b_frame = build_beacon_frame("W1AW-1", "FN31pr", is_emcomm=True, is_email_gw=True, is_ai_gw=True, is_bbs=True, vmail_parking=True, is_scanning=True)
    b_raw = kiss_unescape(b_frame)
    assert b_raw == b"21PFN31PRW1AW-1     "
    b_dec = decode_ax25_ui_kiss(b_frame)
    assert b_dec is not None
    assert b_dec.frame_type == "BEACON"
    assert b_dec.locator == "FN31PR"
    assert b_dec.flags and b_dec.flags["is_emcomm"] is True and b_dec.flags["is_scanning"] is True
    assert b_dec.flags["vmail_parking_allowed"] is True and b_dec.flags["is_bbs"] is True and b_dec.flags["is_email_gateway"] is True

    k7_frame = build_beacon_frame("K7NGS", "CN86rx", is_emcomm=False, is_email_gw=True, is_ai_gw=True, is_bbs=True, vmail_parking=True, is_scanning=False)
    assert kiss_unescape(k7_frame) == b"20OCN86RXK7NGS      "
    k7_dec = decode_ax25_ui_kiss(k7_frame)
    assert k7_dec is not None and k7_dec.flags is not None
    assert k7_dec.flags["is_emcomm"] is False and k7_dec.flags["vmail_parking_allowed"] is True
    assert k7_dec.flags["is_bbs"] is True and k7_dec.flags["is_email_gateway"] is True and k7_dec.flags["is_scanning"] is False

    # Verify live-captured 20 m Windows beacons decode without false [EmComm] on 'A'/'I'/'K'/'O'
    plain_dec = decode_ax25_ui_kiss(kiss_escape(b"20AEN53WFW9DNE      ", cmd=0x02))
    assert plain_dec is not None and plain_dec.from_callsign == "W9DNE" and plain_dec.flags is not None
    assert not any(plain_dec.flags.values())
    wb8_dec = decode_ax25_ui_kiss(kiss_escape(b"20IEM56WRWB8SKP     ", cmd=0x02))
    assert wb8_dec is not None and wb8_dec.flags is not None
    assert wb8_dec.flags["is_emcomm"] is False and wb8_dec.flags["is_bbs"] is True and wb8_dec.flags["is_email_gateway"] is False
    n5_dec = decode_ax25_ui_kiss(kiss_escape(b"21ODM65PDN5YYF      ", cmd=0x02))
    assert n5_dec is not None and n5_dec.flags is not None
    assert n5_dec.flags["is_emcomm"] is False and n5_dec.flags["is_scanning"] is True and n5_dec.flags["is_bbs"] is True

    b4_dec = decode_ax25_ui_kiss(build_beacon_frame("K7NGS", "CN86", vmail_parking=True))
    assert b4_dec is not None and b4_dec.frame_type == "BEACON" and b4_dec.locator == "CN86"

    # CQ
    cq_frame = build_cq_frame("W1AW", "FN31pr", bandwidth=2300, slot=3, cq_type="EMCOMM", free_text="ARES Net")
    cq_dec = decode_ax25_ui_kiss(cq_frame)
    assert cq_dec is not None
    assert cq_dec.frame_type == "CQ"
    assert cq_dec.slot == 3
    assert cq_dec.bandwidth == 2300
    assert cq_dec.message == "ARES Net"

    # Broadcast with digipeater via
    bc_frame = build_broadcast_frame("W1AW", "ALL", "Net starting now", via_call="K1DIGI")
    bc_dec = decode_ax25_ui_kiss(bc_frame)
    assert bc_dec is not None
    assert bc_dec.frame_type == "BROADCAST"
    assert bc_dec.via_callsign == "K1DIGI"
    assert bc_dec.message == "Net starting now"

    # Relay notify (<SMP>), PathFinder Req (^TARGET) / Resp (~NNBH & direct «R±XX»), EmComm Checkin (all cmd=0x01)
    from xarac.kiss_engine import KISS_AX25_LONG_CMD, build_pathfinder_direct_response_frame

    rn_frame = build_vmail_relay_notification_frame("W1AW", "K1ABC", count=2)
    rn_dec = decode_ax25_ui_kiss(rn_frame)
    assert rn_dec is not None and rn_dec.frame_type == "RELAY_NOTIFY" and rn_dec.message == "<SMP>"
    assert rn_dec.kiss_cmd == KISS_AX25_LONG_CMD

    pfq_frame = build_pathfinder_request_frame("K7NGS", "N3MEL")
    pfq_dec = decode_ax25_ui_kiss(pfq_frame)
    assert pfq_dec is not None and pfq_dec.frame_type == "PATHFINDER_REQ" and pfq_dec.message == "N3MEL"
    assert pfq_dec.kiss_cmd == KISS_AX25_LONG_CMD
    assert bc_dec.kiss_cmd == KISS_AX25_LONG_CMD
    assert cq_dec.kiss_cmd == KISS_AX25_LONG_CMD

    pfr_frame = build_pathfinder_response_frame(
        "AD0BF", "K7NGS", "N3MEL", snr=-6, band="20m", last_seen="2026-11-26T21:00:00Z", age_hours=0
    )
    pfr_dec = decode_ax25_ui_kiss(pfr_frame)
    assert pfr_dec is not None and pfr_dec.frame_type == "PATHFINDER_RESP" and pfr_dec.message == "~44F0"
    assert pfr_dec.kiss_cmd == KISS_AX25_LONG_CMD

    pfd_frame = build_pathfinder_direct_response_frame("N3MEL", "K7NGS", snr=-4)
    pfd_dec = decode_ax25_ui_kiss(pfd_frame)
    assert pfd_dec is not None and pfd_dec.frame_type == "PATHFINDER_RESP" and pfd_dec.message == "«R-04»"
    assert pfd_dec.kiss_cmd == KISS_AX25_LONG_CMD

    ec_dec = decode_ax25_ui_kiss(build_emcomm_checkin_frame("W1AW"))
    assert ec_dec is not None and ec_dec.frame_type == "EMCOMM_CHECKIN" and ec_dec.kiss_cmd == KISS_AX25_LONG_CMD

    # Short invalid frame returns None
    assert decode_ax25_ui_kiss(b"\xc0\x00short\xc0") is None


def test_kiss_edge_cases_legacy_and_slot_decoders() -> None:
    from xarac.kiss_engine import (
        KISS_GENERIC_CMD,
        _decode_cq_slot_dest,
        encode_ax25_ui_kiss,
        kiss_unescape_with_cmd,
    )

    # Empty frame, unknown KISS command byte, and unexpected FESC escape sequence
    assert kiss_unescape_with_cmd(b"\xc0\xc0") == (0x00, b"")
    assert decode_ax25_ui_kiss(b"\xc0\xc0") is None
    cmd_unk, raw_unk = kiss_unescape_with_cmd(b"\xc0\x09AB\xdb\x55\xc0")
    assert cmd_unk == 0x00 and raw_unk == b"\x09AB\x55"

    # CQ destination slot math: Slot 0, positive/negative alpha slots, non-CQ
    assert _decode_cq_slot_dest("CQ") == (True, 0)
    assert _decode_cq_slot_dest("CQA") == (True, -10)
    assert _decode_cq_slot_dest("CQU") == (True, -30)
    assert _decode_cq_slot_dest("CQFU") == (True, 30)
    assert _decode_cq_slot_dest("W1AW") == (False, 0)

    # Generic 0x02 blank, compact 20-byte slot CQs (101.../111...PLAY), binary RF noise rejection & fallback text
    assert decode_ax25_ui_kiss(kiss_escape(b"   ", cmd=KISS_GENERIC_CMD)) is None
    assert decode_ax25_ui_kiss(kiss_escape(b"4[Lr\x03\x11^w7\x08\x0e6y\x01ni6", cmd=KISS_GENERIC_CMD)) is None
    assert decode_ax25_ui_kiss(kiss_escape(b"\xff\xfeDH\x00\x00\xff", cmd=KISS_GENERIC_CMD)) is None
    cq_play = decode_ax25_ui_kiss(kiss_escape(b"111EM95MIKK1LL  PLAY", cmd=KISS_GENERIC_CMD))
    assert cq_play is not None and cq_play.frame_type == "CQ"
    assert cq_play.from_callsign == "KK1LL" and cq_play.locator == "EM95MI"
    assert cq_play.slot == 11 and cq_play.bandwidth == 500 and cq_play.cq_type == "PLAY"
    assert cq_play.message == "CQ PLAY EM95MI"
    cq_s1 = decode_ax25_ui_kiss(kiss_escape(b"101FM05LAKB4D   PLAY", cmd=KISS_GENERIC_CMD))
    assert cq_s1 is not None and cq_s1.from_callsign == "KB4D" and cq_s1.slot == 1 and cq_s1.locator == "FM05LA"
    cq_wide = decode_ax25_ui_kiss(kiss_escape(b"202DM79OPKD0REX     ", cmd=KISS_GENERIC_CMD))
    assert cq_wide is not None and cq_wide.from_callsign == "KD0REX" and cq_wide.slot == 2 and cq_wide.bandwidth == 2300
    gen_fb = decode_ax25_ui_kiss(kiss_escape(b"Hello generic broadcast text", cmd=KISS_GENERIC_CMD))
    assert gen_fb is not None and gen_fb.frame_type == "CQ"

    # Legacy non-compact beacon fallback (when callsign > 11 chars or non-grid locator)
    legacy_b = build_beacon_frame(
        "VERYLONGCALLSIGN",
        "INVALID",
        is_emcomm=True,
        is_email_gw=True,
        is_ai_gw=True,
        is_bbs=True,
        vmail_parking=True,
        is_scanning=True,
    )
    dec_lb = decode_ax25_ui_kiss(legacy_b)
    assert dec_lb is not None and dec_lb.frame_type == "BEACON"
    assert dec_lb.flags is not None and all(dec_lb.flags.values())

    # Legacy pipe-delimited & VarAC wire variants (BCAST, VMAIL_NOTIFY, PF_REQ, <PF>, <PFR>, >, <B>, <EC> extra)
    assert decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "ALL", "BCAST|W1AW|ALL|Net|Open")) is not None
    assert decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "K7NGS", "VMAIL_NOTIFY|W1AW|K7NGS|count=3")) is not None
    pf_leg = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "ALL", "PF_REQ|W1AW|KL7QR"))
    assert pf_leg is not None and pf_leg.frame_type == "PATHFINDER_REQ" and pf_leg.message == "KL7QR"

    pf_tag = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "ALL", "<PF>KL7QR|W1AW"))
    assert pf_tag is not None and pf_tag.frame_type == "PATHFINDER_REQ" and pf_tag.message == "KL7QR"

    pfr_tag = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "K7NGS", "<PFR>KL7QR|W1AW|+05"))
    assert pfr_tag is not None and pfr_tag.frame_type == "PATHFINDER_RESP"

    rel_gt = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "K7NGS", ">K7NGS"))
    assert rel_gt is not None and rel_gt.frame_type == "RELAY_NOTIFY"

    rel_smu = decode_ax25_ui_kiss(encode_ax25_ui_kiss("KI5PEC", "N3MEL", "<SMU>", long_call=True))
    assert rel_smu is not None and rel_smu.frame_type == "RELAY_NOTIFY" and rel_smu.message == "<SMU>"

    b_tag = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "BEACON", "<B>W1AW FN31pr !"))
    assert b_tag is not None and b_tag.frame_type == "BEACON" and b_tag.locator == "FN31pr"
    assert b_tag.flags is not None and b_tag.flags["vmail_parking_allowed"] is True

    ec_extra = decode_ax25_ui_kiss(encode_ax25_ui_kiss("W1AW", "ALL", "<EC>NET-1"))
    assert ec_extra is not None and ec_extra.frame_type == "EMCOMM_CHECKIN"

    # Truncated frame after digipeater address (missing Control/PID bytes) returns None
    trunc = encode_ax25_ui_kiss("W1AW", "ALL", "hi", via_call="K1DIGI")
    _, trunc_raw = kiss_unescape_with_cmd(trunc)
    assert decode_ax25_ui_kiss(kiss_escape(trunc_raw[:21])) is None


def test_handshake_frame_outgoing_omits_away_tags() -> None:
    cfg = StationConfig(callsign="K7NGS", full_callsign="K7NGS", away_enabled=True, away_auto_qsy=True)
    incoming_hs = build_handshake_frame(cfg, initial_snr_db=2, is_outgoing=False)
    assert incoming_hs.startswith("de K7NGS <R+02> <S:")
    assert "<FC:" not in incoming_hs
    assert "<AWAY>" in incoming_hs and "<AWQ>" in incoming_hs
    assert "<VW>" not in incoming_hs and "<VMR>" not in incoming_hs
    outgoing_hs = build_handshake_frame(cfg, initial_snr_db=2, qsy_capable=False, is_outgoing=True)
    assert outgoing_hs == "de K7NGS <R+02>"
    assert "<FC:" not in outgoing_hs and "<S:" not in outgoing_hs
    assert "<AWAY>" not in outgoing_hs and "<AWQ>" not in outgoing_hs
    assert "<VW>" not in outgoing_hs and "<VMR>" not in outgoing_hs
    # Blank full_callsign falls back cleanly to base callsign; empty callsign stays safe
    cfg_blank_full = StationConfig(callsign="K7NGS", full_callsign="")
    assert build_handshake_frame(cfg_blank_full, initial_snr_db=-3, qsy_capable=False, is_outgoing=True) == "de K7NGS <R-03>"
    cfg_empty = StationConfig(callsign="", full_callsign="")
    assert build_handshake_frame(cfg_empty, initial_snr_db=0, qsy_capable=False, is_outgoing=True) == "de <R+00>"


def test_parse_vmail_msg_followed_by_greeting_tags_and_separate_frames() -> None:
    # Live-captured 20m KD6HWZ frame (`195 <QSYR>\r\n<SM>...<MSG:...>\r\nde KD6HWZ <R+11> <S:VEA>`):
    # `<MSG:...>` must stop at its own closing `>` without swallowing `de KD6HWZ <R+11> <S:VEA>`.
    kd6hwz_body = (
        "<QSYR>\r\n"
        "<SM><TME:2026-12-01 18:44:34><SBJ:Hung up again>"
        "<MSG:Well My machine is hung again thinking it's transmitting when it's not after text entering without a Vmail.>\r\n"
        "de KD6HWZ <R+11> <S:VEA>"
    )
    assert utf16_code_unit_len(kd6hwz_body) == 195
    evs = parse_wire_stream(f"195 {kd6hwz_body}")
    by_kind = {e.kind: e.value for e in evs}
    assert by_kind["frame_length"] == "195"
    assert "qsy_accept" in by_kind
    assert by_kind["vmail_send_req"] == "SM"
    assert by_kind["vmail_time"] == "2026-12-01 18:44:34"
    assert by_kind["vmail_subject"] == "Hung up again"
    assert by_kind["vmail_msg"] == (
        "Well My machine is hung again thinking it's transmitting when it's not after text entering without a Vmail."
    )
    assert by_kind["snr_report"] == "+11"
    assert by_kind["services"] == "VEA"

    # Embedded `>` inside VMail body combined with trailing handshake line must preserve the interior `>`
    mixed = "<SM><SBJ:Test><MSG:Signal > +10 dB!\r\n73>\r\nde KD6HWZ <R+11> <S:VEA>"
    mixed_evs = {e.kind: e.value for e in parse_wire_stream(frame_wire_payload(mixed))}
    assert mixed_evs["vmail_msg"] == "Signal > +10 dB!\r\n73"
    assert mixed_evs["snr_report"] == "+11"
    assert mixed_evs["services"] == "VEA"

    # Compound callsign `de<FC:...>` and single-letter tags (`<U>`, `<Q>`, `<S:V>`) after `<MSG:...>`
    compound = "<SM><SBJ:Portable><MSG:Hi there>\r\nde<FC:KD6HWZ/P> <R+05> <S:V> <Q>"
    comp_evs = {e.kind: e.value for e in parse_wire_stream(frame_wire_payload(compound))}
    assert comp_evs["vmail_msg"] == "Hi there"
    assert comp_evs["full_callsign"] == "KD6HWZ/P"
    assert comp_evs["snr_report"] == "+05"
    assert comp_evs["services"] == "V"
    assert "qsy_capable" in comp_evs

    urgent_trailing = "<SM><SBJ:Urgent><MSG:Check in><U>"
    urg_evs = {e.kind: e.value for e in parse_wire_stream(frame_wire_payload(urgent_trailing))}
    assert urg_evs["vmail_msg"] == "Check in"
    assert "vmail_urgent" in urg_evs

    # Two consecutive complete length-prefixed frames must not allow Frame 1 `<MSG:...>` to swallow Frame 2
    f1 = "<SM><SBJ:Hello><MSG:Short body>"
    f2 = "Thanks -> 73!"
    two_evs = parse_wire_stream(frame_wire_payload(f1) + frame_wire_payload(f2))
    assert [e.value for e in two_evs if e.kind == "frame_length"] == [
        str(utf16_code_unit_len(f1)),
        str(utf16_code_unit_len(f2)),
    ]
    assert next(e.value for e in two_evs if e.kind == "vmail_msg") == "Short body"
    assert next(e.value for e in two_evs if e.kind == "plain_text") == "Thanks -> 73!"

