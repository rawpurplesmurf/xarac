"""Unit tests for FastAPI REST endpoints (/api/*), WebSocket (/ws/events), Analytics, QSL SVG, BBS, Auto-Band & Gateways."""

from __future__ import annotations

import asyncio
import base64
import os
import tempfile
from unittest.mock import MagicMock, patch

import httpx

from xarac.analytics_qsl import (
    AnalyticsAndQslEngine,
    compute_distance_and_bearing,
    latlon_to_locator6,
    locator_to_latlon,
)
from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.integrations import ExternalIntegrations, format_adif_record, sanitize_ai_reply
from xarac.models import (
    AiTestRequest,
    AleStartRequest,
    BbsGetRequest,
    BbsUploadRequest,
    ChatReactionRequest,
    ChatSendRequest,
    ConnectRequest,
    FileSendRequest,
    FileSizeGateResponse,
    GameActionRequest,
    ImageShrinkPreviewRequest,
    InquireRequest,
    KissBroadcastRequest,
    KissCqRequest,
    PathFinderRequest,
    QslGenerateRequest,
    QsoLogRequest,
    QsyRequestModel,
    QsyResponseModel,
    ScannerControlRequest,
    SchedulerUpdateRequest,
    SlotSnifferRequest,
    TranslateRequest,
    VerboseSnrResponse,
    VfoTuneRequest,
    VMailComposeRequest,
    VmailEmailRelayRequest,
)
from xarac.scheduler_ale import SchedulerAndAleEngine, calculate_varac_band_score, freq_hz_to_band


class _FakeHttpResponse:
    def __init__(self, status_code: int = 200, json_data: dict | None = None, text: str = "OK") -> None:
        self.status_code = status_code
        self._json_data = json_data if json_data is not None else {}
        self.text = text

    def json(self) -> dict:
        return self._json_data


def test_maidenhead_grid_math_analytics_scheduler_and_integrations() -> None:
    coords = locator_to_latlon("FN31pr")
    assert coords is not None
    lat, lon = coords
    grid = latlon_to_locator6(lat, lon)
    assert grid.upper().startswith("FN31")
    assert locator_to_latlon("BAD") is None
    assert locator_to_latlon("FN31") is not None

    dist = compute_distance_and_bearing("FN31pr", "IO91wm")
    assert dist["distance_km"] > 5000
    assert 0 <= dist["bearing_deg"] <= 360
    assert compute_distance_and_bearing("BAD", "IO91wm")["distance_km"] == 0.0

    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = StationConfig()
        cfg.update_from_dict(
            {
                "callsign": "W1LINUX",
                "full_callsign": "W1LINUX",
                "locator": "FN31pr",
                "data_dir": tmpdir,
                "grid_buster_url": "http://grid-buster.test",
                "grid_buster_radio_port": 2238,
                "grid_buster_log_enabled": True,
                "email_gateway_enabled": True,
                "smtp_host": "postfix.test",
                "smtp_port": 25,
                "ai_gateway_enabled": True,
                "ai_gateway_url": "http://ai-gateway.test:43411",
                "ai_model_name": "qwen3.5:0.8b",
                "alert_tags": ["@ARES", "@EMCOMM"],
            }
        )
        assert cfg.to_dict()["callsign"] == "W1LINUX"

        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        db.set_parameter("test_key", "val1")
        assert db.get_parameter("test_key") == "val1"
        assert db.get_parameter("missing", "def") == "def"

        db.upsert_contact("W1AW", name="Hiram", qth="Newington", locator="FN31pr")
        c_updated = db.upsert_contact(
            "W1AW",
            name="Hiram Percy",
            qth="Newington CT",
            locator="FN31pr",
            rig="K4",
            power="100W",
            antenna="Dipole",
            email="w1aw@arrl.org",
            callsign_tag="ARRL",
            notes="HQ Station",
        )
        assert c_updated["rig"] == "K4"

        db.add_cqframe(1, "W1AW", "20m", 14105000, 500, -4, slot=0, locator="FN31pr", data="BEACON")
        db.add_cqframe(2, "W1AW", "20m", 14106500, 2300, 3, slot=2, locator="FN31pr", data="CQ")
        q_guid = db.create_qso("W1AW", "W1LINUX", 14106500, "20m", 2300)
        db.record_snr_sample(q_guid, "SENT", 5)
        db.record_snr_sample(q_guid, "RCVD", -2)
        qso = db.finalize_qso(
            q_guid, snr_sent="+05", snr_received="-02", name="Hiram", qth="Newington", locator="FN31pr", comments="73"
        )
        # Also log a QSO with a station not in cqframe so map merges both sources
        q2_guid = db.create_qso("KL7QR", "W1LINUX", 14105750, "20m", 2300)
        db.finalize_qso(q2_guid, snr_sent="+02", snr_received="-04", name="Bob", qth="AK", locator="BP51ip")
        db.add_station_entry("W1AW", "W1LINUX", "tx", "chat", "Hello W1AW", qso_guid=q_guid, chat_id="cid1")
        db.add_station_entry("W1AW", "W1AW", "rx", "chat", "Hello back de W1AW", qso_guid=q_guid, chat_id="cid2")
        prev_chats = db.get_previous_chats("W1AW")
        assert len(prev_chats) == 2
        assert [c["direction"] for c in prev_chats] == ["tx", "rx"]

        analytics = AnalyticsAndQslEngine(cfg, db)
        dossier = analytics.get_callsign_history_dossier("W1AW")
        assert len(dossier["qsos"]) == 1
        assert len(dossier["beacons"]) == 1
        assert len(dossier["cqs"]) == 1

        chart = analytics.get_qso_snr_chart(q_guid)
        assert len(chart["sent_series"]) == 1 and len(chart["rcvd_series"]) == 1

        matrix = analytics.run_path_analyzer(callsign="W1AW", band="20m", locator_prefix="FN")
        assert len(matrix) == 24

        stats = analytics.get_statistics_dashboard()
        assert stats["total_qsos"] == 2

        markers = analytics.get_map_stations(band="20m")
        assert {m["callsign"] for m in markers} == {"W1AW", "KL7QR"}

        psk_raw = [
            {
                "sc": "K7LOCAL",
                "sl": "FN31pr",
                "rc": "N8CMB",
                "rl": "EM79",
                "band": "20m",
                "f": 14105000,
                "rp": -6,
                "t": 1795660210,
                "corridor_grid": "FN31",
                "is_home": True,
            },
            {
                "sc": "K9DX",
                "sl": "EN52",
                "rc": "W1LOCAL",
                "rl": "FN31",
                "band": "40m",
                "f": 7105000,
                "rp": -12,
                "t": 1795660211,
                "corridor_grid": "FN31",
            },
        ]
        map_data = analytics.get_map_data(band="20m", psk_spots=psk_raw)
        assert map_data["home"]["callsign"] == "W1LINUX"
        assert len(map_data["psk_spots"]) == 1
        assert map_data["psk_spots"][0]["callsign"] == "N8CMB"
        assert map_data["psk_spots"][0]["source"] == "PSK"

        qsl = analytics.generate_qsl_card("W1AW", band="20m", frequency_hz=14106500)
        assert "<svg" in qsl["svg"] and os.path.isfile(qsl["path"])

        # Scheduler, Auto-Band & ALE
        assert freq_hz_to_band(14105000) == "20m"
        assert freq_hz_to_band(100) == ""
        assert calculate_varac_band_score({"count": 4, "avg_distance": 3000, "wanted_count": 1}, local_rx_count=1) == 5262.0

        sched = SchedulerAndAleEngine(cfg, db)
        sched.update_scheduler(
            [{"utc_time": "12:00", "band": "20m", "frequency_hz": 14105000, "mode": "PKTUSB", "send_beacon": True}],
            [14105000, 7105000, 21105000],
            scan_interval_sec=10,
            busy_hold_sec=20,
            send_beacon_on_step=True,
            auto_band_allowed=["20m", "15m", "10m"],
            auto_band_cooldown_sec=90,
        )
        # Scanner skips 40m (7105000) because auto_band_allowed restricts to 20m/15m/10m!
        sched.set_scanner_active(True)
        assert sched.next_scanner_frequency() == 14105000
        assert sched.next_scanner_frequency() == 21105000
        assert "<FSO:" in sched.build_schedule_peek_response()

        # Auto-Band PSKReporter evaluation strictly obeys auto_band_allowed (never tunes 40m even if 40m has huge score!)
        sched.update_psk_corridor_data(
            {
                "ok": True,
                "my_grid": "CN86",
                "summary": {
                    "40m": {"count": 20, "avg_distance": 4000, "wanted_count": 5, "avg_snr": -4},
                    "15m": {"count": 8, "avg_distance": 3500, "wanted_count": 2, "avg_snr": -7},
                    "20m": {"count": 1, "avg_distance": 1000, "wanted_count": 0, "avg_snr": -12},
                },
                "spots": psk_raw,
            }
        )
        dec = sched.evaluate_autoband(current_band="20m", now_ts=1000.0, local_rx_by_band={})
        assert dec["target_band"] == "15m"
        assert dec["target_freq_hz"] == 21105000
        assert dec["source"] == "pskreporter"

        # Hysteresis: when current band (15m) is active & strong, stay on 15m
        dec_hold = sched.evaluate_autoband(current_band="15m", now_ts=1060.0, local_rx_by_band={"15m": 1})
        assert dec_hold["target_band"] is None

        # Anti-camping forced pivot after 30 minutes idle on 20m -> switches to 15m
        sched.tracked_band = "20m"
        sched.band_since_ts = 1000.0
        sched.psk_summary = {
            "20m": {"count": 2, "avg_distance": 1500, "wanted_count": 0},
            "15m": {"count": 2, "avg_distance": 1500, "wanted_count": 0},
        }
        dec_camp = sched.evaluate_autoband(current_band="20m", now_ts=1000.0 + 31 * 60, local_rx_by_band={})
        assert dec_camp["target_band"] == "15m"

        # UTC Schedule fallback when PSK summary has no spots on allowed bands
        sched.psk_summary = {}
        dec_sch = sched.evaluate_autoband(current_band="15m", now_ts=2000.0, utc_hhmm="14:30", local_rx_by_band={})
        assert dec_sch["target_band"] == "20m"
        assert dec_sch["source"] == "schedule"

        ale_res = sched.start_ale("W1AW")
        assert ale_res["ale_active"] is True
        assert sched.stop_ale()["ale_active"] is False

        # External Integrations: ADIF, Grid Buster Wavelog push, PSKReporter fetch, Postfix SMTP, AI Gateway
        integ = ExternalIntegrations(cfg, db)
        assert "<CALL:4>W1AW" in format_adif_record(qso)
        assert "<SUBMODE:7>VARA HF" in format_adif_record(qso)
        assert "XarAC ADIF Export" in integ.export_all_adif()

        async def mock_post(_self, url: str, json: dict | None = None, **_kw):
            if url.endswith("/api/qso"):
                assert json is not None
                assert json["mode"] == "DYNAMIC"
                assert json["submode"] == "VARA HF"
                assert json["dx_call"] == "W1AW"
                return _FakeHttpResponse(200, {"ok": True})
            if url.endswith("/v1/chat/completions"):
                assert json is not None
                assert json["model"] == "qwen3.5:0.8b"
                assert json["reasoning_effort"] == "none"
                assert json["max_tokens"] == 1024
                return _FakeHttpResponse(
                    200,
                    {"choices": [{"message": {"content": "<think>internal reasoning</think>**20m** is open West to East!"}}]},
                )
            return _FakeHttpResponse(404, {})

        async def mock_get(_self, url: str, params: dict | None = None, **_kw):
            assert url.endswith("/api/psk/spots-from-grid")
            assert params == {"mode": "VARAC"}
            return _FakeHttpResponse(200, {"ok": True, "my_grid": "CN86", "summary": {"20m": {"count": 3}}, "spots": psk_raw})

        with patch.object(httpx.AsyncClient, "post", new=mock_post), patch.object(httpx.AsyncClient, "get", new=mock_get):
            gb_res = asyncio.run(integ.push_qso_to_grid_buster(qso))
            assert gb_res["pushed"] is True
            psk_res = asyncio.run(integ.fetch_grid_buster_varac_spots())
            assert psk_res["ok"] is True and len(psk_res["spots"]) == 2
            ai_res = asyncio.run(integ.query_ai_gateway("AI: How is 20m?", from_callsign="W1AW"))
            assert ai_res["ok"] is True
            assert "<think>" not in ai_res["reply"]
            assert "**" not in ai_res["reply"]
            assert "20m is open West to East!" in ai_res["reply"]

        # Postfix SMTP relay & EHLO/NOOP test (mocked smtplib.SMTP)
        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp
        fake_smtp.ehlo.return_value = (250, b"postfix.example.org")
        fake_smtp.noop.return_value = (250, b"2.0.0 Ok")
        with patch("smtplib.SMTP", return_value=fake_smtp):
            test_smtp = asyncio.run(integ.test_smtp_relay())
            assert test_smtp["ok"] is True and "postfix" in test_smtp["banner"]
            mail_res = asyncio.run(
                integ.send_vmail_email(
                    from_callsign="W1AW",
                    recipient_email="op@example.org",
                    subject="Net Check-In",
                    body="All stations green.",
                )
            )
            assert mail_res["sent"] is True
            fake_smtp.send_message.assert_called_once()

        # AI reply sanitizer edge cases
        assert sanitize_ai_reply("<think>secret</think>  Hello   world  ") == "Hello world"
        assert sanitize_ai_reply("Hello <think>unclosed reasoning") == "Hello"
        assert len(sanitize_ai_reply("word " * 200, max_chars=100)) <= 100

        # NMEA & Translate
        gga = "$GPGGA,123519,4143.000,N,07243.000,W,1,08,0.9,545.4,M,46.9,M,,*47"
        rmc = "$GPRMC,123519,A,4143.000,S,07243.000,E,022.4,084.4,230394,003.1,W*6A"
        assert integ.parse_nmea_sentence(gga) is not None
        assert integ.parse_nmea_sentence(rmc) is not None
        assert integ.parse_nmea_sentence("$INVALID") is None
        assert integ.translate_text("Hola", "en")["translated"] == "[EN] Hola"

        # Validate all Pydantic request models
        assert ConnectRequest(callsign="W1AW").callsign == "W1AW"
        assert ChatSendRequest(text="Hi").text == "Hi"
        assert ChatReactionRequest(chat_id="1", reaction_id="1F44D").chat_id == "1"
        assert FileSendRequest(filename="a.txt", content_base64="YQ==").filename == "a.txt"
        assert FileSizeGateResponse(accept=True).accept is True
        assert ImageShrinkPreviewRequest(filename="a.jpg", content_base64="YQ==").quality == 60
        assert BbsGetRequest(filename="a.txt").filename == "a.txt"
        assert BbsUploadRequest(filename="notes.txt", content_base64="YQ==").overwrite is True
        assert InquireRequest(inquiry_type="snr").inquiry_type == "snr"
        assert VerboseSnrResponse(accept=True).accept is True
        assert VfoTuneRequest(slot=1).slot == 1
        assert SlotSnifferRequest(active=True).active is True
        assert QsyRequestModel(slot=2).slot == 2
        assert QsyResponseModel(accept=True).accept is True
        assert KissCqRequest().cq_type == "CQ"
        assert KissBroadcastRequest(to_callsign="ALL", message="Hi").to_callsign == "ALL"
        assert VMailComposeRequest(to_callsign="W1AW", subject="S", msg="M").folder_id == 3
        assert PathFinderRequest(target_callsign="W1AW").target_callsign == "W1AW"
        assert SchedulerUpdateRequest().scan_interval_sec == 15
        assert ScannerControlRequest(active=True).active is True
        assert AleStartRequest(callsign="W1AW").lookback_days == 14
        assert QsoLogRequest(callsign="W1AW").band == "20m"
        assert QslGenerateRequest(callsign="W1AW").mode == "VARA HF"
        assert GameActionRequest(action="invite").game_type == "TTT"
        assert TranslateRequest(text="Hi").target_lang == "en"
        assert AiTestRequest().prompt
        assert VmailEmailRelayRequest(guid="abc").guid == "abc"
        db.close()


def test_fastapi_endpoints_and_websocket(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    tmpdir_obj = tempfile.TemporaryDirectory()
    monkeypatch.setenv("XARAC_DATA_DIR", tmpdir_obj.name)
    monkeypatch.setenv("GRID_BUSTER_URL", "")
    monkeypatch.setenv("GRID_BUSTER_LOG_ENABLED", "false")
    from xarac.main import app
    from xarac.session_engine import XaracSessionEngine
    import xarac.main as main_mod

    monkeypatch.delenv("CARTO_API_KEY", raising=False)
    engine = XaracSessionEngine(event_broadcaster=main_mod.ws_hub.broadcast)
    monkeypatch.setattr(main_mod, "engine", engine)

    client = TestClient(app)

    # Health & Status
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["version"] == "1.0"

    st = client.get("/api/status")
    assert st.status_code == 200
    st_json = st.json()
    assert "rig" in st_json and "modem" in st_json and "scheduler" in st_json
    assert "vmail_counts" in st_json and st_json["vmail_counts"]["unread_inbox"] == 0
    assert st_json["station"]["carto_api_key"] == ""

    # Config get/update, string type coercion, CARTO API key trimming/persistence, and reconnect
    cfg_r = client.put(
        "/api/config",
        json={
            "callsign": "W1LINUX",
            "locator": "FN42ab",
            "auto_band_enabled": "false",
            "rigctld_port": "4532",
            "rigctld_target_rfpower": "0.45",
            "alert_tags": "@ARES, @EMCOMM",
            "carto_api_key": "  demo_carto_key_123  ",
            "reconnect": True,
        },
    )
    assert cfg_r.status_code == 200
    assert cfg_r.json()["callsign"] == "W1LINUX"
    assert cfg_r.json()["auto_band_enabled"] is False
    assert cfg_r.json()["carto_api_key"] == "demo_carto_key_123"
    assert engine.db.get_parameter("carto_api_key") == "demo_carto_key_123"
    assert client.get("/api/status").json()["station"]["carto_api_key"] == "demo_carto_key_123"
    assert cfg_r.json()["rigctld_port"] == 4532
    assert cfg_r.json()["rigctld_target_rfpower"] == 0.45
    assert cfg_r.json()["alert_tags"] == ["@ARES", "@EMCOMM"]
    assert client.put("/api/config", json={"rigctld_port": "not_an_int"}).status_code == 400
    assert client.get("/api/config").status_code == 200
    assert client.post("/api/connections/reconnect").status_code == 200
    assert client.put("/api/contact/W1AW", json={"name": "Hiram", "favorite": 1, "is_blocked": 0, "ignored_key": "x"}).status_code == 200

    # Rig conditioning, VFO, Sniffer, Restore
    assert client.post("/api/rig/initialize?band=20m").status_code == 200
    assert client.post("/api/rig/vfo", json={"slot": 2, "band": "20m"}).status_code == 200
    assert client.post("/api/rig/sniffer", json={"active": True, "slot": 3}).status_code == 200
    assert client.post("/api/rig/sniffer", json={"active": False}).status_code == 200
    assert client.post("/api/rig/restore").status_code == 200
    client.post("/api/rig/vfo", json={"slot": 1, "band": "20m"})

    # Session, Chat, Queue, Reactions, Translate
    assert client.post("/api/session/connect", json={"callsign": "W1AW", "bandwidth": 2300}).status_code == 200
    chat_res = client.post("/api/chat/send", json={"text": "Hello <HCALL> de <CALL>"})
    assert chat_res.status_code == 200
    chat_id = chat_res.json().get("chat_id", "1234")
    assert client.post("/api/chat/react", json={"chat_id": chat_id, "reaction_id": "1F44D"}).status_code == 200
    assert client.post("/api/chat/typing").status_code == 200
    assert client.post("/api/chat/clear-watermark").status_code == 200
    assert client.post("/api/chat/queue/clear-pending").status_code == 200
    assert client.post("/api/chat/queue/pop-edit").status_code == 200
    assert client.post("/api/chat/queue/clear-sending").status_code == 200
    assert client.post("/api/chat/translate", json={"text": "Bonjour", "target_lang": "en"}).status_code == 200
    assert client.get("/api/chat/datastream").status_code == 200

    # Files, Image Shrinker, BBS upload/download/delete
    assert client.post("/api/files/selecting").status_code == 200
    b64 = base64.b64encode(b"Sample file content for test").decode("ascii")
    assert client.post("/api/files/send", json={"filename": "sample.txt", "content_base64": b64}).status_code == 200
    assert client.post("/api/files/respond-size-gate", json={"accept": False}).status_code == 200
    assert client.post("/api/files/abort").status_code == 200
    assert client.post("/api/images/preview-shrink", json={"filename": "img.jpg", "content_base64": b64}).status_code == 200
    assert client.post("/api/images/send-shrunk", json={"filename": "img.jpg", "content_base64": b64}).status_code == 200
    assert client.get("/api/files/gallery").status_code == 200

    # BBS local web upload, list, download, delete & invalid error paths
    up_res = client.post("/api/bbs/local/upload", json={"filename": "bulletin.txt", "content_base64": b64})
    assert up_res.status_code == 200
    assert up_res.json()["uploaded"] is True
    assert any(f["filename"] == "bulletin.txt" for f in client.get("/api/bbs/local").json()["local_files"])
    dl_bbs = client.get("/api/bbs/local/download/bulletin.txt")
    assert dl_bbs.status_code == 200 and dl_bbs.content == b"Sample file content for test"
    assert client.post("/api/bbs/local/upload", json={"filename": "bulletin.txt", "content_base64": b64, "overwrite": False}).status_code == 400
    assert client.post("/api/bbs/local/upload", json={"filename": "../evil.txt", "content_base64": b64}).status_code == 400
    assert client.post("/api/bbs/local/upload", json={"filename": "bad.txt", "content_base64": "!!!notbase64!!!"}).status_code == 400
    assert client.delete("/api/bbs/local/bulletin.txt").status_code == 200
    assert client.delete("/api/bbs/local/bulletin.txt").status_code == 404
    assert client.get("/api/bbs/local/download/bulletin.txt").status_code == 404
    assert client.post("/api/bbs/remote-list").status_code == 200
    assert client.post("/api/bbs/remote-get", json={"filename": "readme.txt"}).status_code == 200

    # Inquire, QSY, Scheduler, Auto-Band, PSK Spots, Scanner, ALE
    assert client.post("/api/inquire/send", json={"inquiry_type": "snr"}).status_code == 200
    assert client.post("/api/inquire/verbose-snr-respond", json={"accept": True}).status_code == 200
    assert client.post("/api/qsy/request", json={"slot": 2}).status_code == 200
    assert client.post("/api/qsy/respond", json={"accept": True}).status_code == 400
    assert client.post("/api/qsy/respond", json={"accept": False}).status_code == 200
    assert client.get("/api/scheduler").status_code == 200
    assert client.put(
        "/api/scheduler",
        json={
            "schedule_entries": [{"utc_time": "12:00", "band": "20m", "frequency_hz": 14105000, "mode": "PKTUSB", "send_beacon": True}],
            "scanner_frequencies_hz": [14105000, 21105000],
            "scan_interval_sec": 10,
            "busy_hold_sec": 20,
            "send_beacon_on_step": True,
            "auto_band_allowed": ["20m", "15m"],
            "auto_band_cooldown_sec": 120,
        },
    ).status_code == 200
    assert client.get("/api/psk/spots").status_code == 200
    assert client.get("/api/psk/spots?refresh=1").status_code == 200
    assert client.post("/api/scanner/control", json={"active": True}).status_code == 200
    assert engine.scheduler.next_scanner_frequency() == 14105000
    assert client.get("/api/ale/candidates/W1AW").status_code == 200
    assert client.post("/api/ale/start", json={"callsign": "W1AW", "lookback_days": 14, "bandwidth": 2300}).status_code == 200
    assert client.post("/api/ale/stop").status_code == 200

    # KISS, VMail, Templates, PathFinder, SMTP Relay
    assert client.post("/api/kiss/cq", json={"cq_type": "CQ", "bandwidth": 2300, "slot": 1, "free_text": "POTA"}).status_code == 200
    assert client.post("/api/kiss/beacon").status_code == 200
    assert client.post("/api/kiss/broadcast", json={"to_callsign": "ALL", "message": "Hello"}).status_code == 200
    assert client.post("/api/kiss/emcomm-checkin").status_code == 200
    assert client.get("/api/kiss/heard").status_code == 200

    vm_res = client.post(
        "/api/vmail",
        json={"to_callsign": "W1AW", "recipient_email": "test@example.org", "subject": "Test", "msg": "Body"},
    )
    assert vm_res.status_code == 200
    vm_guid = vm_res.json()["guid"]
    # Edit Outbox VMail, move to Drafts and back to Outbox, verify Inbox read/mark-all-read & folder counts
    vm_upd = client.put(
        f"/api/vmail/{vm_guid}",
        json={"to_callsign": "k6rky", "subject": "Updated Test", "msg": "Updated Body", "folder_id": 5},
    )
    assert vm_upd.status_code == 200
    assert vm_upd.json()["to_callsign"] == "K6RKY" and vm_upd.json()["folder_id"] == 5
    vm_move = client.put(f"/api/vmail/{vm_guid}", json={"folder_id": 3})
    assert vm_move.status_code == 200 and vm_move.json()["folder_id"] == 3
    assert client.put(f"/api/vmail/{vm_guid}", json={"folder_id": 1}).status_code == 400
    assert client.put(f"/api/vmail/{vm_guid}", json={"msg": "   "}).status_code == 400
    assert client.put("/api/vmail/nonexistent-guid", json={"subject": "X"}).status_code == 404

    # Callsign-free Email Gateway VMail compose/edit & HTTP 400 validation errors
    eg_vm = client.post(
        "/api/vmail",
        json={"to_callsign": "", "recipient_email": "seensaturday@gmail.com", "subject": "SEEN Check-in", "msg": "73 from K7NGS"},
    )
    assert eg_vm.status_code == 200
    assert eg_vm.json()["to_callsign"] == "" and eg_vm.json()["recipient_email"] == "seensaturday@gmail.com"
    assert client.delete(f"/api/vmail/{eg_vm.json()['guid']}").status_code == 200
    assert client.post("/api/vmail", json={"to_callsign": "", "recipient_email": "", "subject": "No Dest", "msg": "Hi"}).status_code == 400
    assert client.post("/api/vmail", json={"to_callsign": "", "recipient_email": "not-an-email", "subject": "Bad", "msg": "Hi"}).status_code == 400

    inbox_vm1 = client.post(
        "/api/vmail",
        json={"to_callsign": "W1LINUX", "subject": "Inbox One", "msg": "First unread", "folder_id": 1},
    ).json()
    inbox_vm2 = client.post(
        "/api/vmail",
        json={"to_callsign": "W1LINUX", "subject": "Inbox Two", "msg": "Second unread", "folder_id": 1},
    ).json()
    # Editing Inbox VMail is rejected with HTTP 400
    assert client.put(f"/api/vmail/{inbox_vm1['guid']}", json={"subject": "No"}).status_code == 400
    assert client.get("/api/status").json()["vmail_counts"]["unread_inbox"] == 2
    read_one = client.post(f"/api/vmail/{inbox_vm1['guid']}/read", json={"is_read": True})
    assert read_one.status_code == 200 and read_one.json()["vmail_counts"]["unread_inbox"] == 1
    assert client.post("/api/vmail/nonexistent-guid/read").status_code == 404
    read_all = client.post("/api/vmail/mark-all-read")
    assert read_all.status_code == 200 and read_all.json()["updated"] == 1
    assert read_all.json()["vmail_counts"]["unread_inbox"] == 0
    assert client.delete(f"/api/vmail/{inbox_vm1['guid']}").status_code == 200
    assert client.delete(f"/api/vmail/{inbox_vm2['guid']}").status_code == 200

    assert client.get("/api/vmail").status_code == 200
    assert client.get("/api/vmail/templates").status_code == 200
    assert client.get("/api/vmail/relay-notifications").status_code == 200
    assert client.post("/api/vmail/pathfinder", json={"target_callsign": "W1AW"}).status_code == 200
    # Relay email while email gateway disabled returns sent=False cleanly
    relay_r = client.post("/api/vmail/relay-email", json={"guid": vm_guid})
    assert relay_r.status_code == 200 and relay_r.json()["sent"] is False
    assert client.post("/api/vmail/relay-email", json={"guid": "nonexistent"}).status_code == 404
    assert client.delete(f"/api/vmail/{vm_guid}").status_code == 200

    # Alerts, History, QSO Log, ADIF, Analytics, QSL SVG, Map Data, Cluster, Games, Gateways
    assert client.get("/api/alerts").status_code == 200
    assert client.get("/api/history/W1AW").status_code == 200
    qso_res = client.post(
        "/api/qso",
        json={
            "callsign": "W1AW",
            "name": "Hiram",
            "qth": "Newington",
            "locator": "FN31pr",
            "frequency": 14106500,
            "band": "20m",
            "snr_sent": "+05",
            "snr_received": "+02",
            "comments": "FB QSO",
        },
    )
    assert qso_res.status_code == 200
    assert "grid_buster_sync" in qso_res.json()
    qso_guid = qso_res.json()["guid"]
    assert client.get("/api/qso").status_code == 200
    assert client.get(f"/api/qso/{qso_guid}/snr-chart").status_code == 200
    adif_res = client.get("/api/qso/export-adif")
    assert adif_res.status_code == 200
    assert "<CALL:4>W1AW" in adif_res.text

    assert client.get("/api/analytics/path-analyzer").status_code == 200
    assert client.get("/api/analytics/stats").status_code == 200
    qsl_res = client.post(
        "/api/qsl/generate",
        json={"callsign": "W1AW", "band": "20m", "frequency_hz": 14106500, "snr_sent": "10", "snr_rcvd": "-4"},
    )
    assert qsl_res.status_code == 200
    qsl_json = qsl_res.json()
    assert "<svg" in qsl_json["svg"]
    assert "+10 dB" in qsl_json["svg"] and "-04 dB" in qsl_json["svg"]
    assert qsl_json["svg_size_bytes"] > qsl_json["gzip_size_bytes"] > 0
    qsl_list = client.get("/api/qsl/list")
    assert qsl_list.status_code == 200
    assert any(c["filename"] == qsl_json["filename"] for c in qsl_list.json()["cards"])
    qsl_dl = client.get(f"/api/qsl/download/{qsl_json['filename']}")
    assert qsl_dl.status_code == 200
    assert "attachment" in qsl_dl.headers.get("content-disposition", "").lower()
    assert qsl_dl.headers.get("x-content-type-options") == "nosniff"
    assert client.get("/api/qsl/download/nonexistent_card.svg").status_code == 404

    # Inline raster serving vs forced-attachment SVG safety on /api/files/download
    client.post("/api/rig/vfo", json={"slot": 1})
    jpg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9").decode("ascii")
    jpg_send = client.post(
        "/api/files/send",
        json={"filename": "QSL_W1AW_test.jpg", "content_base64": jpg_b64, "offset": 0, "is_inline_image": True},
    )
    assert jpg_send.status_code == 200
    jpg_inline = client.get("/api/files/download/QSL_W1AW_test.jpg?inline=1")
    assert jpg_inline.status_code == 200
    assert "inline" in jpg_inline.headers.get("content-disposition", "").lower()
    assert jpg_inline.headers.get("x-content-type-options") == "nosniff"

    svg_b64 = base64.b64encode(qsl_json["svg"].encode("utf-8")).decode("ascii")
    svg_send = client.post(
        "/api/files/send",
        json={"filename": "QSL_W1AW_test.svg", "content_base64": svg_b64, "offset": 0, "is_inline_image": False},
    )
    assert svg_send.status_code == 200
    assert ".VarAC_gzip" in svg_send.json()["wire_header"]
    svg_dl = client.get("/api/files/download/QSL_W1AW_test.svg?inline=1")
    assert svg_dl.status_code == 200
    assert "attachment" in svg_dl.headers.get("content-disposition", "").lower()
    assert client.get("/api/files/download/missing_file.jpg").status_code == 404
    assert client.get("/api/map/stations").status_code == 200
    map_d = client.get("/api/map/data")
    assert map_d.status_code == 200
    map_json = map_d.json()
    assert "home" in map_json and "stations" in map_json and map_json.get("carto_api_key") == "demo_carto_key_123"
    clear_carto = client.put("/api/config", json={"carto_api_key": ""})
    assert clear_carto.status_code == 200 and clear_carto.json()["carto_api_key"] == ""
    assert client.get("/api/map/data").json()["carto_api_key"] == ""
    assert client.get("/api/cluster/status").status_code == 200
    assert client.post("/api/cluster/query-remote").status_code == 200
    assert client.post("/api/games/action", json={"action": "invite", "game_type": "TTT"}).status_code == 200

    # Test SMTP and Test AI endpoints (mocked)
    fake_smtp = MagicMock()
    fake_smtp.__enter__.return_value = fake_smtp
    fake_smtp.ehlo.return_value = (250, b"postfix.example.org")
    fake_smtp.noop.return_value = (250, b"2.0.0 Ok")
    with patch("smtplib.SMTP", return_value=fake_smtp):
        smtp_test = client.post("/api/integrations/test-smtp")
        assert smtp_test.status_code == 200 and smtp_test.json()["ok"] is True

    async def fake_ai_post(_self, _url: str, **_kw):
        return _FakeHttpResponse(200, {"choices": [{"message": {"content": "Hello from qwen3.5:0.8b!"}}]})

    with patch.object(httpx.AsyncClient, "post", new=fake_ai_post):
        ai_test = client.post("/api/integrations/test-ai", json={"prompt": "Hi"})
        assert ai_test.status_code == 200 and ai_test.json()["ok"] is True

    assert client.post("/api/session/abort").status_code == 200
    assert client.post("/api/session/disconnect").status_code == 200

    with client.websocket_connect("/ws/events") as ws:
        init_msg = ws.receive_json()
        assert init_msg["type"] == "initial_status"
        ws.send_json({"action": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"


def test_config_coercion_integrations_scheduler_and_api_error_paths(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    # 1. StationConfig coercion & validation edge cases
    cfg = StationConfig()
    errs = cfg.update_from_dict(
        {
            "nonexistent_key": "ignored",
            "away_enabled": 1,
            "rigctld_port": 70000,
            "rigctld_target_rfpower": 2.5,
            "alert_tags": '["@NET", "@SKYWARN"]',
            "canned_messages": ({"key": "F1", "title": "T", "text": "Hi"},),
        }
    )
    assert len(errs) == 2
    assert cfg.away_enabled is True
    assert cfg.alert_tags == ["@NET", "@SKYWARN"]
    assert cfg.canned_messages[0]["title"] == "T"

    # 2. ExternalIntegrations error & edge paths (Grid Buster, PSKReporter, SMTP, AI Gateway)
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg_i = StationConfig(
            callsign="K7NGS",
            locator="CN86rx",
            data_dir=tmpdir,
            grid_buster_url="",
            grid_buster_log_enabled=False,
            email_gateway_enabled=False,
            smtp_host="",
            ai_gateway_enabled=False,
            ai_gateway_url="",
        )
        db = XaracDatabase(os.path.join(tmpdir, "VarAC.db"))
        integ = ExternalIntegrations(cfg_i, db)

        # Grid Buster disabled / missing URL / ping / HTTP error / network exception
        assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": "W1AW"}))["pushed"] is False
        cfg_i.grid_buster_log_enabled = True
        assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": "W1AW"}))["pushed"] is False
        cfg_i.grid_buster_url = "http://gb.test"
        assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": "W1AW", "is_ping": 1}))["pushed"] is False
        assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": ""}))["pushed"] is False

        async def fail_http(_self, _url: str, **_kw):
            return _FakeHttpResponse(500, {}, text="Server Error")

        async def boom_http(_self, _url: str, **_kw):
            raise httpx.ConnectError("connection refused")

        with patch.object(httpx.AsyncClient, "post", new=fail_http), patch.object(httpx.AsyncClient, "get", new=fail_http):
            assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": "W1AW", "band": "2m"}))["pushed"] is False
            assert asyncio.run(integ.fetch_grid_buster_varac_spots())["ok"] is False

        with patch.object(httpx.AsyncClient, "post", new=boom_http), patch.object(httpx.AsyncClient, "get", new=boom_http):
            assert asyncio.run(integ.push_qso_to_grid_buster({"callsign": "W1AW"}))["pushed"] is False
            assert asyncio.run(integ.fetch_grid_buster_varac_spots())["ok"] is False

        # SMTP disabled / missing host / invalid recipient / TLS exception
        assert asyncio.run(integ.send_vmail_email(from_callsign="W1AW", recipient_email="a@b.org", subject="S", body="B"))["sent"] is False
        assert asyncio.run(integ.test_smtp_relay())["ok"] is False
        cfg_i.email_gateway_enabled = True
        assert asyncio.run(integ.send_vmail_email(from_callsign="W1AW", recipient_email="a@b.org", subject="S", body="B"))["sent"] is False
        cfg_i.smtp_host = "postfix.test"
        assert asyncio.run(integ.send_vmail_email(from_callsign="W1AW", recipient_email="bad-email", subject="S", body="B"))["sent"] is False
        with patch("smtplib.SMTP", side_effect=OSError("smtp refused")):
            assert asyncio.run(integ.test_smtp_relay())["ok"] is False
            assert asyncio.run(integ.send_vmail_email(from_callsign="W1AW", recipient_email="a@b.org", subject="S", body="B"))["sent"] is False

        # AI gateway disabled / empty prompt / missing URL / HTTP error / empty completion / network error
        assert asyncio.run(integ.query_ai_gateway("AI: hi"))["wire_error"] == "<AIJ>"
        cfg_i.ai_gateway_enabled = True
        assert asyncio.run(integ.query_ai_gateway("AI:   "))["wire_error"] == "<AIE>"
        assert asyncio.run(integ.query_ai_gateway("AI: hi"))["wire_error"] == "<AIE>"
        cfg_i.ai_gateway_url = "http://ai.test:43411"
        with patch.object(httpx.AsyncClient, "post", new=fail_http):
            assert asyncio.run(integ.query_ai_gateway("AI: hi"))["wire_error"] == "<AIE>"
        with patch.object(httpx.AsyncClient, "post", new=boom_http):
            assert asyncio.run(integ.query_ai_gateway("AI: hi"))["wire_error"] == "<AIE>"

        async def empty_ai(_self, _url: str, **_kw):
            return _FakeHttpResponse(200, {"choices": [{"message": {"content": "<think>only thought</think>"}}]})

        with patch.object(httpx.AsyncClient, "post", new=empty_ai):
            assert asyncio.run(integ.query_ai_gateway("AI: hi"))["wire_error"] == "<AIE>"

        # NMEA short/invalid
        assert integ.parse_nmea_sentence("$GPGGA,123") is None
        assert integ.parse_nmea_sentence("$GPGGA,123,bad,N,bad,W") is None

        # Scheduler empty/disabled peeking & empty allowed bands
        sched = SchedulerAndAleEngine(cfg_i, db)
        assert sched.next_scanner_frequency() is None
        sched.schedule_entries = []
        assert sched.format_schedule_summary() == "None"
        cfg_i.allow_schedule_peeking = False
        assert sched.build_schedule_peek_response() == "<FSJ>"
        cfg_i.auto_band_allowed = []
        assert sched.evaluate_autoband(current_band="20m")["target_band"] is None

        # Analytics path filters & invalid locator skipping on map
        db.add_cqframe(1, "W1AW", "20m", 14105000, 500, 4, locator="FN31pr", data="BEACON")
        db.add_cqframe(1, "K7BAD", "40m", 7105000, 500, -8, locator="ZZ99", data="BEACON")
        an = AnalyticsAndQslEngine(cfg_i, db)
        assert len(an.run_path_analyzer(callsign="OTHER", band="20m")) == 24
        assert len(an.run_path_analyzer(band="40m", locator_prefix="ZZ")) == 24
        assert len(an.get_map_stations(band="20m")) == 1
        assert len(an.get_map_stations(band="40m")) == 0
        assert locator_to_latlon("ZZ99") is None
        db.close()

    # 3. FastAPI error paths, file download, VMail relay, BBS limits & WebSocket pruning
    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("XARAC_DATA_DIR", tmpdir)
        monkeypatch.setenv("GRID_BUSTER_URL", "")
        from xarac.main import app
        from xarac.session_engine import XaracSessionEngine
        import xarac.main as main_mod

        engine = XaracSessionEngine(event_broadcaster=main_mod.ws_hub.broadcast)
        monkeypatch.setattr(main_mod, "engine", engine)
        client = TestClient(app)

        assert client.post("/api/rig/vfo", json={"frequency_hz": 14105000}).status_code == 200
        assert client.post("/api/rig/vfo", json={"band": "20m"}).status_code == 200

        b64 = base64.b64encode(b"Test payload bytes" * 10).decode("ascii")
        assert client.post("/api/files/send", json={"filename": "a.txt", "content_base64": b64}).status_code == 400
        assert client.post("/api/images/send-shrunk", json={"filename": "a.jpg", "content_base64": b64}).status_code == 400
        assert client.post("/api/games/action", json={"action": "invite", "game_type": "TTT"}).status_code == 400

        assert client.get("/api/files/download/missing.txt").status_code == 404
        sample_path = os.path.join(engine.files.files_dir, "received.txt")
        with open(sample_path, "wb") as f:
            f.write(b"hello download")
        dl = client.get("/api/files/download/received.txt")
        assert dl.status_code == 200 and dl.content == b"hello download"

        # Empty BBS file upload rejected
        assert client.post("/api/bbs/local/upload", json={"filename": "empty.txt", "content_base64": ""}).status_code == 422
        assert engine.files.delete_local_bbs_file("../escape.txt") is False
        assert engine.files.get_local_bbs_file_path("../escape.txt") is None

        # PTT disabled blocks connect (HTTP 400)
        client.put("/api/config", json={"ptt_disabled": True})
        assert client.post("/api/session/connect", json={"callsign": "W1AW"}).status_code == 400
        client.put("/api/config", json={"ptt_disabled": False})

        # VMail pathfinder GET, push-active & relay-email with no recipient_email (HTTP 400)
        vm_no_email = client.post("/api/vmail", json={"to_callsign": "W1AW", "subject": "NoEmail", "msg": "Hi"}).json()
        assert client.post("/api/vmail/relay-email", json={"guid": vm_no_email["guid"]}).status_code == 400
        assert client.get("/api/vmail/pathfinder").status_code == 200
        assert client.post("/api/vmail/push-active").status_code == 400
        engine.modem.state.link_state = "CONNECTED"
        engine.modem.state.connected_callsign = "W1AW"
        assert client.post("/api/vmail/push-active").status_code == 200

        # Live disconnected guard returns HTTP 400 across all connected-only endpoints
        engine.modem.state.data_connected = True
        engine.modem.state.link_state = "DISCONNECTED"
        assert client.post("/api/chat/send", json={"text": "Hello"}).status_code == 400
        assert client.post("/api/chat/react", json={"chat_id": "1", "reaction_id": "👍"}).status_code == 400
        assert client.post("/api/chat/clear-watermark").status_code == 400
        assert client.post("/api/bbs/remote-list").status_code == 400
        assert client.post("/api/bbs/remote-get", json={"filename": "a.txt"}).status_code == 400
        assert client.post("/api/inquire/send", json={"inquiry_type": "snr"}).status_code == 400
        assert client.post("/api/qsy/request", json={"slot": 1}).status_code == 400
        assert client.post("/api/files/send", json={"filename": "a.txt", "content_base64": b64}).status_code == 400
        assert client.post("/api/games/action", json={"action": "move", "move": "0"}).status_code == 400
        engine.modem.state.data_connected = False

        engine.db.add_alert(1, "W1AW", "ALL", "20m", 14105000, 0, "@ARES", "Net active")
        alerts = client.get("/api/alerts").json()
        assert len(alerts) == 1
        assert client.post(f"/api/alerts/{alerts[0]['guid']}/archive").status_code == 200
        assert client.get("/api/alerts").json() == []

        # Station conversations, messages, unread read tracking, activity wake, datastream search & TTL prune
        engine.db.add_station_entry("KD6HWZ", "KD6HWZ", "rx", "chat", "Welcome to Yelm!", read_status=0)
        engine.db.add_station_entry("KD6HWZ", "K7NGS", "tx", "chat", "Thanks neighbor!", read_status=1)
        convs = client.get("/api/station/conversations").json()
        assert any(c["partner_callsign"] == "KD6HWZ" and c["unread_count"] == 1 for c in convs)
        msgs = client.get("/api/station/messages", params={"partner": "KD6HWZ"}).json()
        assert len(msgs) == 2 and [m["direction"] for m in msgs] == ["rx", "tx"]
        mark_res = client.post("/api/station/conversations/KD6HWZ/read").json()
        assert mark_res["updated"] == 1 and mark_res["chat_counts"]["unread"] == 0
        engine.db.add_station_entry("KK6QMS", "KK6QMS", "rx", "chat", "Ping chat", read_status=0)
        assert client.post("/api/station/mark-all-read").json()["chat_counts"]["unread"] == 0

        # Delete station conversation threads (normal callsign, email address, and compound callsign)
        # while preserving contact, qso, and vmail records
        engine.db.upsert_contact("KD6HWZ", name="Neighbor")
        engine.db.add_station_entry("SEENSATURDAY@GMAIL.COM", "K7NGS", "tx", "email_gw", "Check-in", read_status=1)
        engine.db.add_station_entry("K1ABC/P", "K1ABC/P", "rx", "chat", "Portable hello", read_status=0)
        del_res = client.delete("/api/station/conversations/KD6HWZ")
        assert del_res.status_code == 200 and del_res.json()["deleted"] == 2
        assert not any(c["partner_callsign"] == "KD6HWZ" for c in client.get("/api/station/conversations").json())
        assert engine.db.query_one("SELECT name FROM contact WHERE callsign = 'KD6HWZ'")["name"] == "Neighbor"
        assert client.delete("/api/station/conversations/SEENSATURDAY@GMAIL.COM").status_code == 200
        del_compound = client.delete("/api/station/conversations/K1ABC/P")
        assert del_compound.status_code == 200 and del_compound.json()["chat_counts"]["unread"] == 0
        assert client.delete("/api/station/conversations/KD6HWZ").status_code == 404
        assert client.delete("/api/station/conversations/%20%20").status_code == 400

        # Auto-away activity wake endpoint & WS ui_activity frame
        client.put("/api/config", json={"away_enabled": True, "auto_away_enabled": True})
        act = client.post("/api/station/activity", json={"source": "click"}).json()
        assert act["woke_from_away"] is True and act["away_enabled"] is False
        with client.websocket_connect("/ws/events") as ws:
            _ = ws.receive_json()
            ws.send_json({"action": "ui_activity", "source": "ws-test"})
            ack = ws.receive_json()
            assert ack["type"] == "ui_activity_ack"

        # Datastream search & TTL prune endpoint + config validation bounds
        engine.db.add_datastream_entry(3, "KD6HWZ", "[QSY CONFIRMED] 14105750 Hz")
        ds_filtered = client.get("/api/chat/datastream", params={"search": "QSY CONFIRMED"}).json()
        assert len(ds_filtered) == 1
        prune_res = client.post("/api/datastream/prune", json={"datastream_ttl_days": 14, "cqframe_ttl_days": 30}).json()
        assert prune_res["datastream_ttl_days"] == 14 and prune_res["cqframe_ttl_days"] == 30
        assert client.put("/api/config", json={"auto_away_timeout_sec": 0}).status_code == 400
        assert client.put("/api/config", json={"datastream_ttl_days": -1}).status_code == 400

        prev = client.post("/api/images/preview-shrink", json={"filename": "pic.jpg", "content_base64": b64}).json()
        assert prev["original_size"] == prev["original_size_bytes"]
        assert "reduction_pct" in prev

        class _DeadWs:
            async def send_json(self, _msg):
                raise RuntimeError("closed")

        dead = _DeadWs()
        main_mod.ws_hub.clients.append(dead)  # type: ignore[arg-type]
        asyncio.run(main_mod.ws_hub.broadcast({"type": "test"}))
        assert dead not in main_mod.ws_hub.clients
        engine.db.close()
