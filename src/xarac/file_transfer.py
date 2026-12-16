"""File Transfer (<SF:>, <SFRD>, <SFB>, <SFOK>), Image Shrinker, and BBS Server."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import os
import re
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from xarac.config import StationConfig

if TYPE_CHECKING:
    from xarac.s3_store import XaracObjectStore

VARAC_GZIP_SUFFIX = ".VarAC_gzip"
# Safe raster extensions that may be displayed inline (`Content-Disposition: inline`).
# `.svg` is intentionally excluded from inline rendering to prevent script execution from untrusted RX files.
SAFE_INLINE_IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def is_safe_inline_raster_image(filename: str) -> bool:
    ext = os.path.splitext(str(filename or "").strip().lower())[1]
    return ext in SAFE_INLINE_IMAGE_EXTS


def sanitize_filename(name: str) -> str:
    """Prevents path traversal by stripping directory components while preserving safe filenames."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    cleaned = "".join(c for c in base if c.isalnum() or c in ("-", "_", ".", " ")).strip()
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    return cleaned or "file.bin"


@dataclass
class TransferItem:
    direction: str  # TX | RX
    filename: str
    size: int
    offset: int = 0
    bytes_transferred: int = 0
    status: str = "PENDING"  # PENDING | SIZE_GATE | READY | STREAMING | COMPLETED | ABORTED | ERROR
    is_inline_image: bool = False
    saved_path: str = ""
    raw_bytes: bytes = b""
    expected_md5: str = ""
    compressed_gzip: bool = False
    base64_framed: bool = False


class FileTransferAndBbsEngine:
    """Handles VarAC binary file transfers, Incoming File Size Gate, Image Shrinker & BBS."""

    EMPTY_BBS_SENTINELS: frozenset[str] = frozenset({"no file", "no files", "none", "empty"})

    def __init__(self, config: StationConfig, object_store: XaracObjectStore | None = None) -> None:
        self.config = config
        self.object_store = object_store
        self.files_dir = os.path.join(self.config.data_dir, "files")
        self.bbs_dir = os.path.join(self.config.data_dir, "bbs")
        os.makedirs(self.files_dir, exist_ok=True)
        os.makedirs(self.bbs_dir, exist_ok=True)
        self.active_tx: TransferItem | None = None
        self.active_rx: TransferItem | None = None
        self._rx_buf = bytearray()
        self.history: list[dict[str, Any]] = []
        self.remote_bbs_catalog: list[dict[str, Any]] = []

    def _resolve_files_path(self, filename: str) -> tuple[str, str]:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Invalid filename")
        safe_name = sanitize_filename(filename)
        files_root = os.path.realpath(self.files_dir)
        os.makedirs(files_root, exist_ok=True)
        dest = os.path.realpath(os.path.join(files_root, safe_name))
        if os.path.commonpath([files_root, dest]) != files_root or dest == files_root:
            raise ValueError("Invalid file path")
        return safe_name, dest

    def get_saved_file_path(self, filename: str) -> tuple[str, str] | None:
        """Returns `(safe_filename, absolute_path)` if the file exists locally or can be hydrated from S3."""
        try:
            safe_name, dest = self._resolve_files_path(filename)
        except ValueError:
            return None
        if not os.path.isfile(dest):
            if self.object_store is not None and self.object_store.is_enabled:
                if not self.object_store.hydrate_to_local("files", safe_name, dest):
                    return None
            else:
                return None
        return safe_name, dest

    def _save_file_copy(self, safe_name: str, raw_bytes: bytes) -> str:
        clean_name, dest = self._resolve_files_path(safe_name)
        tmp_path = os.path.join(os.path.dirname(dest), f".{clean_name}.tmp")
        try:
            with open(tmp_path, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp_path, dest)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        if self.object_store is not None and self.object_store.is_enabled:
            self.object_store.put_file("files", clean_name, raw_bytes)
        return dest

    def prepare_outbound_file(
        self,
        filename: str,
        raw_bytes: bytes,
        on_calling_freq: bool = False,
        offset: int = 0,
        is_inline_image: bool = False,
    ) -> tuple[str, TransferItem]:
        """Validates Calling Frequency restriction and creates VarAC v16.1.0 `<SF:name|size|md5>` header."""
        if on_calling_freq:
            raise ValueError("Sending files or images is prohibited while on the Calling Frequency (CF). Please QSY first.")
        safe_name = sanitize_filename(filename)
        saved_copy_path = self._save_file_copy(safe_name, raw_bytes)
        payload = raw_bytes
        wire_name = safe_name
        used_gzip = False
        if self.config.compress_files_before_send and not is_inline_image and not safe_name.endswith(VARAC_GZIP_SUFFIX):
            compressed = gzip.compress(raw_bytes, compresslevel=6)
            if len(compressed) < len(raw_bytes):
                payload = compressed
                wire_name = f"{safe_name}{VARAC_GZIP_SUFFIX}"
                used_gzip = True
        sliced = payload[offset:]
        md5_hex = hashlib.md5(sliced, usedforsecurity=False).hexdigest().upper()
        item = TransferItem(
            direction="TX",
            filename=safe_name,
            size=len(sliced),
            offset=offset,
            bytes_transferred=0,
            status="WAITING_SFRD",
            is_inline_image=bool(is_inline_image or is_safe_inline_raster_image(safe_name)),
            saved_path=saved_copy_path,
            raw_bytes=sliced,
            expected_md5=md5_hex,
            compressed_gzip=used_gzip,
            base64_framed=True,
        )
        self.active_tx = item
        header = f"<SF:{wire_name}|{len(sliced)}|{md5_hex}>"
        return header, item

    def build_sfb_chunks(self, chunk_size: int = 150) -> list[bytes]:
        """Splits the active outbound file into VarAC v16.1.0 length-prefixed Base64 `<SFB>` packets."""
        if self.active_tx is None:
            return []
        self.active_tx.status = "STREAMING"
        data = self.active_tx.raw_bytes
        packets: list[bytes] = []
        for i in range(0, len(data), chunk_size):
            part = data[i : i + chunk_size]
            b64_part = base64.b64encode(part).decode("ascii")
            body = f"<SFB>{b64_part}"
            packets.append(f"{len(body)} {body}".encode("ascii"))
            self.active_tx.bytes_transferred += len(part)
        return packets

    def complete_outbound(self, ok: bool = True) -> dict[str, Any]:
        if self.active_tx is None:
            return {}
        self.active_tx.status = "COMPLETED" if ok else "ERROR"
        rec = self._to_record(self.active_tx)
        self.history.append(rec)
        self.active_tx = None
        return rec

    def handle_incoming_offer(
        self,
        filename: str,
        size: int,
        offset: int = 0,
        *,
        expected_md5: str = "",
        base64_framed: bool = False,
    ) -> tuple[str, TransferItem]:
        """Handles incoming `<SF:...>` offer and checks Incoming File Size Gate."""
        is_gzip = filename.endswith(VARAC_GZIP_SUFFIX)
        display_name = filename[: -len(VARAC_GZIP_SUFFIX)] if is_gzip else filename
        safe_name = sanitize_filename(display_name)
        is_img = safe_name.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg"))
        self._rx_buf = bytearray()
        needs_approval = size > self.config.incoming_file_size_limit
        status = "SIZE_GATE" if needs_approval else "READY"
        item = TransferItem(
            direction="RX",
            filename=safe_name,
            size=size,
            offset=offset,
            bytes_transferred=0,
            status=status,
            is_inline_image=is_img,
            expected_md5=expected_md5.strip().upper(),
            compressed_gzip=is_gzip,
            base64_framed=base64_framed,
        )
        self.active_rx = item
        reply_tag = "" if needs_approval else "<SFRD>"
        return reply_tag, item

    def respond_size_gate(self, accept: bool) -> str:
        if self.active_rx is None:
            return "<SFAB>"
        if accept:
            self.active_rx.status = "READY"
            return "<SFRD>"
        self.active_rx.status = "ABORTED"
        self.history.append(self._to_record(self.active_rx))
        self.active_rx = None
        return "<SFAB>"

    def _safe_decompress(self, raw_wire: bytes, *, prefer_gzip: bool) -> tuple[bool, bytes]:
        """Decompresses incoming payloads with a decompression-bomb size cap.

        When `prefer_gzip=True` (explicit `.VarAC_gzip` suffix), corrupt gzip data fails hard (`False`)
        so `<SFFA>` is sent. When `prefer_gzip=False`, opportunistic gzip/zlib decompression falls
        back cleanly to returning uncompressed raw bytes `(True, raw_wire)`.
        """
        max_out = max(self.BBS_MAX_UPLOAD_BYTES, self.config.incoming_file_size_limit * 20)
        if prefer_gzip or raw_wire.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw_wire)) as gz:
                    out = gz.read(max_out + 1)
                if len(out) > max_out:
                    return False, b""
                return True, out
            except (OSError, EOFError, zlib.error):
                if prefer_gzip:
                    return False, b""
        try:
            decomp = zlib.decompressobj()
            out = decomp.decompress(raw_wire, max_out + 1) + decomp.flush()
            if len(out) > max_out or decomp.unconsumed_tail:
                return False, b""
            return True, out
        except zlib.error:
            return True, raw_wire

    def append_incoming_chunk(self, chunk: bytes) -> tuple[bool, str, dict[str, Any] | None]:
        """Appends decoded `<SFB>` chunk bytes, verifies MD5/decompression, and saves on completion."""
        if self.active_rx is None:
            return False, "", None
        self.active_rx.status = "STREAMING"
        self._rx_buf.extend(chunk)
        self.active_rx.bytes_transferred = len(self._rx_buf)
        if len(self._rx_buf) >= self.active_rx.size:
            raw_wire = bytes(self._rx_buf[: self.active_rx.size])
            ok_decomp, raw_final = self._safe_decompress(raw_wire, prefer_gzip=self.active_rx.compressed_gzip)
            if not ok_decomp:
                self.active_rx.status = "ERROR"
                rec = self._to_record(self.active_rx)
                self.history.append(rec)
                self.active_rx = None
                self._rx_buf.clear()
                return True, "<SFFA>", rec
            if self.active_rx.expected_md5:
                md5_wire = hashlib.md5(raw_wire, usedforsecurity=False).hexdigest().upper()
                md5_plain = hashlib.md5(raw_final, usedforsecurity=False).hexdigest().upper()
                if self.active_rx.expected_md5 not in (md5_wire, md5_plain):
                    self.active_rx.status = "ERROR"
                    rec = self._to_record(self.active_rx)
                    self.history.append(rec)
                    self.active_rx = None
                    self._rx_buf.clear()
                    return True, "<SFFA>", rec
            dest_path = self._save_file_copy(self.active_rx.filename, raw_final)
            self.active_rx.size = len(raw_final)
            self.active_rx.saved_path = dest_path
            self.active_rx.status = "COMPLETED"
            rec = self._to_record(self.active_rx)
            self.history.append(rec)
            self.active_rx = None
            self._rx_buf.clear()
            return True, "<SFOK>", rec
        return False, "", None

    def abort_all(self) -> str:
        for item in (self.active_tx, self.active_rx):
            if item is not None:
                item.status = "ABORTED"
                self.history.append(self._to_record(item))
        self.active_tx = None
        self.active_rx = None
        self._rx_buf.clear()
        return "<SFAB>"

    # --- Built-In Image Shrinker ---
    def preview_shrunk_image(
        self,
        filename: str,
        content_base64: str,
        max_width: int = 320,
        max_height: int = 240,
        quality: int = 60,
        current_bitrate_bps: int = 365,
    ) -> dict[str, Any]:
        raw = base64.b64decode(content_base64)
        ratio = max(0.15, min(1.0, (quality / 100.0) * min(max_width / 640.0, max_height / 480.0, 1.0)))
        target_len = max(128, int(len(raw) * ratio))
        shrunk_bytes = raw[:target_len] if len(raw) > target_len else raw
        bps = max(50, current_bitrate_bps)
        est_seconds = round((len(shrunk_bytes) * 8) / bps, 1)
        orig_len = len(raw)
        shrunk_len = len(shrunk_bytes)
        reduction_pct = round(((orig_len - shrunk_len) / orig_len) * 100.0, 1) if orig_len > 0 else 0.0
        return {
            "filename": sanitize_filename(filename),
            "original_size_bytes": orig_len,
            "shrunk_size_bytes": shrunk_len,
            "original_size": orig_len,
            "shrunk_size": shrunk_len,
            "reduction_pct": reduction_pct,
            "estimated_tx_seconds": est_seconds,
            "quality": quality,
            "dimensions": f"{max_width}x{max_height}",
            "shrunk_base64": base64.b64encode(shrunk_bytes).decode("ascii"),
        }

    # --- BBS File Server ---
    BBS_MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB safety limit

    def _resolve_bbs_path(self, filename: str) -> tuple[str, str]:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Invalid BBS filename")
        safe_name = sanitize_filename(filename)
        bbs_root = os.path.realpath(self.bbs_dir)
        os.makedirs(bbs_root, exist_ok=True)
        dest = os.path.realpath(os.path.join(bbs_root, safe_name))
        if os.path.commonpath([bbs_root, dest]) != bbs_root or dest == bbs_root:
            raise ValueError("Invalid BBS path")
        return safe_name, dest

    def list_local_bbs_files(self) -> list[dict[str, Any]]:
        os.makedirs(self.bbs_dir, exist_ok=True)
        by_name: dict[str, dict[str, Any]] = {}
        if self.object_store is not None and self.object_store.is_enabled:
            for obj in self.object_store.list_files("bbs"):
                fname = str(obj["filename"])
                size = int(obj["size"])
                mtime_ts = float(obj.get("mtime") or 0.0)
                mtime = (
                    datetime.fromtimestamp(mtime_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                    if mtime_ts > 0
                    else str(obj.get("last_modified") or "")[:16].replace("T", " ")
                )
                by_name[fname] = {
                    "filename": fname,
                    "size": size,
                    "modified": mtime,
                    "estimated_tx_sec_365bps": round((size * 8) / 365.0, 1),
                }
        for entry in sorted(os.listdir(self.bbs_dir)):
            full = os.path.join(self.bbs_dir, entry)
            if os.path.isfile(full) and not entry.startswith("."):
                st = os.stat(full)
                mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                est_tx_sec = round((st.st_size * 8) / 365.0, 1)
                by_name.setdefault(
                    entry,
                    {
                        "filename": entry,
                        "size": st.st_size,
                        "modified": mtime,
                        "estimated_tx_sec_365bps": est_tx_sec,
                    },
                )
        return [by_name[k] for k in sorted(by_name.keys())]

    def save_local_bbs_file(
        self,
        filename: str,
        raw_bytes: bytes,
        overwrite: bool = True,
        max_size_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Safely writes an uploaded file into the sandboxed BBS directory and syncs to S3 when enabled."""
        limit = self.BBS_MAX_UPLOAD_BYTES if max_size_bytes is None else int(max_size_bytes)
        if not raw_bytes:
            raise ValueError("Uploaded file is empty")
        if len(raw_bytes) > limit:
            raise ValueError(f"File exceeds maximum BBS upload size ({limit} bytes)")
        safe_name, dest = self._resolve_bbs_path(filename)
        if not overwrite:
            if os.path.exists(dest):
                raise ValueError(f"BBS file '{safe_name}' already exists")
            if self.object_store is not None and self.object_store.is_enabled and self.object_store.exists("bbs", safe_name):
                raise ValueError(f"BBS file '{safe_name}' already exists")
        tmp_path = os.path.join(os.path.dirname(dest), f".{safe_name}.tmp")
        try:
            with open(tmp_path, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp_path, dest)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        if self.object_store is not None and self.object_store.is_enabled:
            self.object_store.put_file("bbs", safe_name, raw_bytes)
        st = os.stat(dest)
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        return {
            "filename": safe_name,
            "size": st.st_size,
            "modified": mtime,
            "estimated_tx_sec_365bps": round((st.st_size * 8) / 365.0, 1),
        }

    def delete_local_bbs_file(self, filename: str) -> bool:
        """Deletes a file from the sandboxed BBS directory and S3 when enabled."""
        try:
            safe_name, dest = self._resolve_bbs_path(filename)
        except ValueError:
            return False
        existed = False
        if os.path.isfile(dest):
            os.remove(dest)
            existed = True
        if self.object_store is not None and self.object_store.is_enabled:
            if not existed:
                existed = self.object_store.exists("bbs", safe_name)
            if existed:
                self.object_store.delete_file("bbs", safe_name)
        return existed

    def get_local_bbs_file_path(self, filename: str) -> tuple[str, str] | None:
        """Returns `(safe_filename, absolute_path)` if the BBS file exists locally or in S3."""
        try:
            safe_name, dest = self._resolve_bbs_path(filename)
        except ValueError:
            return None
        if not os.path.isfile(dest):
            if self.object_store is not None and self.object_store.is_enabled:
                if not self.object_store.hydrate_to_local("bbs", safe_name, dest):
                    return None
            else:
                return None
        return safe_name, dest

    def build_bbs_list_wire_response(self) -> str:
        if not self.config.bbs_enabled:
            return "<BLJ>"
        files = self.list_local_bbs_files()
        if not files:
            return "<BL:No file>"
        encoded = "\r\n".join(f"{f['filename']}|{str(f['modified'])[:10]}|{f['size']}" for f in files) + "\r\n"
        return f"<BL:{encoded}>"

    def parse_remote_bbs_list(self, wire_value: str) -> list[dict[str, Any]]:
        """Parses VarAC v16.1.0 `\r\n`-delimited `name|YYYY-MM-DD|size` and legacy `;`-delimited catalogs."""
        catalog: list[dict[str, Any]] = []
        for row in re.split(r"[\r\n;]+", wire_value):
            cleaned = row.strip()
            if not cleaned:
                continue
            parts = [p.strip() for p in cleaned.split("|")]
            fname = parts[0]
            if not fname or (len(parts) == 1 and fname.lower() in self.EMPTY_BBS_SENTINELS):
                continue
            if len(parts) >= 3 and parts[2].isdigit() and not parts[1].isdigit():
                # VarAC v16.1.0 wire order: `filename|YYYY-MM-DD|size_bytes`
                fmod = parts[1]
                fsize = int(parts[2])
            elif len(parts) > 1 and parts[1].isdigit():
                # Legacy order: `filename|size_bytes|date`
                fsize = int(parts[1])
                fmod = parts[2] if len(parts) > 2 else ""
            else:
                fsize = 0
                fmod = parts[1] if len(parts) > 1 else ""
            catalog.append({"filename": fname, "size": fsize, "modified": fmod})
        self.remote_bbs_catalog = catalog
        return catalog

    def handle_bbs_get_request(self, filename: str) -> tuple[bool, str, bytes]:
        if not self.config.bbs_enabled or "/" in filename or "\\" in filename or ".." in filename:
            return False, "<BGJ>", b""
        resolved = self.get_local_bbs_file_path(filename)
        if resolved is None:
            return False, "<BGJ>", b""
        safe_name, full = resolved
        with open(full, "rb") as f:
            data = f.read()
        return True, safe_name, data

    @staticmethod
    def _to_record(item: TransferItem) -> dict[str, Any]:
        return {
            "direction": item.direction,
            "filename": item.filename,
            "size": item.size,
            "offset": item.offset,
            "bytes_transferred": item.bytes_transferred,
            "status": item.status,
            "is_inline_image": item.is_inline_image,
            "saved_path": item.saved_path,
        }
