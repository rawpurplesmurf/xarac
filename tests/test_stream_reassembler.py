"""Unit tests for StreamReassembler UTF-8 multi-packet boundary reassembly and <SFB> binary multiplexing."""

from __future__ import annotations

from xarac.stream_reassembler import StreamReassembler


def test_empty_and_ascii_feed() -> None:
    r = StreamReassembler()
    assert r.feed(b"").text == ""
    pkt = r.feed(b"Hello W1AW 73!")
    assert pkt.text == "Hello W1AW 73!"
    assert pkt.binary_chunks == []


def test_split_2byte_3byte_and_4byte_utf8_boundaries() -> None:
    r = StreamReassembler()
    # 2-byte UTF-8: 'Ø' (U+00D8 -> 0xC3 0x98)
    raw_2 = "WØAW".encode("utf-8")
    p1 = r.feed(raw_2[:2])  # 'W' + 0xC3
    assert p1.text == "W"
    assert r.last_utf8_arr == bytes([0xC3])
    p2 = r.feed(raw_2[2:])  # 0x98 + 'AW'
    assert p2.text == "ØAW"
    assert r.last_utf8_arr == b""

    # 3-byte UTF-8: '€' (U+20AC -> 0xE2 0x82 0xAC)
    raw_3 = "Cost €10".encode("utf-8")
    idx_euro = raw_3.index(0xE2)
    p3 = r.feed(raw_3[: idx_euro + 2])  # includes lead + 1st continuation byte
    assert p3.text == "Cost "
    assert len(r.last_utf8_arr) == 2
    p4 = r.feed(raw_3[idx_euro + 2 :])
    assert p4.text == "€10"

    # 4-byte UTF-8: '📻' (U+1F4FB -> 0xF0 0x9F 0x93 0xBB)
    raw_4 = "Radio 📻 Test".encode("utf-8")
    idx_radio = raw_4.index(0xF0)
    p5 = r.feed(raw_4[: idx_radio + 3])
    assert p5.text == "Radio "
    p6 = r.feed(raw_4[idx_radio + 3 :])
    assert p6.text == "📻 Test"


def test_sfb_binary_chunk_multiplexing_and_completion() -> None:
    r = StreamReassembler()
    r.start_incoming_file(total_length=10, offset=0)
    assert r.file_incoming is True

    # Prefix text + <SFB> + 6 binary bytes
    pkt1 = r.feed(b"<C:id=1|Hi><SFB>\x00\x01\x02\x03\x04\x05")
    assert pkt1.text == "<C:id=1|Hi>"
    assert pkt1.binary_chunks == [b"\x00\x01\x02\x03\x04\x05"]
    assert r.incoming_message_position == 6
    assert r.file_incoming is True

    # Next 4 binary bytes + trailing text tag
    pkt2 = r.feed(b"\x06\x07\x08\x09<SFOK>")
    assert pkt2.binary_chunks == [b"\x06\x07\x08\x09"]
    assert pkt2.text == "<SFOK>"
    assert r.file_incoming is False

    # Unsolicited <SFB> without active file_incoming
    pkt3 = r.feed(b"<SFB>\xff\xfe")
    assert pkt3.binary_chunks == [b"\xff\xfe"]

    r.stop_incoming_file()
    r.reset()
    assert r.file_incoming is False
    assert r.last_utf8_arr == b""


def test_split_length_prefixed_wire_frames_reassembled_without_data_loss() -> None:
    r = StreamReassembler()
    # Frame split mid-tag across two packets: '5 <AW' + 'Q>'
    p1 = r.feed(b"5 <AW")
    assert p1.text == ""
    p2 = r.feed(b"Q>")
    assert p2.text == "5 <AWQ>"

    # Complete frame followed by split second frame: '5 <AWQ>19 de<FC:W0T' + 'RM> <R+05>'
    p3 = r.feed(b"5 <AWQ>19 de<FC:W0T")
    assert p3.text == "5 <AWQ>"
    p4 = r.feed(b"RM> <R+05>")
    assert p4.text == "19 de<FC:W0TRM> <R+05>"

    # Multi-packet Last Heard reply starting with '[1]\n...' buffers until full length arrives
    lhr_body = b"[1]\nAI7EQ> 00:47:22 / CQ / 20m / -18dB"
    lhr_full = f"{len(lhr_body)} ".encode("ascii") + lhr_body
    p_lhr1 = r.feed(lhr_full[:15])
    assert p_lhr1.text == ""
    p_lhr2 = r.feed(lhr_full[15:])
    assert p_lhr2.text == lhr_full.decode("utf-8")

    # Unframed plain text beginning with a number passes through immediately
    p5 = r.feed(b"73 de W1AW")
    assert p5.text == "73 de W1AW"

    # Three-chunk split wire frame, single-packet file+remainder, and invalid UTF-8 lead bytes
    assert r._buffer_split_wire_frames(b"") == b""
    assert r._find_complete_utf8_boundary(b"") == 0
    assert r._find_complete_utf8_boundary(b"\xff") == 1
    assert r._find_complete_utf8_boundary(b"\x80\x80\x80") == 3
    assert r._find_complete_utf8_boundary("Ø".encode("utf-8")) == 2

    assert r.feed(b"8 <QSY").text == ""
    assert r.feed(b"R:").text == ""
    assert r.feed(b"1>").text == "8 <QSYR:1>"

    r.start_incoming_file(total_length=4, offset=0)
    pkt_all = r.feed(b"<SFB>ABCD<SFOK>")
    assert pkt_all.binary_chunks == [b"ABCD"]
    assert pkt_all.text == "<SFOK>"
    assert r.file_incoming is False


def test_varac_v16_base64_framed_sfb_split_packets_and_unframed_fallback() -> None:
    import base64

    r = StreamReassembler()
    raw = b"Hello VarAC v16.1.0 gzip binary payload!"
    b64 = base64.b64encode(raw).decode("ascii")
    body = f"<SFB>{b64}".encode("ascii")
    framed = f"{len(body)} ".encode("ascii") + body

    # Split mid-frame across two VARA packets followed by trailing text tag
    r.start_incoming_file(total_length=len(raw), offset=0, base64_framed=True)
    p1 = r.feed(framed[:20])
    assert p1.binary_chunks == []
    assert p1.text == ""
    p2 = r.feed(framed[20:] + b"6 <QSYR>")
    assert p2.binary_chunks == [raw]
    assert p2.text == "6 <QSYR>"
    assert r.file_incoming is False
    assert r.file_base64_mode is False

    # Invalid base64 is ignored safely; unframed <SFB><b64> fallback also decodes cleanly
    r.start_incoming_file(total_length=4, offset=0, base64_framed=True)
    p_bad = r.feed(b"10 <SFB>***!!")
    assert p_bad.binary_chunks == []
    p_unframed = r.feed(b"<SFB>" + base64.b64encode(b"TEST") + b"<SFOK>")
    assert p_unframed.binary_chunks == [b"TEST"]
    assert p_unframed.text == "<SFOK>"
    assert r.file_incoming is False


def test_split_unicode_utf16_length_framed_packets_and_concatenation() -> None:
    """Verifies split multi-byte UTF-8 characters (BMP & SMP surrogate pairs) inside UTF-16 framed VarAC packets stay aligned."""
    from xarac.protocol_tags import utf16_code_unit_len

    r = StreamReassembler()

    # Live-captured KH7JF <INFO> (224 UTF-16 code units, 226 UTF-8 bytes) split mid-'°' + trailing '5 <AWQ>'
    kh7jf_body = (
        "<NAME:Jeff><QTH:Ewa Beach, HI><LOC:BL01XH><EM:kh7jf@icloud.com>\r\n"
        "<GPS:21°18.95671 N 158°02.19501 W>\r\n"
        "RIG: IC-718/IC-880 HF/2m Cluster\r\nPWR: 60W\r\nANT: EFHW\r\n"
        "AGE: 63\r\nPROFESSION: Retired\r\nHOBBIES: Licensed since the late 80's."
    )
    kh7jf_u16 = utf16_code_unit_len(kh7jf_body)
    assert kh7jf_u16 == 224
    raw = f"{kh7jf_u16} {kh7jf_body}5 <AWQ>".encode("utf-8")
    deg_idx = raw.index(b"\xc2\xb0")
    p1 = r.feed(raw[: deg_idx + 1])  # Splits right inside 2-byte '°'
    assert p1.text == ""
    assert r.last_utf8_arr == b"\xc2"
    p2 = r.feed(raw[deg_idx + 1 :])
    assert p2.text == f"{kh7jf_u16} {kh7jf_body}5 <AWQ>"
    assert r.last_utf8_arr == b""

    # Split 3-byte UTF-8 BMP em-dash '—' (0xE2 0x80 0x94) inside a UTF-16 framed <SM> VMail
    vm_body = "<SM><SBJ:Hi><MSG:Wait — ok>"
    vm_u16 = utf16_code_unit_len(vm_body)
    assert vm_u16 == 27 and len(vm_body.encode("utf-8")) == 29
    vm_raw = f"{vm_u16} {vm_body}".encode("utf-8")
    em_idx = vm_raw.index(b"\xe2\x80\x94")
    assert r.feed(vm_raw[: em_idx + 2]).text == ""
    assert r.feed(vm_raw[em_idx + 2 :]).text == f"{vm_u16} {vm_body}"

    # Split 4-byte UTF-8 SMP surrogate-pair emoji '📡' (U+1F4E1 -> 2 UTF-16 code units, 4 UTF-8 bytes) + concatenated frame
    smp_body = "<SM><SBJ:DX><MSG:Hi 📡!>"
    smp_u16 = utf16_code_unit_len(smp_body)
    assert smp_u16 == 24 and len(smp_body) == 23 and len(smp_body.encode("utf-8")) == 26
    smp_raw = f"{smp_u16} {smp_body}5 <AWQ>".encode("utf-8")
    emoji_idx = smp_raw.index("📡".encode("utf-8"))
    assert r.feed(smp_raw[: emoji_idx + 2]).text == ""
    assert len(r.last_utf8_arr) == 2
    assert r.feed(smp_raw[emoji_idx + 2 :]).text == f"{smp_u16} {smp_body}5 <AWQ>"
    assert r.last_utf8_arr == b""
