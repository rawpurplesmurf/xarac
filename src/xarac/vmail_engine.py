"""VMail Store-and-Forward, Templates loader, Relay Notifier (20-min throttle), Path Finder & Email Gateway."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import os
import re
import threading
import time
import uuid
from typing import Any

from xarac.config import StationConfig
from xarac.db import XaracDatabase, utc_now_iso
from xarac.kiss_engine import (
    COMPACT_PF_REPLY_RE,
    DIRECT_PF_REPLY_RE,
    VARAC_CODE_TO_BAND,
    build_pathfinder_direct_response_frame,
    build_pathfinder_request_frame,
    build_pathfinder_response_frame,
    build_vmail_relay_notification_frame,
)


FOLDER_INBOX = 1
FOLDER_SENT = 2
FOLDER_OUTBOX = 3
FOLDER_PARKING = 4
FOLDER_DRAFTS = 5

_VMAIL_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def _normalize_recipient_emails(raw_email: str) -> str:
    """Validates and normalizes one or more comma/semicolon-separated email addresses."""
    cleaned = (raw_email or "").strip()
    if not cleaned:
        return ""
    parts = [p.strip() for p in re.split(r"[,;]+", cleaned) if p.strip()]
    if not parts:
        raise ValueError("Invalid recipient email address.")
    for addr in parts:
        if not _VMAIL_EMAIL_RE.match(addr):
            raise ValueError("Invalid recipient email address.")
    return ",".join(parts)


def _format_vmail_wire_timestamp(raw_iso: str | datetime | None) -> str:
    """Formats a VMail timestamp into Windows VarAC's `<TME:YYYY-MM-DD HH:MM:SS>` UTC syntax."""
    if isinstance(raw_iso, datetime):
        dt = raw_iso if raw_iso.tzinfo is not None else raw_iso.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    text = str(raw_iso or "").strip()
    if text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_vmail_creation_iso(raw_ts: str | datetime | None) -> str:
    """Normalizes an incoming `<TME:...>` or ISO timestamp into canonical UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`)."""
    if isinstance(raw_ts, datetime):
        dt = raw_ts if raw_ts.tzinfo is not None else raw_ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(raw_ts or "").strip()
    if text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return utc_now_iso()


class VMailEngine:
    """Manages VMail folders, templates.ini, handshake sync, Relay Notifications, and Path Finder."""

    def __init__(self, config: StationConfig, db: XaracDatabase) -> None:
        self.config = config
        self.db = db
        self._relay_notify_timestamps: dict[str, float] = {}
        self._relay_notify_lock = threading.Lock()
        self.pathfinder_results: list[dict[str, Any]] = []
        self.last_pathfinder_target: str = ""
        # Rolling 90-second cache of overheard `^TARGET` queries `(ts, requester_base, target_base)`
        # so passively overheard `~NNBH` replies on air can be correlated to their target callsign.
        self._overheard_pf_queries: list[tuple[float, str, str]] = []

    def load_templates(self) -> list[dict[str, str]]:
        """Loads standard VMail form templates from `src/xarac/resources/templates.ini`."""
        tpl_path = os.path.join(os.path.dirname(__file__), "resources", "templates.ini")
        templates: list[dict[str, str]] = []
        if not os.path.isfile(tpl_path):
            return templates
        with open(tpl_path, encoding="utf-8") as f:
            for line in f:
                clean = line.strip()
                if not clean or clean.startswith("#") or "=" not in clean:
                    continue
                name, _, rest = clean.partition("=")
                if "|" in rest:
                    subj, _, body = rest.partition("|")
                else:
                    subj, body = name.strip(), rest
                templates.append(
                    {
                        "name": name.strip(),
                        "subject": subj.strip(),
                        "body": body.replace("[NL]", "\n"),
                    }
                )
        return templates

    def compose_vmail(
        self,
        to_callsign: str = "",
        subject: str = "(No Subject)",
        msg: str = "",
        via_callsign: str = "",
        recipient_email: str = "",
        folder_id: int = FOLDER_OUTBOX,
        attachment_name: str = "",
        attachment_base64: str = "",
        is_raw_email: bool = False,
        from_callsign: str | None = None,
    ) -> dict[str, Any]:
        clean_to = (to_callsign or "").strip().upper()
        clean_via = (via_callsign or "").strip().upper()
        clean_email = _normalize_recipient_emails(recipient_email)
        clean_subj = (subject or "").strip() or "(No Subject)"
        clean_msg = (msg or "").strip()

        if folder_id not in (FOLDER_INBOX, FOLDER_SENT, FOLDER_OUTBOX, FOLDER_PARKING, FOLDER_DRAFTS):
            raise ValueError("Invalid VMail folder_id.")
        if not clean_to and not clean_email:
            raise ValueError("Either destination callsign or recipient email is required.")
        if not clean_msg:
            raise ValueError("Message body is required.")

        guid = str(uuid.uuid4())
        now = utc_now_iso()
        sender = (from_callsign or self.config.callsign).upper()
        att_bytes = base64.b64decode(attachment_base64) if attachment_base64 else b""
        has_att = 1 if att_bytes and attachment_name else 0
        self.db.execute(
            """
            INSERT INTO vmail(guid, creation_time, sent_received_time, folder_id, from_callsign,
                              to_callsign, via_callsign, recipient_email, subject, msg,
                              read_status, has_attachment, attachment_size, is_raw_email)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                guid,
                now,
                now,
                folder_id,
                sender,
                clean_to,
                clean_via,
                clean_email,
                clean_subj,
                clean_msg,
                has_att,
                len(att_bytes),
                1 if is_raw_email else 0,
            ),
        )
        if has_att:
            self.db.execute(
                """
                INSERT INTO vmail_attachment(guid, vmail_guid, file_name, file_size, file_data, creation_time)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(uuid.uuid4()), guid, attachment_name, len(att_bytes), att_bytes, now),
            )
        row = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,)) or {}
        self._sync_station_stream_for_vmail(row)
        return row

    def _sync_station_stream_for_vmail(
        self,
        row: dict[str, Any] | None,
        *,
        status_override: str = "",
        partner_override: str = "",
        qso_guid: str = "",
        frequency_hz: int = 0,
        band: str = "",
    ) -> dict[str, Any] | None:
        if not row or not row.get("guid"):
            return None
        fid = int(row.get("folder_id") or 0)
        vguid = str(row["guid"])
        if fid == FOLDER_DRAFTS:
            self.db.delete_station_vmail_event(vguid)
            return None
        folder_labels = {
            FOLDER_INBOX: "Received",
            FOLDER_SENT: "Sent",
            FOLDER_OUTBOX: "Queued in Outbox",
            FOLDER_PARKING: "Parked",
        }
        recip_email = str(row.get("recipient_email") or "").strip()
        is_email_gw = bool(recip_email)
        direction = "rx" if fid in (FOLDER_INBOX, FOLDER_PARKING) else "tx"
        sender = str(row.get("from_callsign") or self.config.callsign).strip().upper()
        to_call = str(row.get("to_callsign") or "").strip().upper()
        via_call = str(row.get("via_callsign") or "").strip().upper()
        partner = (
            partner_override.strip().upper()
            if partner_override.strip()
            else (sender if direction == "rx" else (via_call or to_call or recip_email.upper() or "EMAIL-GW"))
        )
        subj = str(row.get("subject") or "(No Subject)").strip() or "(No Subject)"
        raw_msg = str(row.get("msg") or "").strip().replace("\r\n", " ").replace("\n", " ")
        snippet = (raw_msg[:157] + "...") if len(raw_msg) > 160 else raw_msg
        status_lbl = status_override or folder_labels.get(fid, "VMail")
        dest_note = f" -> {recip_email}" if recip_email else (f" -> {to_call}" if to_call else "")
        body_text = f"[{status_lbl}{dest_note}] {snippet}" if snippet else f"[{status_lbl}{dest_note}]"
        read_status = int(row.get("read_status") or 0) if fid == FOLDER_INBOX else 1
        return self.db.upsert_station_vmail_event(
            vmail_guid=vguid,
            partner_callsign=partner,
            sender_callsign=sender,
            direction=direction,
            is_email_gw=is_email_gw,
            subject=subj,
            body=body_text,
            read_status=read_status,
            qso_guid=qso_guid,
            frequency_hz=frequency_hz,
            band=band,
            snr=str(row.get("snr") or ""),
        )

    def list_vmails(self, folder_id: int | None = None) -> list[dict[str, Any]]:
        if folder_id is not None:
            return self.db.query_all(
                "SELECT * FROM vmail WHERE folder_id = ? "
                "ORDER BY COALESCE(NULLIF(sent_received_time, ''), creation_time) DESC, id DESC",
                (folder_id,),
            )
        return self.db.query_all(
            "SELECT * FROM vmail "
            "ORDER BY COALESCE(NULLIF(sent_received_time, ''), creation_time) DESC, id DESC"
        )

    def get_folder_counts(self) -> dict[str, int]:
        rows = self.db.query_all(
            """
            SELECT folder_id,
                   COUNT(*) AS total,
                   SUM(CASE WHEN COALESCE(read_status, 0) = 0 THEN 1 ELSE 0 END) AS unread
            FROM vmail
            GROUP BY folder_id
            """
        )
        totals: dict[int, int] = {}
        unreads: dict[int, int] = {}
        for row in rows:
            fid = int(row["folder_id"])
            totals[fid] = int(row["total"] or 0)
            unreads[fid] = int(row["unread"] or 0)
        return {
            "inbox": totals.get(FOLDER_INBOX, 0),
            "unread_inbox": unreads.get(FOLDER_INBOX, 0),
            "sent": totals.get(FOLDER_SENT, 0),
            "outbox": totals.get(FOLDER_OUTBOX, 0),
            "parking": totals.get(FOLDER_PARKING, 0),
            "drafts": totals.get(FOLDER_DRAFTS, 0),
        }

    def mark_vmail_read(self, guid: str, is_read: bool = True) -> bool:
        cur = self.db.execute(
            "UPDATE vmail SET read_status = ? WHERE guid = ?",
            (1 if is_read else 0, guid),
        )
        if cur.rowcount > 0:
            self.db.mark_station_vmail_read(guid, is_read=is_read)
        return cur.rowcount > 0

    def mark_all_inbox_read(self) -> int:
        cur = self.db.execute(
            "UPDATE vmail SET read_status = 1 WHERE folder_id = ? AND COALESCE(read_status, 0) = 0",
            (FOLDER_INBOX,),
        )
        self.db.execute(
            "UPDATE station_stream SET read_status = 1 WHERE category IN ('vmail', 'email_gw') AND direction = 'rx' AND COALESCE(read_status, 0) = 0"
        )
        return int(cur.rowcount or 0)

    def update_vmail(
        self,
        guid: str,
        *,
        to_callsign: str | None = None,
        via_callsign: str | None = None,
        recipient_email: str | None = None,
        subject: str | None = None,
        msg: str | None = None,
        folder_id: int | None = None,
        is_raw_email: bool | None = None,
    ) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,))
        if not row:
            return None
        current_folder = int(row["folder_id"])
        if current_folder not in (FOLDER_OUTBOX, FOLDER_DRAFTS):
            raise ValueError("Only Outbox and Draft VMails can be edited.")

        next_folder = current_folder if folder_id is None else int(folder_id)
        if next_folder not in (FOLDER_OUTBOX, FOLDER_DRAFTS):
            raise ValueError("Edited VMails can only be placed in Outbox (3) or Drafts (5).")

        next_to = (row.get("to_callsign") or "") if to_callsign is None else to_callsign.strip().upper()
        next_via = (row.get("via_callsign") or "") if via_callsign is None else via_callsign.strip().upper()
        next_email = (row.get("recipient_email") or "") if recipient_email is None else _normalize_recipient_emails(recipient_email)
        next_subj = (row.get("subject") or "") if subject is None else (subject.strip() or "(No Subject)")
        next_msg = (row.get("msg") or "") if msg is None else msg.strip()
        next_raw_email = int(row.get("is_raw_email") or 0) if is_raw_email is None else (1 if is_raw_email else 0)

        if not next_to and not next_email:
            raise ValueError("Either destination callsign or recipient email is required.")
        if not next_msg:
            raise ValueError("Message body is required.")

        self.db.execute(
            """
            UPDATE vmail
            SET to_callsign = ?, via_callsign = ?, recipient_email = ?, subject = ?, msg = ?,
                folder_id = ?, is_raw_email = ?, sent_received_time = ?
            WHERE guid = ?
            """,
            (
                next_to,
                next_via,
                next_email,
                next_subj,
                next_msg,
                next_folder,
                next_raw_email,
                utc_now_iso(),
                guid,
            ),
        )
        updated = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,))
        self._sync_station_stream_for_vmail(updated)
        return updated

    def delete_vmail(self, guid: str) -> bool:
        self.db.execute("DELETE FROM vmail_attachment WHERE vmail_guid = ?", (guid,))
        self.db.delete_vmail_delivery_job(guid)
        cur = self.db.execute("DELETE FROM vmail WHERE guid = ?", (guid,))
        self.db.delete_station_vmail_event(guid)
        return cur.rowcount > 0

    def get_waiting_vmails_for_partner(
        self,
        partner_callsign: str,
        partner_allows_parking: bool = False,
        partner_allows_email_gw: bool = False,
    ) -> list[dict[str, Any]]:
        call = partner_callsign.split("/")[0].split("-")[0].upper()
        direct = self.db.query_all(
            "SELECT * FROM vmail WHERE folder_id IN (?, ?) AND to_callsign = ? ORDER BY id ASC",
            (FOLDER_OUTBOX, FOLDER_PARKING, call),
        )
        results: list[dict[str, Any]] = []
        seen_guids: set[str] = set()
        for row in direct:
            guid = str(row["guid"])
            has_email = bool(str(row.get("recipient_email") or "").strip())
            if has_email and not partner_allows_email_gw:
                continue
            if guid not in seen_guids:
                results.append(row)
                seen_guids.add(guid)

        via = self.db.query_all(
            "SELECT * FROM vmail WHERE folder_id = ? AND via_callsign = ? ORDER BY id ASC",
            (FOLDER_OUTBOX, call),
        )
        for row in via:
            guid = str(row["guid"])
            if guid in seen_guids:
                continue
            has_email = bool(str(row.get("recipient_email") or "").strip())
            has_to = bool(str(row.get("to_callsign") or "").strip())
            if (has_email and partner_allows_email_gw) or (has_to and partner_allows_parking):
                results.append(row)
                seen_guids.add(guid)

        if partner_allows_email_gw:
            unassigned_email = self.db.query_all(
                """
                SELECT * FROM vmail
                WHERE folder_id = ?
                  AND TRIM(COALESCE(to_callsign, '')) = ''
                  AND TRIM(COALESCE(via_callsign, '')) = ''
                  AND TRIM(COALESCE(recipient_email, '')) != ''
                ORDER BY id ASC
                """,
                (FOLDER_OUTBOX,),
            )
            for row in unassigned_email:
                guid = str(row["guid"])
                if guid not in seen_guids:
                    results.append(row)
                    seen_guids.add(guid)

        return results

    def build_outbound_vmail_wire_frames(self, vmail_row: dict[str, Any], is_park: bool = False) -> list[str]:
        """Builds a single VarAC v16.1.0 `<SM>` VMail frame verified against live 20 m captures.

        - Direct VMail (`KK6QMS`): `<SM><SBJ:...><MSG:...>`
        - Parked/Relayed VMail (`DL4VCW`): `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:<CALL>><FRM:<CALL>><SBJ:...><MSG:...>`
        - Email Gateway VMail (`W0TRM -> WX5OKE`):
          `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:<email[,email2]>><SBJ:...><MSG:...><EG>[<RA>][<RE:<reply_to>>]`
        """
        subj = str(vmail_row.get("subject") or "").replace("<", "(").replace(">", ")").strip()
        raw_msg = str(vmail_row.get("msg") or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        parts: list[str] = ["<SM>"]
        trailing: list[str] = []
        recip = str(vmail_row.get("recipient_email") or "").replace("<", "").replace(">", "").strip()
        if recip:
            tme = _format_vmail_wire_timestamp(str(vmail_row.get("creation_time") or ""))
            parts.append(f"<TME:{tme}>")
            # Match Windows VarAC v16.1.0 uppercase `<TO:...>` wire convention
            # (verified live in `W0TRM -> WX5OKE`: `<TO:TOM@DENVERTOM.COM,SEENSATURDAY@GMAIL.COM>`)
            parts.append(f"<TO:{recip.upper()}>")
            trailing.append("<EG>")
            if vmail_row.get("is_raw_email"):
                trailing.append("<RA>")
            explicit_reply_to = str(vmail_row.get("reply_to_email") or "").replace("<", "").replace(">", "").strip()
            if explicit_reply_to and _VMAIL_EMAIL_RE.match(explicit_reply_to):
                trailing.append(f"<RE:{explicit_reply_to}>")
        else:
            to_call = str(vmail_row.get("to_callsign") or "").strip().upper()
            from_call = str(vmail_row.get("from_callsign") or self.config.callsign).strip().upper()
            own_base = self.config.callsign.split("/")[0].split("-")[0].upper()
            from_base = from_call.split("/")[0].split("-")[0].upper()
            is_relayed = (
                is_park
                or int(vmail_row.get("folder_id") or 0) == FOLDER_PARKING
                or (bool(from_base) and bool(own_base) and from_base != own_base)
            )
            if is_relayed:
                tme = _format_vmail_wire_timestamp(str(vmail_row.get("creation_time") or ""))
                parts.append(f"<TME:{tme}>")
                if to_call:
                    parts.append(f"<TO:{to_call}>")
                if from_call:
                    parts.append(f"<FRM:{from_call}>")
        parts.append(f"<SBJ:{subj}>")
        parts.append(f"<MSG:{raw_msg}>")
        parts.extend(trailing)
        return ["".join(parts)]

    def mark_vmail_delivered(
        self,
        guid: str,
        *,
        partner_callsign: str = "",
        qso_guid: str = "",
        frequency_hz: int = 0,
        band: str = "",
    ) -> None:
        row = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,))
        if not row:
            return
        if int(row["folder_id"]) == FOLDER_PARKING:
            self.db.execute("DELETE FROM vmail WHERE guid = ?", (guid,))
            self._sync_station_stream_for_vmail(
                row,
                status_override="Relayed / Delivered",
                partner_override=partner_callsign,
                qso_guid=qso_guid,
                frequency_hz=frequency_hz,
                band=band,
            )
        else:
            self.db.execute(
                "UPDATE vmail SET folder_id = ?, sent_received_time = ? WHERE guid = ?",
                (FOLDER_SENT, utc_now_iso(), guid),
            )
            updated = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,))
            self._sync_station_stream_for_vmail(
                updated,
                status_override="Delivered" if not str((updated or {}).get("recipient_email") or "").strip() else "Delivered (<ER>)",
                partner_override=partner_callsign,
                qso_guid=qso_guid,
                frequency_hz=frequency_hz,
                band=band,
            )

    def receive_incoming_vmail(
        self,
        header_str: str,
        body: str,
        is_park: bool = False,
        snr: str = "+00",
        recipient_email: str = "",
        is_raw_email: bool = False,
        via_callsign: str = "",
        creation_time: str = "",
    ) -> dict[str, Any]:
        parts = header_str.split(",", 3)
        guid = parts[0] if len(parts) > 0 and parts[0] else str(uuid.uuid4())
        from_call = parts[1] if len(parts) > 1 and parts[1] else "UNKNOWN"
        to_call = parts[2] if len(parts) > 2 and parts[2] else self.config.callsign
        subj = parts[3] if len(parts) > 3 and parts[3] else "(No Subject)"
        norm_body = body.replace("\r\n", "\n").replace("\r", "\n")
        folder = FOLDER_PARKING if is_park or to_call.upper() != self.config.callsign.upper() else FOLDER_INBOX
        now = utc_now_iso()
        created_iso = _normalize_vmail_creation_iso(creation_time) if creation_time else now
        self.db.execute(
            """
            INSERT OR REPLACE INTO vmail(guid, creation_time, sent_received_time, folder_id,
                                         from_callsign, to_callsign, via_callsign, recipient_email, snr,
                                         subject, msg, read_status, is_raw_email)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                guid,
                created_iso,
                now,
                folder,
                from_call.upper(),
                to_call.upper(),
                via_callsign.upper().strip(),
                recipient_email.strip(),
                snr,
                subj,
                norm_body,
                1 if is_raw_email else 0,
            ),
        )
        row = self.db.query_one("SELECT * FROM vmail WHERE guid = ?", (guid,)) or {}
        self._sync_station_stream_for_vmail(row)
        return row

    # --- VMail Relay Notifications (30-minute throttle, aligned with live Windows VarAC relays) ---
    def check_and_build_relay_notification(self, heard_callsign: str, throttle_sec: int = 1800) -> bytes | None:
        call = heard_callsign.split("/")[0].split("-")[0].upper().strip()
        if not call:
            return None
        with self._relay_notify_lock:
            waiting = self.get_waiting_vmails_for_partner(call)
            if not waiting:
                return None
            now_ts = time.time()
            last_ts = self._relay_notify_timestamps.get(call, 0.0)
            if (now_ts - last_ts) < throttle_sec:
                return None
            self._relay_notify_timestamps[call] = now_ts
            waiting_count = len(waiting)
        return build_vmail_relay_notification_frame(self.config.callsign, call, count=waiting_count)

    def release_relay_notification_throttle(self, heard_callsign: str) -> None:
        """Clears a pre-claimed `<SMP>` throttle slot when delayed TX is aborted before transmitting."""
        call = heard_callsign.split("/")[0].split("-")[0].upper().strip()
        if not call:
            return
        with self._relay_notify_lock:
            self._relay_notify_timestamps.pop(call, None)

    def record_incoming_relay_notification(
        self,
        from_callsign: str,
        to_callsign: str,
        frequency: int,
        band: str,
        snr: int,
        vmail_count: int = 1,
    ) -> dict[str, Any]:
        guid = str(uuid.uuid4())
        now = utc_now_iso()
        self.db.execute(
            """
            INSERT INTO vmail_relay_notification(guid, notification_time, from_callsign, to_callsign,
                                                 frequency, band, snr, vmail_count, is_read, creation_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (guid, now, from_callsign.upper(), to_callsign.upper(), frequency, band, snr, vmail_count, now),
        )
        return self.db.query_one("SELECT * FROM vmail_relay_notification WHERE guid = ?", (guid,)) or {}

    # --- VMail Path Finder & Persistent Hearing Graph ---
    @staticmethod
    def _base_call(callsign: str) -> str:
        return str(callsign or "").strip().upper().split("/")[0].split("-")[0].strip()

    def build_pathfinder_query(self, target_callsign: str) -> bytes:
        self.pathfinder_results.clear()
        self.last_pathfinder_target = self._base_call(target_callsign)
        self.record_overheard_pathfinder_query(self.config.callsign, self.last_pathfinder_target)
        return build_pathfinder_request_frame(self.config.callsign, self.last_pathfinder_target)

    def record_overheard_pathfinder_query(
        self,
        requester_callsign: str,
        target_callsign: str,
        *,
        now_ts: float | None = None,
    ) -> None:
        """Records an overheard `^TARGET` query so subsequent `~NNBH` replies to that requester can be correlated."""
        req_base = self._base_call(requester_callsign)
        tgt_base = self._base_call(target_callsign)
        if not req_base or not tgt_base:
            return
        ts = time.time() if now_ts is None else float(now_ts)
        cutoff = ts - 180.0
        self._overheard_pf_queries = [item for item in self._overheard_pf_queries if item[0] >= cutoff]
        self._overheard_pf_queries.append((ts, req_base, tgt_base))
        if len(self._overheard_pf_queries) > 64:
            self._overheard_pf_queries = self._overheard_pf_queries[-64:]

    def resolve_overheard_pathfinder_target(
        self,
        requester_callsign: str,
        *,
        window_sec: float = 90.0,
        now_ts: float | None = None,
    ) -> str:
        """Returns the most recent target queried by `requester_callsign` within `window_sec`, or `''`."""
        req_base = self._base_call(requester_callsign)
        if not req_base:
            return ""
        ts = time.time() if now_ts is None else float(now_ts)
        cutoff = ts - max(5.0, float(window_sec))
        for q_ts, q_req, q_tgt in reversed(self._overheard_pf_queries):
            if q_ts < cutoff:
                break
            if q_req == req_base:
                return q_tgt
        return ""

    def record_psk_spots_as_path_reports(
        self,
        target_callsign: str,
        psk_spots: list[dict[str, Any]],
    ) -> int:
        """Persists PSKReporter spots where other stations heard `target_callsign` into `pathfinder_report`."""
        target_base = self._base_call(target_callsign)
        if not target_base or not psk_spots:
            return 0
        saved = 0
        for sp in psk_spots:
            sender_b = self._base_call(str(sp.get("sender") or sp.get("sc") or ""))
            receiver_b = self._base_call(str(sp.get("receiver") or sp.get("rc") or ""))
            if sender_b != target_base or not receiver_b or receiver_b == target_base:
                continue
            band = str(sp.get("band") or sp.get("b") or "").strip().lower() or "20m"
            freq_hz = int(sp.get("frequency_hz") or sp.get("f") or 0)
            snr_val = int(sp.get("snr") if sp.get("snr") is not None else (sp.get("rp") or 0))
            spot_ts = float(sp.get("timestamp") or sp.get("t") or 0.0)
            obs_iso = (
                datetime.fromtimestamp(spot_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if spot_ts > 0
                else utc_now_iso()
            )
            src = "psk_varac" if sp.get("is_varac", True) else "psk_other"
            row = self.db.add_pathfinder_report(
                source=src,
                target_callsign=target_base,
                relay_callsign=receiver_b,
                band=band,
                frequency=freq_hz,
                snr=snr_val,
                rx_snr=0,
                age_hours=0,
                direct=False,
                target_locator=str(sp.get("sender_grid") or sp.get("sl") or ""),
                relay_locator=str(sp.get("receiver_grid") or sp.get("rl") or ""),
                observed_time=obs_iso,
            )
            if row:
                saved += 1
        return saved

    def handle_incoming_pathfinder_query(
        self,
        requester_callsign: str,
        target_callsign: str,
        rx_snr: int = 0,
    ) -> bytes | None:
        target_clean = target_callsign.upper().strip()
        my_base = self.config.callsign.split("/")[0].split("-")[0].upper().strip()
        if target_clean and target_clean == my_base:
            return build_pathfinder_direct_response_frame(self.config.callsign, requester_callsign, snr=rx_snr)
        row = self.db.query_one(
            "SELECT * FROM cqframe WHERE from_callsign = ? ORDER BY id DESC LIMIT 1",
            (target_clean,),
        )
        if not row:
            return None
        clamped_age_hours = 0
        raw_ts = str(row.get("cqframe_time") or "").strip()
        if raw_ts:
            try:
                heard_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if heard_dt.tzinfo is None:
                    heard_dt = heard_dt.replace(tzinfo=timezone.utc)
                elapsed_h = int(max(0.0, (datetime.now(timezone.utc) - heard_dt).total_seconds()) // 3600)
                clamped_age_hours = min(9, elapsed_h)
            except ValueError:
                clamped_age_hours = 0
        return build_pathfinder_response_frame(
            self.config.callsign,
            requester_callsign,
            target_clean,
            snr=int(row["snr"]),
            band=str(row["band"]),
            last_seen=raw_ts,
            age_hours=clamped_age_hours,
        )

    def handle_incoming_pathfinder_response(
        self,
        relay_callsign: str,
        payload: str,
        default_band: str = "20m",
        record: bool = True,
        *,
        to_callsign: str = "",
        rx_snr: int = 0,
        frequency_hz: int = 0,
    ) -> dict[str, Any]:
        clean = payload.strip()
        relay_base = self._base_call(relay_callsign)
        source = "rf_pathfinder" if record else "rf_pathfinder_passive"
        correlated_target = "" if record else self.resolve_overheard_pathfinder_target(to_callsign)

        direct_match = DIRECT_PF_REPLY_RE.match(clean)
        if direct_match:
            entry: dict[str, Any] = {
                "relay_callsign": relay_base or relay_callsign.upper(),
                "target_callsign": relay_base or relay_callsign.upper(),
                "snr": int(direct_match.group(1)),
                "rx_snr": int(rx_snr),
                "band": default_band,
                "age_hours": 0,
                "direct": True,
                "source": source,
                "last_seen": utc_now_iso(),
                "raw": clean,
            }
            if record:
                self.pathfinder_results.append(entry)
            self.db.add_pathfinder_report(
                source=source,
                target_callsign=entry["target_callsign"],
                relay_callsign=entry["relay_callsign"],
                band=entry["band"],
                frequency=frequency_hz,
                snr=entry["snr"],
                rx_snr=rx_snr,
                age_hours=0,
                direct=True,
            )
            return entry

        compact_match = COMPACT_PF_REPLY_RE.match(clean)
        if compact_match:
            snr_val = int(compact_match.group(1)) - 50
            band_str = VARAC_CODE_TO_BAND.get(compact_match.group(2).upper(), default_band)
            age_hours = int(compact_match.group(3))
            resolved_target = (self.last_pathfinder_target if record else correlated_target) or ""
            entry = {
                "relay_callsign": relay_base or relay_callsign.upper(),
                "target_callsign": resolved_target or relay_callsign.upper(),
                "snr": snr_val,
                "rx_snr": int(rx_snr),
                "band": band_str,
                "age_hours": age_hours,
                "direct": False,
                "source": source,
                "correlated": bool(resolved_target),
                "last_seen": f"{age_hours}h ago" if age_hours > 0 else "<1h ago",
                "raw": clean,
            }
            if record:
                self.pathfinder_results.append(entry)
            if resolved_target:
                self.db.add_pathfinder_report(
                    source=source,
                    target_callsign=resolved_target,
                    relay_callsign=entry["relay_callsign"],
                    band=band_str,
                    frequency=frequency_hz,
                    snr=snr_val,
                    rx_snr=rx_snr,
                    age_hours=age_hours,
                    direct=False,
                )
            return entry

        if clean.startswith("~"):
            body = clean[1:].strip()
            tokens = [t.strip() for t in body.replace(",", "|").split("|") if t.strip()]
            target = self._base_call(tokens[0]) if tokens else self._base_call(body)
            snr_val = 0
            for tok in tokens[1:]:
                stripped = tok.lstrip("+")
                if stripped.lstrip("-").isdigit():
                    snr_val = int(stripped)
                    break
            entry = {
                "relay_callsign": relay_base or relay_callsign.upper(),
                "target_callsign": target,
                "snr": snr_val,
                "rx_snr": int(rx_snr),
                "band": default_band,
                "age_hours": 0,
                "direct": False,
                "source": source,
                "last_seen": utc_now_iso(),
                "raw": clean,
            }
            if record:
                self.pathfinder_results.append(entry)
            if target:
                self.db.add_pathfinder_report(
                    source=source,
                    target_callsign=target,
                    relay_callsign=entry["relay_callsign"],
                    band=default_band,
                    frequency=frequency_hz,
                    snr=snr_val,
                    rx_snr=rx_snr,
                    age_hours=0,
                    direct=False,
                )
            return entry

        parts = clean.split("|")
        target = self._base_call(parts[0]) if parts else ""
        meta: dict[str, str] = {}
        for p in parts[1:]:
            if "=" in p:
                k, _, v = p.partition("=")
                meta[k] = v
        entry = {
            "relay_callsign": relay_base or relay_callsign.upper(),
            "target_callsign": target,
            "snr": int(meta.get("snr", "0")) if meta.get("snr", "0").lstrip("+-").isdigit() else 0,
            "rx_snr": int(rx_snr),
            "band": meta.get("band", default_band),
            "age_hours": 0,
            "direct": False,
            "source": source,
            "last_seen": meta.get("seen", utc_now_iso()),
        }
        if record:
            self.pathfinder_results.append(entry)
        if target:
            self.db.add_pathfinder_report(
                source=source,
                target_callsign=target,
                relay_callsign=entry["relay_callsign"],
                band=entry["band"],
                frequency=frequency_hz,
                snr=entry["snr"],
                rx_snr=rx_snr,
                age_hours=0,
                direct=False,
            )
        return entry

    # --- Parked VMail Delivery Peeking (<VRP>) ---
    def build_vmail_peek_response(self, requester_callsign: str) -> str:
        if not self.config.allow_vmail_peeking:
            return "<VRPJ>"
        rows = self.db.query_all(
            "SELECT guid, to_callsign, folder_id, subject FROM vmail WHERE from_callsign = ? ORDER BY id DESC LIMIT 10",
            (requester_callsign.upper(),),
        )
        items = []
        for r in rows:
            status = "DELIVERED" if int(r["folder_id"]) == FOLDER_SENT else "PARKED"
            items.append(f"{r['to_callsign']}:{r['subject']}:{status}")
        return f"<VRP:{';'.join(items)}>"
