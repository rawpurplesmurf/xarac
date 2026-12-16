"""UTF-8 multi-packet boundary reassembler and binary <SFB> chunk multiplexer."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import re


from xarac.protocol_tags import utf16_code_unit_len

TAG_SEND_FILE_PACKET = b"<SFB>"
_WIRE_FRAME_HEADER_RE = re.compile(rb"^(\d{1,5}) ")
_WIRE_FRAME_HEADER_STR_RE = re.compile(r"^(\d{1,5}) ")
_B64_TOKEN_RE = re.compile(rb"[A-Za-z0-9+/=\r\n]+")
_MAX_BUFFERED_TEXT_FRAME_BYTES = 16384


def _take_up_to_utf16_units(text: str, max_units: int) -> int:
    """Returns the end character index consuming up to `max_units` UTF-16 code units."""
    if max_units <= 0:
        return 0
    acc = 0
    idx = 0
    n = len(text)
    while idx < n and acc < max_units:
        step = 2 if ord(text[idx]) > 0xFFFF else 1
        if acc + step > max_units and idx > 0:
            break
        acc += step
        idx += 1
    return idx


@dataclass
class ReassembledPacket:
    text: str = ""
    binary_chunks: list[bytes] = field(default_factory=list)


class StreamReassembler:
    """Reassembles VARA Data (:8301) stream bytes across packet boundaries.

    Handles `last_utf8_arr` multi-byte UTF-8 reassembly, `<utf16_len> <payload>` partial text frame buffering,
    and `file_incoming` / `<SFB>` packet multiplexing for VarAC v16.1.0 VARA data streams.
    """

    def __init__(self) -> None:
        self.last_utf8_arr: bytes = b""
        self.file_incoming: bool = False
        self.file_base64_mode: bool = False
        self.incoming_message_length: int = 0
        self.incoming_message_position: int = 0
        self._pending_frame_header: bytes = b""
        self._pending_frame_expected_len: int = 0
        self._pending_frame_body: bytearray = bytearray()
        self._pending_text_header: str = ""
        self._pending_text_expected_units: int = 0
        self._pending_text_body: str = ""

    def reset(self) -> None:
        self.last_utf8_arr = b""
        self.file_incoming = False
        self.file_base64_mode = False
        self.incoming_message_length = 0
        self.incoming_message_position = 0
        self._pending_frame_header = b""
        self._pending_frame_expected_len = 0
        self._pending_frame_body.clear()
        self._pending_text_header = ""
        self._pending_text_expected_units = 0
        self._pending_text_body = ""

    def start_incoming_file(self, total_length: int, offset: int = 0, *, base64_framed: bool = False) -> None:
        self.file_incoming = True
        self.file_base64_mode = bool(base64_framed)
        self.incoming_message_length = max(0, int(total_length))
        self.incoming_message_position = max(0, int(offset))

    def stop_incoming_file(self) -> None:
        self.file_incoming = False
        self.file_base64_mode = False
        self.incoming_message_length = 0
        self.incoming_message_position = 0

    def _append_decoded_b64_chunk(self, b64_payload: bytes, result: ReassembledPacket) -> None:
        cleaned = b"".join(b64_payload.split())
        if not cleaned:
            return
        try:
            decoded = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            return
        if not decoded:
            return
        if self.incoming_message_length > 0:
            remaining = max(0, self.incoming_message_length - self.incoming_message_position)
            decoded = decoded[:remaining]
        if decoded:
            result.binary_chunks.append(decoded)
            self.incoming_message_position += len(decoded)
        if self.incoming_message_length > 0 and self.incoming_message_position >= self.incoming_message_length:
            self.file_incoming = False
            self.file_base64_mode = False

    def feed(self, raw_data: bytes) -> ReassembledPacket:
        result = ReassembledPacket()
        if not raw_data:
            return result

        # VarAC v16.1.0 length-prefixed Base64 `<SFB>` file chunks (e.g. `93 <SFB><88_b64_chars>`)
        if self.file_incoming and self.file_base64_mode:
            buffered = self._buffer_split_wire_frames(raw_data)
            if not buffered:
                return result
            text_parts = bytearray()
            buf = buffered
            while buf:
                m = _WIRE_FRAME_HEADER_RE.match(buf)
                if m:
                    frame_len = int(m.group(1))
                    hdr = m.group(0)
                    body = buf[len(hdr) :]
                    if 0 < frame_len <= _MAX_BUFFERED_TEXT_FRAME_BYTES and len(body) >= frame_len:
                        frame_body = body[:frame_len]
                        buf = body[frame_len:]
                        if frame_body.startswith(TAG_SEND_FILE_PACKET):
                            self._append_decoded_b64_chunk(frame_body[len(TAG_SEND_FILE_PACKET) :], result)
                            continue
                        text_parts.extend(hdr)
                        text_parts.extend(frame_body)
                        continue
                idx = buf.find(TAG_SEND_FILE_PACKET)
                if idx != -1:
                    if idx > 0:
                        text_parts.extend(buf[:idx])
                    after = buf[idx + len(TAG_SEND_FILE_PACKET) :]
                    m_b64 = _B64_TOKEN_RE.match(after)
                    if m_b64:
                        self._append_decoded_b64_chunk(m_b64.group(0), result)
                        buf = after[m_b64.end() :]
                        continue
                text_parts.extend(buf)
                break
            if text_parts:
                result.text += self._decode_utf8_with_carry(bytes(text_parts))
            return result

        # Check for binary <SFB> file transfer chunks embedded in or dominating the packet
        if self.file_incoming or TAG_SEND_FILE_PACKET in raw_data:
            idx = raw_data.find(TAG_SEND_FILE_PACKET)
            if idx != -1:
                prefix = raw_data[:idx]
                if prefix:
                    result.text += self._decode_utf8_with_carry(prefix)
                payload = raw_data[idx + len(TAG_SEND_FILE_PACKET) :]
                if self.file_incoming and self.incoming_message_length > 0:
                    remaining = self.incoming_message_length - self.incoming_message_position
                    chunk = payload[:remaining]
                    remainder = payload[remaining:]
                else:
                    chunk = payload
                    remainder = b""
                if chunk:
                    result.binary_chunks.append(chunk)
                    self.incoming_message_position += len(chunk)
                if self.file_incoming and self.incoming_message_position >= self.incoming_message_length:
                    self.file_incoming = False
                if remainder:
                    result.text += self._decode_utf8_with_carry(remainder)
                return result
            if self.file_incoming:
                remaining = self.incoming_message_length - self.incoming_message_position
                chunk = raw_data[:remaining]
                remainder = raw_data[remaining:]
                if chunk:
                    result.binary_chunks.append(chunk)
                    self.incoming_message_position += len(chunk)
                if self.incoming_message_position >= self.incoming_message_length:
                    self.file_incoming = False
                if remainder:
                    result.text += self._decode_utf8_with_carry(remainder)
                return result

        decoded = self._decode_utf8_with_carry(raw_data)
        result.text = self._buffer_split_wire_frames_text(decoded)
        return result

    def _buffer_split_wire_frames_text(self, text: str) -> str:
        """Buffers split `<utf16_len> <payload>` VarAC tag/table frames across TCP/VARA packets."""
        if not text:
            return ""
        out: list[str] = []
        buf = text
        while buf:
            if self._pending_text_expected_units > 0:
                cur_units = utf16_code_unit_len(self._pending_text_body)
                need = self._pending_text_expected_units - cur_units
                take_end = _take_up_to_utf16_units(buf, need)
                self._pending_text_body += buf[:take_end]
                buf = buf[take_end:]
                if utf16_code_unit_len(self._pending_text_body) < self._pending_text_expected_units:
                    break
                out.append(self._pending_text_header)
                out.append(self._pending_text_body)
                self._pending_text_header = ""
                self._pending_text_expected_units = 0
                self._pending_text_body = ""
                continue

            m = _WIRE_FRAME_HEADER_STR_RE.match(buf)
            if not m:
                out.append(buf)
                break
            frame_units = int(m.group(1))
            hdr = m.group(0)
            body = buf[len(hdr) :]
            body_units = utf16_code_unit_len(body)
            if 0 < frame_units <= _MAX_BUFFERED_TEXT_FRAME_BYTES and body_units >= frame_units:
                take_end = _take_up_to_utf16_units(body, frame_units)
                out.append(hdr)
                out.append(body[:take_end])
                buf = body[take_end:]
                continue
            if (
                0 < frame_units <= _MAX_BUFFERED_TEXT_FRAME_BYTES
                and body_units < frame_units
                and (body.startswith("<") or body.startswith("de<") or body.startswith("["))
            ):
                self._pending_text_header = hdr
                self._pending_text_expected_units = frame_units
                self._pending_text_body = body
                break
            out.append(buf)
            break
        return "".join(out)

    def _buffer_split_wire_frames(self, data: bytes) -> bytes:
        """Buffers split ASCII `<len> <payload>` byte frames (used by Base64 `<SFB>` file mode)."""
        if not data:
            return b""
        out = bytearray()
        buf = data
        while buf:
            if self._pending_frame_expected_len > 0:
                need = self._pending_frame_expected_len - len(self._pending_frame_body)
                take = buf[:need]
                self._pending_frame_body.extend(take)
                buf = buf[len(take) :]
                if len(self._pending_frame_body) < self._pending_frame_expected_len:
                    break
                out.extend(self._pending_frame_header)
                out.extend(self._pending_frame_body)
                self._pending_frame_header = b""
                self._pending_frame_expected_len = 0
                self._pending_frame_body.clear()
                continue

            m = _WIRE_FRAME_HEADER_RE.match(buf)
            if not m:
                out.extend(buf)
                break
            frame_len = int(m.group(1))
            hdr = m.group(0)
            body = buf[len(hdr) :]
            if 0 < frame_len <= _MAX_BUFFERED_TEXT_FRAME_BYTES and len(body) >= frame_len:
                out.extend(hdr)
                out.extend(body[:frame_len])
                buf = body[frame_len:]
                continue
            if (
                0 < frame_len <= _MAX_BUFFERED_TEXT_FRAME_BYTES
                and len(body) < frame_len
                and (body.startswith(b"<") or body.startswith(b"de<") or body.startswith(b"["))
            ):
                self._pending_frame_header = hdr
                self._pending_frame_expected_len = frame_len
                self._pending_frame_body = bytearray(body)
                break
            out.extend(buf)
            break
        return bytes(out)

    def _decode_utf8_with_carry(self, data: bytes) -> str:
        combined = self.last_utf8_arr + data
        self.last_utf8_arr = b""
        if not combined:
            return ""

        # Inspect up to the last 3 bytes for an incomplete multi-byte UTF-8 sequence
        split_at = self._find_complete_utf8_boundary(combined)
        valid_bytes = combined[:split_at]
        self.last_utf8_arr = combined[split_at:]
        return valid_bytes.decode("utf-8", errors="replace")

    @staticmethod
    def _find_complete_utf8_boundary(buf: bytes) -> int:
        n = len(buf)
        if n == 0:
            return 0
        # Walk back up to 3 trailing bytes to check if a multi-byte sequence is still open
        for back in range(1, min(4, n + 1)):
            byte = buf[n - back]
            if (byte & 0x80) == 0x00:
                # Single-byte ASCII; everything up to the end is complete
                return n
            if (byte & 0xC0) == 0x80:
                # Continuation byte (10xxxxxx); keep walking back to find the lead byte
                continue
            # Lead byte found at index `n - back`
            if (byte & 0xE0) == 0xC0:
                expected_len = 2
            elif (byte & 0xF0) == 0xE0:
                expected_len = 3
            elif (byte & 0xF8) == 0xF0:
                expected_len = 4
            else:
                return n
            if back < expected_len:
                return n - back
            return n
        return n
