"""Comprehensive unit, state-machine, RF-pacing, persistence, and API tests for Hands-Off Two-Way VMail."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

from fastapi.testclient import TestClient
import pytest

from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.db_schema import LATEST_SCHEMA_VERSION, rewrite_sql
from xarac.kiss_engine import (
    build_beacon_frame,
    build_pathfinder_request_frame,
    build_pathfinder_response_frame,
    build_vmail_relay_notification_frame,
)
from xarac.main import app, engine as api_engine
from xarac.session_engine import XaracSessionEngine
from xarac.vmail_engine import FOLDER_INBOX, FOLDER_OUTBOX, FOLDER_SENT
from xarac.vmail_relay_planner import (
    build_relay_candidates,
    rank_email_gateways,
    rank_relay_candidates_async,
    resolve_target_locator,
)


def _make_engine(tmp_path: Path, **cfg_overrides: Any) -> XaracSessionEngine:
    params: dict[str, Any] = {
        "callsign": "K7NGS",
        "full_callsign": "K7NGS",
        "locator": "CN86rx",
        "data_dir": str(tmp_path),
        "auto_band_allowed": ["20m", "15m", "10m"],
        "grid_buster_url": "",
        "grid_buster_log_enabled": False,
        "grid_buster_auto_log_on_disconnect": False,
    }
    params.update(cfg_overrides)
    cfg = StationConfig(**params)
    db = XaracDatabase(tmp_path / "xarac.db")
    eng = XaracSessionEngine(config=cfg, db=db)
    # Speed up automator internal timings for fast deterministic tests
    eng.vmail_auto._loop_poll_sec = 0.05
    eng.vmail_auto._pf_listen_sec = 0.05
    eng.vmail_auto._connect_timeout_sec = 2.0
    eng.vmail_auto._delivery_timeout_sec = 3.0
    eng.vmail_auto._post_tx_disconnect_grace_sec = 0.02
    eng.vmail_auto._pickup_courtesy_delay_sec = 0.01
    eng.vmail_auto._pickup_no_mail_timeout_sec = 0.2
    eng.vmail_auto._direct_retry_backoff_base_sec = 300.0
    return eng


def _make_disconnect_mock(eng: XaracSessionEngine) -> AsyncMock:
    async def _disc() -> None:
        await eng.handle_modem_control_event("DISCONNECTED")

    return AsyncMock(side_effect=_disc)


def _seed_cqframe(
    db: XaracDatabase,
    callsign: str,
    *,
    band: str = "20m",
    freq: int = 14105000,
    snr: int = 4,
    locator: str = "EM12tq",
    vmail_parking: bool = True,
    email_gw: bool = False,
    hours_ago: float = 0.1,
) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = db.add_cqframe(
        frame_type_id=1,
        from_callsign=callsign,
        band=band,
        frequency=freq,
        bandwidth=500,
        snr=snr,
        locator=locator,
        data=f"BEACON {locator}",
        vmail_parking_allowed=vmail_parking,
        is_email_gateway=email_gw,
    )
    db.execute(
        "UPDATE cqframe SET cqframe_time = ?, creation_time = ? WHERE guid = ?",
        (ts, ts, row["guid"]),
    )


def test_schema_1630_migration_and_pruning(tmp_path: Path) -> None:
    """Verifies idempotent 1620 -> 1630 migration, MySQL rewrite, and TTL pruning of pathfinder_report & terminal jobs."""
    db_path = tmp_path / "upgrade_test.db"
    db = XaracDatabase(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION == 1630
    assert db.table_exists("pathfinder_report")
    assert db.table_exists("vmail_delivery_job")
    db.close()

    # Simulate an older v1620 DB missing the two new tables and re-open to verify migration
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE pathfinder_report")
    conn.execute("DROP TABLE vmail_delivery_job")
    conn.execute("DELETE FROM schema_version WHERE version >= 1630")
    conn.commit()
    conn.close()

    db2 = XaracDatabase(db_path)
    assert db2.get_schema_version() == 1630
    assert db2.table_exists("pathfinder_report")
    assert db2.table_exists("vmail_delivery_job")

    # Verify prefixed MySQL SQL rewrite covers both new canonical tables
    rewritten = rewrite_sql(
        "SELECT * FROM pathfinder_report JOIN vmail_delivery_job ON pathfinder_report.target_callsign = vmail_delivery_job.target_callsign WHERE state = ?",
        dialect="mysql",
        prefix="ic_705_",
        has_params=True,
    )
    assert "`ic_705_pathfinder_report`" in rewritten
    assert "`ic_705_vmail_delivery_job`" in rewritten
    assert "%s" in rewritten

    # Seed old & fresh pathfinder_report + terminal & active vmail_delivery_job rows and verify selective TTL pruning
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r_old = db2.add_pathfinder_report(source="rf_pathfinder", target_callsign="KL7QR", relay_callsign="WX5OKE", snr=3)
    db2.execute("UPDATE pathfinder_report SET creation_time = ? WHERE guid = ?", (old_ts, r_old["guid"]))
    db2.add_pathfinder_report(source="psk_varac", target_callsign="KL7QR", relay_callsign="K9AHO", snr=-2)

    db2.upsert_vmail_delivery_job(vmail_guid="vm-old-done", target_callsign="KL7QR", state="delivered")
    db2.execute("UPDATE vmail_delivery_job SET updated_at = ? WHERE vmail_guid = ?", (old_ts, "vm-old-done"))
    db2.upsert_vmail_delivery_job(vmail_guid="vm-active-watch", target_callsign="KL7QR", state="watching")
    db2.execute("UPDATE vmail_delivery_job SET updated_at = ? WHERE vmail_guid = ?", (old_ts, "vm-active-watch"))

    pruned = db2.prune_expired_records(datastream_ttl_days=14, cqframe_ttl_days=30, vmail_job_ttl_days=30)
    assert pruned["pathfinder_deleted"] == 1
    assert pruned["vmail_jobs_deleted"] == 1
    assert len(db2.get_pathfinder_reports(target_callsign="KL7QR")) == 1
    assert db2.get_vmail_delivery_job("vm-old-done") is None
    assert db2.get_vmail_delivery_job("vm-active-watch") is not None

    # Verify decoupled vmail_job_ttl_days: aggressive datastream_ttl_days=1 must NOT delete 10-day-old terminal job
    ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db2.upsert_vmail_delivery_job(vmail_guid="vm-recent-done", target_callsign="KL7QR", state="delivered")
    db2.execute("UPDATE vmail_delivery_job SET updated_at = ? WHERE vmail_guid = ?", (ten_days_ago, "vm-recent-done"))
    pruned_short = db2.prune_expired_records(datastream_ttl_days=1, cqframe_ttl_days=30, vmail_job_ttl_days=30)
    assert pruned_short["vmail_jobs_deleted"] == 0
    assert db2.get_vmail_delivery_job("vm-recent-done") is not None
    db2.close()


def test_config_vmail_auto_bounds_validation() -> None:
    cfg = StationConfig()
    errs_ok = cfg.update_from_dict(
        {
            "vmail_auto_deliver_enabled": "false",
            "vmail_auto_watch_minutes": 90,
            "vmail_auto_min_tx_interval_sec": 45,
            "vmail_auto_max_tx_per_hour": 6,
            "vmail_auto_pf_cooldown_sec": 1200,
            "vmail_auto_pickup_cooldown_sec": 600,
            "vmail_auto_pickup_idle_disconnect_sec": 12,
            "vmail_auto_max_direct_attempts": 2,
            "vmail_auto_max_relay_attempts": 4,
        }
    )
    assert errs_ok == []
    assert cfg.vmail_auto_deliver_enabled is False
    assert cfg.vmail_auto_watch_minutes == 90
    assert cfg.vmail_auto_max_tx_per_hour == 6

    errs_bad = cfg.update_from_dict(
        {
            "vmail_auto_watch_minutes": 2,
            "vmail_auto_min_tx_interval_sec": 5,
            "vmail_auto_max_tx_per_hour": 99,
            "vmail_auto_pf_cooldown_sec": 10,
            "vmail_auto_pickup_cooldown_sec": 10,
            "vmail_auto_pickup_idle_disconnect_sec": 1,
            "vmail_auto_max_direct_attempts": 0,
            "vmail_auto_max_relay_attempts": 10,
        }
    )
    assert len(errs_bad) == 8


@pytest.mark.asyncio
async def test_passive_pathfinder_correlation_and_psk_persistence(tmp_path: Path) -> None:
    """Overheard `^N3MEL` followed by `~41F1` to the same requester correlates and persists to `pathfinder_report`."""
    eng = _make_engine(tmp_path)
    try:
        # Another station (K7ABC) broadcasts ^N3MEL
        req_kiss = build_pathfinder_request_frame("K7ABC", "N3MEL")
        await eng.handle_modem_kiss_frame(req_kiss)

        # Relay WB7OND replies ~41F1 (-9 dB, 20m, 1h ago) addressed to K7ABC (not us!)
        resp_kiss = build_pathfinder_response_frame("WB7OND", "K7ABC", "N3MEL", snr=-9, band="20m", last_seen="", age_hours=1)
        await eng.handle_modem_kiss_frame(resp_kiss)

        reports = eng.db.get_pathfinder_reports(target_callsign="N3MEL")
        assert len(reports) == 1
        assert reports[0]["source"] == "rf_pathfinder_passive"
        assert reports[0]["relay_callsign"] == "WB7OND"
        assert reports[0]["snr"] == -9
        assert reports[0]["band"] == "20m"
        assert reports[0]["age_hours"] == 1

        # Also persist PSKReporter callsign spots (deduplicating identical observations)
        now_ts = time.time()
        spots = [
            {
                "sender": "N3MEL",
                "receiver": "WX5OKE",
                "role": "tx",
                "is_varac": True,
                "band": "20m",
                "frequency_hz": 14105000,
                "snr": -3,
                "timestamp": now_ts,
                "sender_grid": "FN20ab",
                "receiver_grid": "EM12tq",
            },
            # Reverse direction (N3MEL receiving) should not be stored as a relay that heard N3MEL
            {
                "sender": "K9AHO",
                "receiver": "N3MEL",
                "role": "rx",
                "is_varac": True,
                "band": "20m",
                "frequency_hz": 14105000,
                "snr": 2,
                "timestamp": now_ts,
                "sender_grid": "EM12tq",
                "receiver_grid": "FN20ab",
            },
        ]
        saved = eng.vmail.record_psk_spots_as_path_reports("N3MEL", spots)
        assert saved == 1
        all_reports = eng.db.get_pathfinder_reports(target_callsign="N3MEL")
        assert {r["source"] for r in all_reports} == {"rf_pathfinder_passive", "psk_varac"}
        assert resolve_target_locator(eng.db, "N3MEL") == "FN20AB"
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_two_hop_relay_scoring_pf_psk_voacap_and_skip_zone(tmp_path: Path) -> None:
    """Verifies two-hop ranking prefers RF PF > PSK > VOACAP, penalizes VOACAP skip-zone, and honors allowed bands."""
    eng = _make_engine(tmp_path, grid_buster_url="https://grid-buster.test")
    try:
        eng.db.upsert_contact("KL7QR", locator="DM33uq")
        eng.db.upsert_contact("N0BLK", is_blocked=1)

        # Seed candidate <S:V> stations:
        # 1. WX5OKE (20m, strong RX +6, multi-hour uptime, RF PF proof)
        for hr in range(1, 16):
            _seed_cqframe(eng.db, "WX5OKE", band="20m", snr=6, locator="EM12tq", hours_ago=hr * 1.0)
        # 2. K9AHO (20m, strong RX +5, PSK spotter + good VOACAP skywave)
        _seed_cqframe(eng.db, "K9AHO", band="20m", snr=5, locator="EM13ab", hours_ago=0.2)
        # 3. K6SKIP (20m, very strong RX +12, NO PF/PSK, and inside VOACAP skip zone to DM33uq!)
        _seed_cqframe(eng.db, "K6SKIP", band="20m", snr=12, locator="DM13cd", hours_ago=0.1)
        # 4. W4GOOD (20m, RX +3, NO PF/PSK, strong VOACAP skywave)
        _seed_cqframe(eng.db, "W4GOOD", band="20m", snr=3, locator="EM73ef", hours_ago=0.2)
        # 5. Excluded stations: blocked, non-parking, unapproved 40m band, self, target
        _seed_cqframe(eng.db, "N0BLK", band="20m", snr=15, locator="EM12tq", hours_ago=0.1)
        _seed_cqframe(eng.db, "K7NOPK", band="20m", snr=15, vmail_parking=False, hours_ago=0.1)
        _seed_cqframe(eng.db, "W7FORTY", band="40m", freq=7105000, snr=15, hours_ago=0.1)
        _seed_cqframe(eng.db, "K7NGS", band="20m", snr=15, hours_ago=0.1)
        _seed_cqframe(eng.db, "KL7QR", band="20m", snr=15, hours_ago=0.1)

        # Persist RF Path Finder proof for WX5OKE and PSK proof for K9AHO
        eng.db.add_pathfinder_report(source="rf_pathfinder", target_callsign="KL7QR", relay_callsign="WX5OKE", band="20m", snr=4)
        eng.db.add_pathfinder_report(source="psk_varac", target_callsign="KL7QR", relay_callsign="K9AHO", band="20m", snr=-1)

        voacap_mock = {
            "ok": True,
            "solar_ssn": 135.0,
            "results": {
                "WX5OKE:20m": {"snr_db": -2.0, "propagation_mode": "skywave", "in_skip_zone": False, "distance_km": 1450.0},
                "K9AHO:20m": {"snr_db": -4.0, "propagation_mode": "skywave", "in_skip_zone": False, "distance_km": 1520.0},
                "K6SKIP:20m": {"snr_db": -25.0, "propagation_mode": "skip_zone", "in_skip_zone": True, "distance_km": 420.0},
                "W4GOOD:20m": {"snr_db": 2.0, "propagation_mode": "skywave", "in_skip_zone": False, "distance_km": 2400.0},
            },
        }
        eng.integrations.evaluate_voacap_paths = AsyncMock(return_value=voacap_mock)  # type: ignore[method-assign]

        res = await rank_relay_candidates_async(eng.db, eng.config, eng.integrations, "KL7QR", active_band="20m")
        assert res["voacap_used"] is True
        assert res["target_locator"] == "DM33UQ"
        calls = [c["callsign"] for c in res["candidates"]]
        assert calls == ["WX5OKE", "K9AHO", "W4GOOD", "K6SKIP"]
        assert "N0BLK" not in calls
        assert "K7NOPK" not in calls
        assert "W7FORTY" not in calls
        assert res["candidates"][0]["verified_two_hop"] is True
        assert res["candidates"][3]["in_skip_zone"] is True

        # Offline fallback (no VOACAP) still ranks cleanly with geometric fallback
        offline = build_relay_candidates(eng.db, eng.config, "KL7QR", active_band="20m")
        assert offline["candidates"][0]["callsign"] == "WX5OKE"

        # Email gateway ranking respects <S:E> and allowed bands
        _seed_cqframe(eng.db, "VO1CBL", band="20m", snr=3, vmail_parking=False, email_gw=True, hours_ago=0.1)
        _seed_cqframe(eng.db, "W0EG40", band="40m", freq=7105000, snr=12, email_gw=True, hours_ago=0.1)
        gws = rank_email_gateways(eng.db, eng.config, active_band="20m")
        assert [g["callsign"] for g in gws] == ["VO1CBL"]
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_voacap_client_http_and_offline_fallback(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, grid_buster_url="https://grid-buster.test")
    try:
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "solar_ssn": 140,
            "solar_flux_f107": 175.2,
            "utc_time": "2026-11-30T19:00Z",
            "results": {"WX5OKE:20m": {"snr_db": -3.5, "in_skip_zone": False, "propagation_mode": "skywave", "distance_km": 1500}},
        }
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value.post = AsyncMock(return_value=fake_resp)
        with patch("xarac.integrations.httpx.AsyncClient", return_value=mock_client):
            res = await eng.integrations.evaluate_voacap_paths(
                tx_lat=33.5,
                tx_lon=-112.0,
                paths=[{"id": "WX5OKE:20m", "lat": 32.7, "lon": -97.3, "freq_mhz": 14.105}],
            )
        assert res["ok"] is True
        assert res["solar_ssn"] == 140.0
        assert res["results"]["WX5OKE:20m"]["propagation_mode"] == "skywave"

        # Unset URL degrades cleanly
        eng.config.grid_buster_url = ""
        off = await eng.integrations.evaluate_voacap_paths(
            tx_lat=33.5,
            tx_lon=-112.0,
            paths=[{"id": "WX5OKE:20m", "lat": 32.7, "lon": -97.3, "freq_mhz": 14.105}],
        )
        assert off["ok"] is False
    finally:
        await eng.shutdown()
        eng.db.close()


def test_respectful_rf_pacing_and_pf_cooldown(tmp_path: Path) -> None:
    """Enforces minimum TX interval, rolling 1h TX budget, Path Finder cooldown, and progressive direct backoff."""
    eng = _make_engine(
        tmp_path,
        vmail_auto_min_tx_interval_sec=60,
        vmail_auto_max_tx_per_hour=3,
        vmail_auto_pf_cooldown_sec=1800,
        vmail_auto_max_direct_attempts=3,
    )
    va = eng.vmail_auto
    t0 = 10000.0
    assert va.tx_pacing_wait_sec(now=t0) == 0.0

    # After TX #1, must wait 60s before TX #2
    va.record_tx_attempt(now=t0)
    assert va.tx_pacing_wait_sec(now=t0 + 10.0) == pytest.approx(50.0, abs=0.1)
    assert va.tx_pacing_wait_sec(now=t0 + 61.0) == 0.0

    # Hit hourly cap of 3 TX
    va.record_tx_attempt(now=t0 + 65.0)
    va.record_tx_attempt(now=t0 + 130.0)
    # Even 100s after TX #3, rolling 1h budget blocks until TX #1 expires (t0 + 3600)
    assert va.tx_pacing_wait_sec(now=t0 + 230.0) > 3300.0
    assert va.tx_pacing_wait_sec(now=t0 + 3601.0) == 0.0

    # Path Finder skipped if fresh RF PF report already exists in DB
    assert va._can_send_pathfinder_for_target("KL7QR") is True
    eng.db.add_pathfinder_report(source="rf_pathfinder", target_callsign="KL7QR", relay_callsign="WX5OKE", snr=2)
    assert va._can_send_pathfinder_for_target("KL7QR") is False

    # Progressive direct retry backoff: 5m after 1st fail, 15m after 2nd, inf at max (3)
    va._last_direct_by_target["KL7QR"] = t0
    assert va._direct_retry_wait_sec("KL7QR", 1, now=t0 + 60.0) == pytest.approx(240.0)
    assert va._direct_retry_wait_sec("KL7QR", 2, now=t0 + 60.0) == pytest.approx(840.0)
    assert va._direct_retry_wait_sec("KL7QR", 3, now=t0 + 5000.0) == float("inf")
    eng.db.close()


@pytest.mark.asyncio
async def test_stage1_direct_delivery_and_auto_disconnect(tmp_path: Path) -> None:
    """Stage 1 succeeds on first direct connect -> <SMR> moves VMail to Sent -> auto-disconnects without auto-logging."""
    eng = _make_engine(tmp_path, grid_buster_log_enabled=True, grid_buster_auto_log_on_disconnect=True)
    try:
        vmail = eng.vmail.compose_vmail(to_callsign="KK6QMS", subject="Direct Test", msg="Hello direct!", folder_id=FOLDER_OUTBOX)
        job = await eng.vmail_auto.enroll_outbox_vmail(vmail)
        assert job is not None and job["state"] == "pending"

        async def _fake_connect(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            eng.modem.state.link_state = "CONNECTING"

            async def _sim_qso() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                # Partner greets without AWQ so handshake + <SM> queue immediately
                await eng.handle_modem_data_bytes(f"22 de {call} <R+04> <S:V>".encode())
                await asyncio.sleep(0.01)
                # Partner confirms VMail with 5 <SMR>
                await eng.handle_modem_data_bytes(b"5 <SMR>")

            asyncio.create_task(_sim_qso())

        eng.modem.connect_station = AsyncMock(side_effect=_fake_connect)  # type: ignore[method-assign]
        eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]
        eng.integrations.push_qso_to_grid_buster = AsyncMock()  # type: ignore[method-assign]

        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)

        vm_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (vmail["guid"],))
        assert vm_after is not None and int(vm_after["folder_id"]) == FOLDER_SENT
        job_after = eng.db.get_vmail_delivery_job(vmail["guid"])
        assert job_after is not None and job_after["state"] == "delivered"
        assert eng.modem.state.link_state == "DISCONNECTED"
        eng.integrations.push_qso_to_grid_buster.assert_not_awaited()
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_stage2_watch_beacon_wakeup_and_stage4_relay_fallback(tmp_path: Path) -> None:
    """Tests Stage 1 fail -> Stage 2 PF -> Stage 3 watch + beacon auto-send, and Stage 4 relay fallthrough on <SMFP>."""
    eng = _make_engine(tmp_path, vmail_auto_min_tx_interval_sec=15)
    try:
        _seed_cqframe(eng.db, "WX5OKE", band="20m", snr=7, locator="EM12tq", hours_ago=0.1)
        _seed_cqframe(eng.db, "K9AHO", band="20m", snr=5, locator="EM13ab", hours_ago=0.1)
        eng.db.add_pathfinder_report(source="rf_pathfinder", target_callsign="N3MEL", relay_callsign="WX5OKE", band="20m", snr=4)
        eng.db.add_pathfinder_report(source="psk_varac", target_callsign="N3MEL", relay_callsign="K9AHO", band="20m", snr=1)

        # --- Scenario A: Direct fail -> Watching -> Beacon wakes -> Direct Delivery ---
        v1 = eng.vmail.compose_vmail(to_callsign="KL7QR", subject="Watch Test", msg="Wait for beacon", folder_id=FOLDER_OUTBOX)
        await eng.vmail_auto.enroll_outbox_vmail(v1)
        eng.modem.send_kiss_frame = AsyncMock()  # type: ignore[method-assign]
        eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]

        connect_calls: list[str] = []

        async def _connect_fail_then_ok(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            connect_calls.append(call)
            eng.modem.state.link_state = "CONNECTING"
            if len(connect_calls) == 1:
                asyncio.create_task(eng.handle_modem_control_event("DISCONNECTED"))
            else:
                async def _ok() -> None:
                    await asyncio.sleep(0.01)
                    await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                    await eng.handle_modem_data_bytes(f"22 de {call} <R+01> <S:V>".encode())
                    await asyncio.sleep(0.01)
                    await eng.handle_modem_data_bytes(b"5 <SMR>")
                asyncio.create_task(_ok())

        eng.modem.connect_station = AsyncMock(side_effect=_connect_fail_then_ok)  # type: ignore[method-assign]

        # Step 1: Direct fail -> Stage 2 Path Finder -> Stage 3 Watching (holds band!)
        await eng.vmail_auto._step_once()
        j1 = eng.db.get_vmail_delivery_job(v1["guid"])
        assert j1 is not None and j1["state"] == "watching"
        assert eng.vmail_auto.is_holding_band() is True

        # Clear pacing timers to simulate target beaconing 10 minutes later
        eng.vmail_auto._tx_timestamps.clear()
        eng.vmail_auto._last_direct_by_target.clear()
        assert eng.vmail_auto.should_suppress_smp_for_callsign("KL7QR") is True

        # KL7QR beacons on RF -> triggers immediate direct delivery on next step
        eng.modem.send_kiss_frame.reset_mock()
        await eng.handle_modem_kiss_frame(build_beacon_frame("KL7QR", "DM33uq"))
        # Verify <SMP> was suppressed because we are connecting directly!
        eng.modem.send_kiss_frame.assert_not_awaited()

        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)
        j1_done = eng.db.get_vmail_delivery_job(v1["guid"])
        assert j1_done is not None and j1_done["state"] == "delivered"

        # --- Scenario B: Watch expired -> Relay #1 rejects <SMFP> -> Relay #2 accepts <SMR> ---
        v2 = eng.vmail.compose_vmail(to_callsign="N3MEL", subject="Relay Test", msg="Park via best relay", folder_id=FOLDER_OUTBOX)
        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v2["guid"],
            target_callsign="N3MEL",
            state="watching",
            watch_band="20m",
            watch_freq_hz=14105000,
            watch_expires_at=expired_iso,
        )
        relay_calls: list[str] = []

        async def _relay_connect(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            relay_calls.append(call)
            eng.modem.state.link_state = "CONNECTING"

            async def _sim() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                await eng.handle_modem_data_bytes(f"22 de {call} <R+03> <S:V>".encode())
                await asyncio.sleep(0.01)
                if call == "WX5OKE":
                    await eng.handle_modem_data_bytes(b"6 <SMFP>")
                else:
                    await eng.handle_modem_data_bytes(b"5 <SMR>")

            asyncio.create_task(_sim())

        eng.modem.connect_station = AsyncMock(side_effect=_relay_connect)  # type: ignore[method-assign]
        eng.vmail_auto._tx_timestamps.clear()

        # Step transitions expired watch -> relay_trying
        await eng.vmail_auto._step_once()
        assert eng.db.get_vmail_delivery_job(v2["guid"])["state"] == "relay_trying"

        # Step tries relay #1 (WX5OKE), gets <SMFP>, clears via_callsign and records tried_relays
        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)
        j2_mid = eng.db.get_vmail_delivery_job(v2["guid"])
        assert j2_mid is not None and j2_mid["state"] == "relay_trying"
        assert "WX5OKE" in json.loads(j2_mid["tried_relays_json"])

        # Clear pacing interval and step again -> tries relay #2 (K9AHO) -> <SMR> -> parked!
        eng.vmail_auto._tx_timestamps.clear()
        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)
        j2_done = eng.db.get_vmail_delivery_job(v2["guid"])
        assert j2_done is not None and j2_done["state"] == "parked"
        assert j2_done["chosen_relay"] == "K9AHO"
        assert relay_calls == ["WX5OKE", "K9AHO"]
        v2_after = eng.db.query_one("SELECT folder_id, via_callsign FROM vmail WHERE guid = ?", (v2["guid"],))
        assert v2_after is not None and int(v2_after["folder_id"]) == FOLDER_SENT
        assert v2_after["via_callsign"] == "K9AHO"
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_inbound_smp_auto_pickup_and_cooldown(tmp_path: Path) -> None:
    """Inbound <SMP> addressed to MYCALL triggers automatic pickup of 2 waiting VMails, auto-disconnects, and enforces backoff."""
    eng = _make_engine(tmp_path, vmail_auto_pickup_idle_disconnect_sec=5)
    eng.vmail_auto._pickup_no_mail_timeout_sec = 0.5
    # Shorten post-SMR idle disconnect for test speed by overriding config attr directly
    eng.config.vmail_auto_pickup_idle_disconnect_sec = 1  # type: ignore[assignment]
    try:
        # 1. Overheard <SMP> addressed to W1AW (NOT us) -> ignored
        await eng.handle_modem_kiss_frame(build_vmail_relay_notification_frame("WX5OKE", "W1AW"))
        assert len(eng.vmail_auto._pickup_queue) == 0

        # 2. <SMP> addressed to K7NGS -> queued for automatic pickup
        await eng.handle_modem_kiss_frame(build_vmail_relay_notification_frame("WX5OKE", "K7NGS"))
        assert len(eng.vmail_auto._pickup_queue) == 1
        await asyncio.sleep(0.02)

        async def _pickup_connect(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            eng.modem.state.link_state = "CONNECTING"

            async def _sim_relay() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                # Relay delivers 2 parked VMails back-to-back
                m1 = "<SM><FRM:KL7QR><TO:K7NGS><SBJ:First><MSG:Hello 1>"
                m2 = "<SM><FRM:N3MEL><TO:K7NGS><SBJ:Second><MSG:Hello 2>"
                await eng.handle_modem_data_bytes(f"{len(m1)} {m1}".encode())
                await asyncio.sleep(0.05)
                await eng.handle_modem_data_bytes(f"{len(m2)} {m2}".encode())
                # Wait briefly for idle disconnect to fire cleanly

            asyncio.create_task(_sim_relay())

        eng.modem.connect_station = AsyncMock(side_effect=_pickup_connect)  # type: ignore[method-assign]
        eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]
        # Override idle timer to 0.08s inside on_vmail_rx_received by monkeypatching _arm_pickup_disconnect_timer
        orig_arm = eng.vmail_auto._arm_pickup_disconnect_timer
        eng.vmail_auto._arm_pickup_disconnect_timer = lambda _d: orig_arm(0.08)  # type: ignore[method-assign]

        await eng.vmail_auto._step_once()

        inbox = eng.vmail.list_vmails(folder_id=FOLDER_INBOX)
        assert len(inbox) == 2
        assert {m["subject"] for m in inbox} == {"First", "Second"}
        assert eng.modem.state.link_state == "DISCONNECTED"

        # 3. Duplicate <SMP> from same relay within cooldown is suppressed
        await eng.handle_modem_kiss_frame(build_vmail_relay_notification_frame("WX5OKE", "K7NGS"))
        assert len(eng.vmail_auto._pickup_queue) == 0
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_email_gateway_and_explicit_via_auto_delivery(tmp_path: Path) -> None:
    """Verifies callsign-free Email GW auto-delivery (<SMR> -> <ER>) and explicit Via Relay parking."""
    eng = _make_engine(tmp_path)
    try:
        _seed_cqframe(eng.db, "VO1CBL", band="20m", snr=5, email_gw=True, vmail_parking=True, hours_ago=0.1)
        eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]

        # 1. Callsign-free Email Gateway VMail
        em = eng.vmail.compose_vmail(
            to_callsign="",
            recipient_email="op@example.org",
            subject="Email Auto Test",
            msg="Sent hands-off via best SMTP gateway",
            folder_id=FOLDER_OUTBOX,
        )
        await eng.vmail_auto.enroll_outbox_vmail(em)

        async def _eg_connect(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            eng.modem.state.link_state = "CONNECTING"

            async def _sim() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                await eng.handle_modem_data_bytes(f"23 de {call} <R+02> <S:VE>".encode())
                await asyncio.sleep(0.02)
                await eng.handle_modem_data_bytes(b"5 <SMR>")
                await asyncio.sleep(0.02)
                await eng.handle_modem_data_bytes(b"4 <ER>")

            asyncio.create_task(_sim())

        eng.modem.connect_station = AsyncMock(side_effect=_eg_connect)  # type: ignore[method-assign]
        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)

        em_after = eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (em["guid"],))
        assert em_after is not None and int(em_after["folder_id"]) == FOLDER_SENT
        assert eng.db.get_vmail_delivery_job(em["guid"])["state"] == "delivered"

        # 2. Explicit Via Relay skips 2h recipient watch and parks straight on VO1CBL
        eng.vmail_auto._tx_timestamps.clear()
        v_via = eng.vmail.compose_vmail(
            to_callsign="N3MEL",
            via_callsign="VO1CBL",
            subject="Explicit Via",
            msg="Direct park on chosen relay",
            folder_id=FOLDER_OUTBOX,
        )
        await eng.vmail_auto.enroll_outbox_vmail(v_via)

        async def _via_connect(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            assert call == "VO1CBL"
            eng.modem.state.link_state = "CONNECTING"

            async def _sim() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                await eng.handle_modem_data_bytes(f"23 de {call} <R+02> <S:VE>".encode())
                await asyncio.sleep(0.02)
                await eng.handle_modem_data_bytes(b"5 <SMR>")

            asyncio.create_task(_sim())

        eng.modem.connect_station = AsyncMock(side_effect=_via_connect)  # type: ignore[method-assign]
        await eng.vmail_auto._step_once()
        await asyncio.sleep(0.05)
        assert eng.db.get_vmail_delivery_job(v_via["guid"])["state"] == "parked"
    finally:
        await eng.shutdown()
        eng.db.close()


def test_vmail_automation_rest_endpoints(tmp_path: Path) -> None:
    """Tests all new REST API routes for auto-deliver status, start, park-now, cancel, relay-candidates, and PF history."""
    orig_db = api_engine.db
    orig_vmail_db = api_engine.vmail.db
    orig_sched_db = api_engine.scheduler.db
    orig_analytics_db = api_engine.analytics.db
    orig_ptt = api_engine.config.ptt_disabled
    test_db = XaracDatabase(tmp_path / "api_vmail_auto.db")
    api_engine.db = test_db
    api_engine.vmail.db = test_db
    api_engine.scheduler.db = test_db
    api_engine.analytics.db = test_db
    api_engine.config.ptt_disabled = True  # Prevent live TX during API test
    try:
        _seed_cqframe(test_db, "WX5OKE", band="20m", snr=6, locator="EM12tq", hours_ago=0.1)
        test_db.add_pathfinder_report(source="rf_pathfinder", target_callsign="KL7QR", relay_callsign="WX5OKE", band="20m", snr=3)

        client = TestClient(app)

        # Create Outbox VMail -> auto-enrolls delivery job
        resp = client.post(
            "/api/vmail",
            json={"to_callsign": "KL7QR", "subject": "API Auto", "msg": "Hello API", "folder_id": 3},
        )
        assert resp.status_code == 200
        vguid = resp.json()["guid"]

        st = client.get("/api/vmail/auto-deliver/status")
        assert st.status_code == 200
        assert any(j["vmail_guid"] == vguid for j in st.json()["jobs"])

        cands = client.get("/api/vmail/relay-candidates/KL7QR?refresh_psk=0")
        assert cands.status_code == 200
        assert cands.json()["candidates"][0]["callsign"] == "WX5OKE"

        hist = client.get("/api/vmail/pathfinder/history?target=KL7QR")
        assert hist.status_code == 200
        assert hist.json()["count"] == 1

        park = client.post(f"/api/vmail/auto-deliver/{vguid}/park-now", json={"relay_callsign": "WX5OKE"})
        assert park.status_code == 200
        assert park.json()["job"]["state"] == "relay_trying"
        assert park.json()["job"]["chosen_relay"] == "WX5OKE"

        cancel = client.post(f"/api/vmail/auto-deliver/{vguid}/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["job"]["state"] == "cancelled"

        restart = client.post(f"/api/vmail/auto-deliver/{vguid}/start", json={"watch_minutes": 60, "auto_park": True})
        assert restart.status_code == 200
        assert restart.json()["job"]["state"] == "pending"
    finally:
        api_engine.db = orig_db
        api_engine.vmail.db = orig_vmail_db
        api_engine.scheduler.db = orig_sched_db
        api_engine.analytics.db = orig_analytics_db
        api_engine.config.ptt_disabled = orig_ptt
        test_db.close()


@pytest.mark.asyncio
async def test_watch_band_following_psk_spots_and_pf_direct_reply(tmp_path: Path) -> None:
    """Verifies PSKReporter band-following during watch (within allowed bands) and direct «R±XX» PF wakeup."""
    eng = _make_engine(
        tmp_path,
        grid_buster_url="https://grid-buster.test",
        vmail_auto_watch_follow_spots=True,
        auto_band_cooldown_sec=30,
    )
    try:
        eng.modem.send_kiss_frame = AsyncMock()  # type: ignore[method-assign]
        eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]

        # 1. Stage 2 Path Finder receives direct «R-03» reply from target -> immediately retries direct connect
        v1 = eng.vmail.compose_vmail(to_callsign="K6DIR", subject="PF Direct", msg="Direct PF hit", folder_id=FOLDER_OUTBOX)
        job1 = eng.db.upsert_vmail_delivery_job(vmail_guid=v1["guid"], target_callsign="K6DIR", state="gathering_path")
        eng.integrations.fetch_grid_buster_callsign_spots = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "ok": True,
                "spots": [
                    {
                        "sender": "K6DIR",
                        "receiver": "WX5OKE",
                        "role": "tx",
                        "is_varac": True,
                        "band": "20m",
                        "frequency_hz": 14105000,
                        "snr": -4,
                        "timestamp": time.time(),
                        "sender_grid": "DM04ab",
                        "receiver_grid": "EM12tq",
                    }
                ],
            }
        )

        async def _send_pf_and_reply(_frame: bytes) -> None:
            async def _reply() -> None:
                await asyncio.sleep(0.01)
                from xarac.kiss_engine import build_pathfinder_direct_response_frame

                await eng.handle_modem_kiss_frame(build_pathfinder_direct_response_frame("K6DIR", "K7NGS", -3))

            asyncio.create_task(_reply())

        async def _direct_ok(call: str, via: str = "", bw_hz: int = 2300, is_ping: bool = False) -> None:
            _ = via, bw_hz, is_ping
            eng.modem.state.link_state = "CONNECTING"

            async def _sim() -> None:
                await asyncio.sleep(0.01)
                await eng.handle_modem_control_event(f"CONNECTED K7NGS {call} NARROW")
                await eng.handle_modem_data_bytes(f"22 de {call} <R-03> <S:V>".encode())
                await asyncio.sleep(0.01)
                await eng.handle_modem_data_bytes(b"5 <SMR>")

            asyncio.create_task(_sim())

        eng.modem.send_kiss_frame = AsyncMock(side_effect=_send_pf_and_reply)  # type: ignore[method-assign]
        eng.modem.connect_station = AsyncMock(side_effect=_direct_ok)  # type: ignore[method-assign]
        eng.vmail_auto._pf_listen_sec = 0.2

        await eng.vmail_auto._execute_gather_path_and_watch(job1)
        await asyncio.sleep(0.05)
        assert eng.db.get_vmail_delivery_job(v1["guid"])["state"] == "delivered"

        # 2. Watch band-following pivots 20m -> 15m when fresh VARAC PSK spot arrives on allowed band 15m
        v2 = eng.vmail.compose_vmail(to_callsign="W7MOV", subject="Band Follow", msg="Follow me", folder_id=FOLDER_OUTBOX)
        future_iso = (datetime.now(timezone.utc) + timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v2["guid"],
            target_callsign="W7MOV",
            state="watching",
            watch_band="20m",
            watch_freq_hz=14105000,
            watch_expires_at=future_iso,
        )
        eng.rig.state.band = "20m"
        eng.rig.state.frequency_hz = 14105000
        eng._last_qso_or_manual_tune_ts = 0.0
        eng.vmail_auto._watch_psk_refresh_sec = 0.0
        eng.integrations.fetch_grid_buster_callsign_spots = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "ok": True,
                "spots": [
                    {
                        "sender": "W7MOV",
                        "receiver": "K9AHO",
                        "role": "tx",
                        "is_varac": True,
                        "band": "15m",
                        "frequency_hz": 21105000,
                        "snr": -2,
                        "timestamp": time.time(),
                        "sender_grid": "CN87ab",
                        "receiver_grid": "EM12tq",
                    }
                ],
            }
        )
        await eng.vmail_auto._step_once()
        j2_after = eng.db.get_vmail_delivery_job(v2["guid"])
        assert j2_after is not None and j2_after["watch_band"] == "15m"
        assert eng.rig.state.band == "15m"
        assert eng.rig.state.frequency_hz == 21105000
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_confirm_mode_relay_ready_exhaustion_and_restart_resume(tmp_path: Path) -> None:
    """Verifies auto_park=False pauses at relay_ready, relay exhaustion marks failed safely, and restart resumes watch."""
    eng = _make_engine(tmp_path, vmail_auto_park_enabled=False, vmail_auto_max_relay_attempts=1)
    try:
        # 1. With auto_park_enabled=False, watch expiry pauses at relay_ready instead of transmitting
        v1 = eng.vmail.compose_vmail(to_callsign="K1WAIT", subject="Confirm First", msg="Hold for click", folder_id=FOLDER_OUTBOX)
        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v1["guid"],
            target_callsign="K1WAIT",
            state="watching",
            watch_band="20m",
            watch_freq_hz=14105000,
            watch_expires_at=expired_iso,
        )
        _seed_cqframe(eng.db, "WX5OKE", band="20m", snr=5, hours_ago=0.1)
        await eng.vmail_auto._step_once()
        j1 = eng.db.get_vmail_delivery_job(v1["guid"])
        assert j1 is not None and j1["state"] == "relay_ready"

        # 2. Relay exhaustion with no remaining candidates -> failed, VMail safely stays in Outbox
        v2 = eng.vmail.compose_vmail(to_callsign="K2FAIL", subject="No Relays", msg="Exhaust test", folder_id=FOLDER_OUTBOX)
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v2["guid"],
            target_callsign="K2FAIL",
            state="relay_trying",
            tried_relays_json=json.dumps(["WX5OKE"]),
        )
        await eng.vmail_auto._step_once()
        j2 = eng.db.get_vmail_delivery_job(v2["guid"])
        assert j2 is not None and j2["state"] == "failed"
        assert eng.db.query_one("SELECT folder_id FROM vmail WHERE guid = ?", (v2["guid"],))["folder_id"] == FOLDER_OUTBOX

        # 3. Urgent <SMU> takes priority at front of pickup queue; blocked relay is ignored
        eng.db.upsert_contact("N0BLK", is_blocked=1)
        assert (
            await eng.vmail_auto.on_relay_notify_received(
                from_callsign="N0BLK", to_callsign="K7NGS", band="20m", frequency_hz=14105000, snr=5, message="<SMP>"
            )
            is False
        )
        assert (
            await eng.vmail_auto.on_relay_notify_received(
                from_callsign="K9AHO", to_callsign="K7NGS", band="20m", frequency_hz=14105000, snr=4, message="<SMP>"
            )
            is True
        )
        assert (
            await eng.vmail_auto.on_relay_notify_received(
                from_callsign="W0URG", to_callsign="K7NGS", band="20m", frequency_hz=14105000, snr=6, message="<SMU>"
            )
            is True
        )
        assert eng.vmail_auto._pickup_queue[0]["relay_callsign"] == "W0URG"

        # 4. Persisted active watch survives engine restart and respects ptt_disabled
        v3 = eng.vmail.compose_vmail(to_callsign="K3BOOT", subject="Resume", msg="Survive restart", folder_id=FOLDER_OUTBOX)
        future_iso = (datetime.now(timezone.utc) + timedelta(minutes=75)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v3["guid"],
            target_callsign="K3BOOT",
            state="watching",
            watch_band="20m",
            watch_freq_hz=14105000,
            watch_expires_at=future_iso,
        )
    finally:
        await eng.shutdown()
        eng.db.close()

    # Re-open same DB in a brand-new engine with ptt_disabled=True
    eng2 = _make_engine(tmp_path, ptt_disabled=True)
    try:
        st = eng2.vmail_auto.get_status_dict()
        assert eng2.vmail_auto.is_holding_band() is True
        assert any(j["vmail_guid"] == v3["guid"] and j["watch_remaining_sec"] > 3600 for j in st["active_jobs"])
        assert eng2.vmail_auto._is_idle_for_rf_action() is False
    finally:
        await eng2.shutdown()
        eng2.db.close()


@pytest.mark.asyncio
async def test_run_loop_wake_coalescing_exception_recovery_and_stop(tmp_path: Path) -> None:
    """Tests `_run_loop()` start/sleep/wake/burst-coalescing/exception-recovery/stop without busy-spinning."""
    eng = _make_engine(tmp_path)
    va = eng.vmail_auto
    va._loop_poll_sec = 5.0
    va._loop_min_yield_sec = 0.02
    steps: list[int] = []
    step_done = asyncio.Event()

    async def _fake_step() -> None:
        idx = len(steps) + 1
        steps.append(idx)
        if idx == 1:
            # Simulate a wake() arriving DURING _step_once() — must NOT be lost!
            va.wake()
            va.wake()
            va.wake()
        elif idx == 2:
            # Simulate a transient unexpected error — loop must log & keep running!
            raise RuntimeError("transient test error")
        elif idx >= 3:
            step_done.set()

    va._step_once = AsyncMock(side_effect=_fake_step)  # type: ignore[method-assign]
    try:
        va.start()
        # Step 1 fires immediately, wake() during step 1 triggers coalesced step 2 (not 3 extra tight-loop steps)
        await asyncio.sleep(0.08)
        assert len(steps) == 2

        # Loop is now cleanly asleep waiting on _wake_event (poll=5s); firing wake() immediately runs step 3
        va.wake()
        await asyncio.wait_for(step_done.wait(), timeout=0.5)
        assert len(steps) == 3

        # Confirm loop stays asleep without busy-spinning
        await asyncio.sleep(0.06)
        assert len(steps) == 3
    finally:
        await va.stop()
        assert va._task is None
        eng.db.close()


@pytest.mark.asyncio
async def test_channel_busy_connect_error_and_orphan_reconciliation(tmp_path: Path) -> None:
    """Tests LBT channel-busy deferral, connect exception cleanup, and orphan/manual-sent job reconciliation."""
    eng = _make_engine(tmp_path)
    try:
        # 1. Channel busy during live control socket aborts cleanly without burning link state
        eng.modem.state.control_connected = True
        eng.modem.wait_for_channel_clear = create_autospec(eng.modem.wait_for_channel_clear, return_value=False)  # type: ignore[method-assign]
        outcome, detail = await eng.vmail_auto._run_automated_connect_session(
            callsign="KL7QR", band="20m", freq_hz=14105000, mode="deliver_direct", vmail_guid="vm-busy"
        )
        assert outcome == "channel_busy"
        assert "Channel busy" in detail
        assert eng.vmail_auto.active_mode == ""

        # 2. Connect exception resets active_mode cleanly
        eng.modem.wait_for_channel_clear.return_value = True  # type: ignore[attr-defined]
        eng.modem.connect_station = AsyncMock(side_effect=RuntimeError("socket reset"))  # type: ignore[method-assign]
        outcome2, detail2 = await eng.vmail_auto._run_automated_connect_session(
            callsign="KL7QR", band="20m", freq_hz=14105000, mode="deliver_direct", vmail_guid="vm-err"
        )
        assert outcome2 == "connect_failed"
        assert "socket reset" in detail2
        assert eng.vmail_auto.active_mode == ""

        # 3. Orphan reconciliation deletes jobs whose VMail vanished and closes jobs manually moved to Sent
        eng.db.upsert_vmail_delivery_job(vmail_guid="ghost-guid", target_callsign="W1AW", state="watching")
        v_sent = eng.vmail.compose_vmail(to_callsign="K9AHO", subject="Manual", msg="Already sent", folder_id=FOLDER_SENT)
        eng.db.upsert_vmail_delivery_job(vmail_guid=v_sent["guid"], target_callsign="K9AHO", state="watching")
        await eng.vmail_auto._reconcile_orphaned_jobs()
        assert eng.db.get_vmail_delivery_job("ghost-guid") is None
        assert eng.db.get_vmail_delivery_job(v_sent["guid"])["state"] == "delivered"
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_evaluate_voacap_paths_proxy_url_and_404_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies evaluate_voacap_paths calls Grid Buster /api/voacap/api/paths first and falls back on 404."""
    from xarac.integrations import ExternalIntegrations

    db = XaracDatabase(tmp_path / "xarac.db")
    cfg = StationConfig(grid_buster_url="https://grid-buster.example", grid_buster_verify_ssl=False)
    integ = ExternalIntegrations(cfg, db)
    called_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeClientPrimary:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeClientPrimary":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: dict[str, Any]) -> _FakeResp:
            called_urls.append(url)
            return _FakeResp(
                200,
                {
                    "solar_ssn": 133.0,
                    "solar_flux_f107": 150.0,
                    "utc_time": "2026-11-30T20:05Z",
                    "results": {"W0TRM:20m": {"snr_db": 1.9, "in_skip_zone": False, "propagation_mode": "skywave"}},
                },
            )

    try:
        monkeypatch.setattr("xarac.integrations.httpx.AsyncClient", _FakeClientPrimary)
        res = await integ.evaluate_voacap_paths(
            tx_lat=45.4,
            tx_lon=-73.6,
            paths=[{"id": "W0TRM:20m", "lat": 39.5, "lon": -104.9, "freq_mhz": 14.105}],
        )
        assert res["ok"] is True
        assert res["solar_ssn"] == 133.0
        assert res["results"]["W0TRM:20m"]["snr_db"] == 1.9
        assert called_urls == ["https://grid-buster.example/api/voacap/api/paths"]

        # Now verify 404 fallback to /api/voacap/paths
        called_urls.clear()

        class _FakeClientFallback(_FakeClientPrimary):
            async def post(self, url: str, json: dict[str, Any]) -> _FakeResp:
                called_urls.append(url)
                if url.endswith("/api/voacap/api/paths"):
                    return _FakeResp(404, {"detail": "Not Found"})
                return _FakeResp(200, {"solar_ssn": 120.0, "results": {"W0TRM:20m": {"snr_db": 3.5}}})

        monkeypatch.setattr("xarac.integrations.httpx.AsyncClient", _FakeClientFallback)
        res2 = await integ.evaluate_voacap_paths(
            tx_lat=45.4,
            tx_lon=-73.6,
            paths=[{"id": "W0TRM:20m", "lat": 39.5, "lon": -104.9, "freq_mhz": 14.105}],
        )
        assert res2["ok"] is True
        assert res2["solar_ssn"] == 120.0
        assert called_urls == [
            "https://grid-buster.example/api/voacap/api/paths",
            "https://grid-buster.example/api/voacap/paths",
        ]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_store_and_forward_relay_preserves_frm_tme_and_defers_off_cf_on_awq(tmp_path: Path) -> None:
    """Verifies end-to-end store-and-forward relay: park RX preserves <TME>/<FRM>, <SMP> SSID throttle,
    <AWQ> defers parked VMail off Calling Frequency until post-QSY <TL>, and delivery preserves <FRM>/<TME>."""
    from xarac.vmail_engine import FOLDER_PARKING

    eng = _make_engine(tmp_path, away_enabled=True, away_auto_qsy=True, send_welcome_on_connect=False)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng._qsy_ptt_start_grace_sec = 0.01
    eng._qsy_post_ptt_settle_sec = 0.01
    eng._qsy_idle_settle_timeout_sec = 0.05
    eng._qsy_post_retune_settle_sec = 0.01
    eng._qsy_buffer_wait_timeout_sec = 0.5
    sent_wire: list[str] = []

    async def _capture_wire(payload: str) -> int:
        sent_wire.append(payload)
        return len(payload)

    eng.modem.send_data = AsyncMock(side_effect=_capture_wire)  # type: ignore[method-assign]
    eng.modem.send_kiss_frame = AsyncMock()  # type: ignore[method-assign]

    async def _set_freq(hz: int) -> bool:
        eng.rig.state.frequency_hz = hz
        eng.rig.state.on_calling_freq = hz == eng.rig.state.calling_freq_hz
        eng.rig.state.slot = round((hz - eng.rig.state.calling_freq_hz) / 750)
        return True

    eng.rig.set_frequency = AsyncMock(side_effect=_set_freq)  # type: ignore[method-assign]

    try:
        # Step 1: K1ABC connects off-CF and parks a VMail addressed to W1AW
        eng.rig.state.frequency_hz = 14105750
        eng.rig.state.on_calling_freq = False
        await eng.modem.handle_control_line("CONNECTED K1ABC K7NGS 500")
        await eng.modem.handle_control_line("BUFFER 0")
        park_wire = (
            "<SM><TME:2026-11-30 14:30:00><TO:W1AW><FRM:K1ABC>"
            "<SBJ:Relayed Hello><MSG:73 via K7NGS>"
        )
        framed_park = f"{len(park_wire.encode('utf-8'))} {park_wire}".encode("utf-8")
        await eng.handle_modem_data_bytes(framed_park)
        assert any("<SMR>" in w for w in sent_wire)
        parked_rows = eng.db.query_all("SELECT * FROM vmail WHERE folder_id = ?", (FOLDER_PARKING,))
        assert len(parked_rows) == 1
        assert parked_rows[0]["from_callsign"] == "K1ABC"
        assert parked_rows[0]["to_callsign"] == "W1AW"
        assert parked_rows[0]["creation_time"] == "2026-11-30T14:30:00Z"
        await eng.modem.handle_control_line("DISCONNECTED")

        # Step 2: W1AW-1 beacons on CF -> <SMP> emitted once, repeat W1AW beacon throttled by base callsign
        eng.rig.state.frequency_hz = 14105000
        eng.rig.state.on_calling_freq = True
        smp1 = eng.vmail.check_and_build_relay_notification("W1AW-1")
        assert smp1 is not None
        smp2 = eng.vmail.check_and_build_relay_notification("W1AW")
        assert smp2 is None

        # Step 3: W1AW connects to K7NGS on Calling Frequency while Away+Auto-QSY with parked mail waiting ->
        # emits `11 <AWQ>\r\n<VW>` on CF (matching live VO1CBL) and defers <SM> until off CF!
        sent_wire.clear()
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        assert eng.currently_sending == "<AWQ>\r\n<VW>"
        assert any(w == "11 <AWQ>\r\n<VW>" for w in sent_wire)
        assert eng.in_queue == []
        assert not any("<SM>" in w for w in sent_wire)
        await eng.modem.handle_control_line("BUFFER 0")

        # Incoming caller `4 <VW>` on CF logs [VMAIL WAITING] without prematurely flushing deferred CF delivery
        await eng.handle_modem_data_bytes(b"4 <VW>")
        assert eng._deferred_incoming_awq_partner == "W1AW"
        assert not any("<SM>" in w for w in sent_wire)

        # Step 4: W1AW proposes Slot +1 (6 <Q:75>) -> K7NGS retunes and sends <QSYR> (still no <SM> yet)
        await eng.handle_modem_data_bytes(b"6 <Q:75>")
        assert eng._qsy_retune_task is not None
        await eng.modem.handle_control_line("PTT ON")
        await eng.modem.handle_control_line("PTT OFF")
        await eng._qsy_retune_task
        assert eng.rig.state.frequency_hz == 14105750
        assert eng.rig.state.on_calling_freq is False
        assert eng.currently_sending == "<QSYR>"
        assert not any("<SM>" in w for w in sent_wire)
        await eng.modem.handle_control_line("BUFFER 0")

        # Step 5: W1AW sends 4 <TL> on Slot +1 -> K7NGS flushes responder handshake + parked <SM> preserving <FRM>/<TME>
        await eng.handle_modem_data_bytes(b"4 <TL>")
        # Drain handshake then VMail from TX queue
        for _ in range(4):
            await eng.modem.handle_control_line("BUFFER 0")
        assert any("de K7NGS" in w and "<S:" in w for w in sent_wire)
        sm_frames = [w for w in sent_wire if "<SM>" in w]
        assert len(sm_frames) == 1
        assert "<TME:2026-11-30 14:30:00>" in sm_frames[0]
        assert "<TO:W1AW>" in sm_frames[0]
        assert "<FRM:K1ABC>" in sm_frames[0]
        assert "<SBJ:Relayed Hello><MSG:73 via K7NGS>" in sm_frames[0]

        # Step 6: W1AW confirms 5 <SMR> -> parked message cleared from FOLDER_PARKING
        await eng.handle_modem_data_bytes(b"5 <SMR>")
        assert eng.db.query_all("SELECT * FROM vmail WHERE folder_id = ?", (FOLDER_PARKING,)) == []
        await eng.modem.handle_control_line("DISCONNECTED")

        # Step 7: Legacy non-QSY caller rejecting QSY (<QSYJ>) on CF still flushes deferred parked VMail
        eng.vmail.receive_incoming_vmail(
            ",K1ABC,W1AW,CF Fallback",
            "Legacy pickup",
            is_park=True,
            creation_time="2026-11-30 15:00:00",
        )
        sent_wire.clear()
        eng.rig.state.frequency_hz = 14105000
        eng.rig.state.on_calling_freq = True
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        assert not any("<SM>" in w for w in sent_wire)
        await eng.modem.handle_control_line("BUFFER 0")
        await eng.handle_modem_data_bytes(b"6 <QSYJ>")
        for _ in range(4):
            await eng.modem.handle_control_line("BUFFER 0")
        sm_cf = [w for w in sent_wire if "<SM>" in w]
        assert len(sm_cf) == 1
        assert "<FRM:K1ABC>" in sm_cf[0]
        assert "<TME:2026-11-30 15:00:00>" in sm_cf[0]
        await eng.handle_modem_data_bytes(b"5 <SMR>")
        await eng.modem.handle_control_line("DISCONNECTED")

        # Step 8: Incoming caller with NO waiting VMail receives bare `5 <AWQ>` (no <VW>)
        sent_wire.clear()
        eng.rig.state.frequency_hz = 14105000
        eng.rig.state.on_calling_freq = True
        await eng.modem.handle_control_line("CONNECTED W1AW K7NGS 500")
        assert eng.currently_sending == "<AWQ>"
        assert any(w == "5 <AWQ>" for w in sent_wire)
        await eng.modem.handle_control_line("DISCONNECTED")
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_smp_30min_throttle_polite_delayed_lbt_and_cqframe_trigger(tmp_path: Path) -> None:
    """Verifies 30-min default <SMP> throttle, polite delayed LBT dispatch, CQFRAME trigger, abort rollback, and <VW> pickup extension."""
    eng = _make_engine(tmp_path)
    eng.modem.send_kiss_frame = AsyncMock()  # type: ignore[method-assign]
    eng.modem.wait_for_channel_clear = create_autospec(eng.modem.wait_for_channel_clear, return_value=True)  # type: ignore[method-assign]
    eng.modem.state.control_connected = True
    eng._relay_smp_delay_sec = 0.02
    try:
        # 1. Verify default 30-minute (1800s) throttle (still suppressed at 1205s, allowed after 1805s)
        eng.vmail.receive_incoming_vmail(",K1ABC,N9TEST,Delayed Relay", "Body", is_park=True)
        first = eng.vmail.check_and_build_relay_notification("N9TEST")
        assert first is not None
        eng.vmail._relay_notify_timestamps["N9TEST"] -= 1205.0
        assert eng.vmail.check_and_build_relay_notification("N9TEST") is None
        eng.vmail._relay_notify_timestamps["N9TEST"] -= 600.0
        assert eng.vmail.check_and_build_relay_notification("N9TEST") is not None
        eng.vmail.release_relay_notification_throttle("N9TEST")

        # 2. Aborting delayed <SMP> because a QSO starts before delay elapses rolls back throttle cleanly
        eng.rig.state.frequency_hz = 14105000
        eng.rig.state.on_calling_freq = True
        task_abort = eng._schedule_relay_smp_notify("N9TEST-9")
        assert task_abort is not None
        eng.modem.state.link_state = "CONNECTED"
        await task_abort
        eng.modem.send_kiss_frame.assert_not_awaited()
        assert "N9TEST" not in eng.vmail._relay_notify_timestamps

        # 3. Native VARA `CQFRAME N9TEST-9 500` schedules polite delayed LBT <SMP> and transmits once clear
        eng.modem.state.link_state = "DISCONNECTED"
        await eng.modem.handle_control_line("CQFRAME N9TEST-9 500")
        pending = eng._pending_smp_tasks.get("N9TEST")
        assert pending is not None
        await pending
        eng.modem.wait_for_channel_clear.assert_awaited()
        eng.modem.send_kiss_frame.assert_awaited_once()

        # 4. Receiving <VW> during active pickup extends the pickup timer cleanly
        eng.vmail_auto.active_mode = "pickup"
        eng.vmail_auto.active_partner_call = "VO1CBL"
        eng.vmail_auto._pickup_no_mail_timeout_sec = 10.0
        eng.vmail_auto._pickup_vmail_waiting_timeout_sec = 90.0
        armed: list[float] = []
        eng.vmail_auto._arm_pickup_disconnect_timer = lambda sec: armed.append(sec)  # type: ignore[method-assign]
        eng.vmail_auto.on_peer_vmail_waiting("VO1CBL")
        assert armed == [90.0]
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_real_lbt_signature_and_no_runaway_loop_on_errors(tmp_path: Path) -> None:
    """Verifies real wait_for_channel_clear(timeout_sec=...) across all 3 callers and guards against runaway retry loops."""
    eng = _make_engine(tmp_path)
    eng.modem.state.control_connected = True
    eng.modem.state.busy = False
    eng.modem.send_kiss_frame = AsyncMock()  # type: ignore[method-assign]
    eng._relay_smp_delay_sec = 0.01
    try:
        # 1. Real (unmocked) wait_for_channel_clear succeeds in _run_automated_connect_session
        async def _connect_fail(call: str, **kwargs: Any) -> None:
            _ = call, kwargs
            eng.vmail_auto.on_session_disconnected(failed_call="KD6HWZ", reason="no response")

        eng.initiate_connect = AsyncMock(side_effect=_connect_fail)  # type: ignore[method-assign]
        outcome, detail = await eng.vmail_auto._run_automated_connect_session(
            callsign="KD6HWZ", band="20m", freq_hz=14105000, mode="deliver_direct", vmail_guid="vm-lbt-real"
        )
        assert outcome == "connect_failed"
        assert "no response" in detail

        # 2. Real (unmocked) wait_for_channel_clear succeeds in Stage 2 Path Finder (_execute_gather_path_and_watch)
        eng.vmail_auto._tx_timestamps.clear()
        v_pf = eng.vmail.compose_vmail(to_callsign="KD6HWZ", subject="PF LBT", msg="Testing", folder_id=FOLDER_OUTBOX)
        job_pf = eng.db.upsert_vmail_delivery_job(vmail_guid=v_pf["guid"], target_callsign="KD6HWZ", state="gathering_path")
        await eng.vmail_auto._execute_gather_path_and_watch(job_pf)
        updated_pf = eng.db.get_vmail_delivery_job(v_pf["guid"])
        assert updated_pf is not None
        assert updated_pf["state"] == "watching"
        assert eng.modem.send_kiss_frame.await_count == 1
        await eng.vmail_auto.cancel_job(v_pf["guid"])

        # 3. Real (unmocked) wait_for_channel_clear succeeds in delayed <SMP> relay notification
        eng.vmail.receive_incoming_vmail(",K1ABC,W7LBT,Relay LBT", "Body", is_park=True)
        eng.rig.state.frequency_hz = 14105000
        eng.rig.state.on_calling_freq = True
        eng.modem.state.link_state = "DISCONNECTED"
        smp_task = eng._schedule_relay_smp_notify("W7LBT")
        assert smp_task is not None
        await smp_task
        assert eng.modem.send_kiss_frame.await_count == 2

        # 4. Pre-connect exception does NOT leave job wedged in direct_trying or spin direct_attempts
        eng.vmail_auto._tx_timestamps.clear()
        v_err = eng.vmail.compose_vmail(to_callsign="N7ERR", subject="Err", msg="Body", folder_id=FOLDER_OUTBOX)
        eng.db.upsert_vmail_delivery_job(vmail_guid=v_err["guid"], target_callsign="N7ERR", state="pending")
        with patch.object(eng.modem, "wait_for_channel_clear", side_effect=RuntimeError("modem lbt glitch")):
            await eng.vmail_auto._step_once()
            after_err = eng.db.get_vmail_delivery_job(v_err["guid"])
            assert after_err is not None
            assert after_err["direct_attempts"] == 1
            assert after_err["state"] == "watching"
            assert "modem lbt glitch" in after_err["last_error"]
            # Subsequent ticks must NOT spin direct_attempts
            await eng.vmail_auto._step_once()
            after_err_2 = eng.db.get_vmail_delivery_job(v_err["guid"])
            assert after_err_2 is not None
            assert after_err_2["direct_attempts"] == 1
        await eng.vmail_auto.cancel_job(v_err["guid"])

        # 5. Resumed direct_trying job already at max_direct_attempts transitions cleanly without incrementing further
        eng.vmail_auto._tx_timestamps.clear()
        v_cap = eng.vmail.compose_vmail(to_callsign="N7CAP", subject="Cap", msg="Body", folder_id=FOLDER_OUTBOX)
        future_exp = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v_cap["guid"],
            target_callsign="N7CAP",
            state="direct_trying",
            direct_attempts=eng.config.vmail_auto_max_direct_attempts,
            watch_band="20m",
            watch_freq_hz=14105000,
            watch_expires_at=future_exp,
        )
        await eng.vmail_auto._step_once()
        after_cap = eng.db.get_vmail_delivery_job(v_cap["guid"])
        assert after_cap is not None
        assert after_cap["direct_attempts"] == eng.config.vmail_auto_max_direct_attempts
        assert after_cap["state"] == "watching"
        assert after_cap["watch_expires_at"] == future_exp
        await eng.vmail_auto.cancel_job(v_cap["guid"])

        # 6. Relay attempt cap prevents runaway relay_trying loops even when tried_relays_json is empty
        v_rcap = eng.vmail.compose_vmail(to_callsign="N7RCAP", subject="RCap", msg="Body", folder_id=FOLDER_OUTBOX)
        eng.db.upsert_vmail_delivery_job(
            vmail_guid=v_rcap["guid"],
            target_callsign="N7RCAP",
            state="relay_trying",
            relay_attempts=eng.config.vmail_auto_max_relay_attempts,
            tried_relays_json="[]",
        )
        await eng.vmail_auto._step_once()
        after_rcap = eng.db.get_vmail_delivery_job(v_rcap["guid"])
        assert after_rcap is not None
        assert after_rcap["state"] == "failed"
        assert after_rcap["relay_attempts"] == eng.config.vmail_auto_max_relay_attempts

        # 7. _run_loop applies exponential error backoff on unexpected exceptions and resets on recovery
        va = eng.vmail_auto
        va._error_backoff_base_sec = 0.01
        va._error_backoff_max_sec = 0.04
        va._loop_poll_sec = 10.0
        sleep_calls: list[float] = []
        real_sleep = asyncio.sleep

        async def _rec_sleep(delay: float) -> None:
            sleep_calls.append(delay)
            await real_sleep(0.001)

        step_count = 0

        async def _flaky_step() -> None:
            nonlocal step_count
            step_count += 1
            if step_count <= 4:
                raise RuntimeError("transient loop failure")

        va._step_once = _flaky_step  # type: ignore[method-assign]
        with patch("xarac.vmail_automator.asyncio.sleep", side_effect=_rec_sleep):
            va.start()
            deadline = time.monotonic() + 2.0
            while step_count < 5 and time.monotonic() < deadline:
                await real_sleep(0.005)
            await va.stop()
        assert step_count >= 5
        # Error #1 waits on _wake_event (0.01s); Errors #2, #3, #4 use uninterruptible exponential sleep
        assert sleep_calls[:3] == [0.02, 0.04, 0.04]
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_live_pickup_defers_idle_disconnect_until_smr_drains_and_parses_trailing_greeting(tmp_path: Path) -> None:
    """Reproduces live KD6HWZ pickup: parses <MSG:...>+trailing greeting cleanly and arms idle disconnect AFTER <SMR> BUFFER 0."""
    eng = _make_engine(tmp_path, vmail_auto_pickup_idle_disconnect_sec=15)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng.modem.state.busy = False
    eng.vmail_auto._pickup_courtesy_delay_sec = 0.0
    eng.vmail_auto._pickup_no_mail_timeout_sec = 5.0
    eng.vmail_auto._pickup_vmail_waiting_timeout_sec = 10.0

    sent_wire: list[str] = []

    async def _capture_send(payload: str) -> int:
        sent_wire.append(payload)
        return len(payload)

    eng.modem.send_data = AsyncMock(side_effect=_capture_send)  # type: ignore[method-assign]
    eng.modem.disconnect_station = _make_disconnect_mock(eng)  # type: ignore[method-assign]

    armed_delays: list[float] = []
    orig_arm = eng.vmail_auto._arm_pickup_disconnect_timer

    def _spy_arm(sec: float) -> None:
        armed_delays.append(sec)
        # Keep safety caps long; shorten the post-ACK idle timer for fast deterministic testing
        orig_arm(0.08 if sec <= 20.0 else 5.0)

    eng.vmail_auto._arm_pickup_disconnect_timer = _spy_arm  # type: ignore[method-assign]

    try:
        eng.vmail_auto.active_mode = "pickup"
        eng.vmail_auto.active_partner_call = "KD6HWZ"
        await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
        eng.vmail_auto.on_session_connected("KD6HWZ", is_outgoing=True)
        # Simulate already having QSY'd to Slot +1 and sent our post-QSY handshake `de K7NGS <R+21>`
        eng.rig._update_band_and_slot(14105750)
        eng.outgoing_handshake_sent = True
        await eng.enqueue_wire_payload("de K7NGS <R+21>")
        kd6hwz_frame = (
            "195 <QSYR>\r\n"
            "<SM><TME:2026-12-01 18:44:34><SBJ:Hung up again>"
            "<MSG:Well My machine is hung again thinking it's transmitting when it's not after text entering without a Vmail.>\r\n"
            "de KD6HWZ <R+11> <S:VEA>"
        )
        await eng.handle_modem_data_bytes(kd6hwz_frame.encode("utf-8"))

        # Verify VMail body is clean and trailing greeting (`<R+11>`, `<S:VEA>`) was parsed instead of swallowed
        inbox = eng.vmail.list_vmails(folder_id=FOLDER_INBOX)
        assert len(inbox) == 1
        assert inbox[0]["subject"] == "Hung up again"
        assert inbox[0]["msg"] == (
            "Well My machine is hung again thinking it's transmitting when it's not after text entering without a Vmail."
        )
        assert eng.my_snr_report == "+11"
        assert eng.partner_profile["services"] == "VEA"

        # `<SMR>` is still queued behind handshake -> awaiting ACK drain; short idle timer must NOT have fired yet
        assert eng.vmail_auto._pickup_awaiting_ack_drain is True
        assert eng.in_queue == ["<SMR>"]
        assert armed_delays[-1] >= 60.0  # safety cap, NOT 15s idle timer

        # BUFFER 0 #1 finishes `de K7NGS <R+21>` and flushes `<SMR>` into `currently_sending` -> still awaiting drain!
        await eng.handle_modem_control_event("BUFFER 0")
        assert eng.currently_sending == "<SMR>"
        assert eng.vmail_auto._pickup_awaiting_ack_drain is True
        await asyncio.sleep(0.12)
        assert eng.modem.state.link_state == "CONNECTED"

        # BUFFER 0 #2 finishes `<SMR>` -> NOW post-ACK idle timer (15s) arms!
        await eng.handle_modem_control_event("BUFFER 0")
        assert eng.vmail_auto._pickup_awaiting_ack_drain is False
        assert armed_delays[-1] == 15.0

        # A 2nd VMail arriving within the post-ACK idle window is collected cleanly before auto-disconnect
        await asyncio.sleep(0.03)
        m2 = "<SM><TME:2026-12-09 13:08:35><SBJ:Second><MSG:Follow-up VMail>"
        await eng.handle_modem_data_bytes(f"{len(m2)} {m2}".encode("utf-8"))
        assert eng.vmail_auto._pickup_awaiting_ack_drain is True
        await eng.handle_modem_control_event("BUFFER 0")  # Drain 2nd <SMR>
        assert eng.vmail_auto._pickup_awaiting_ack_drain is False

        # Wait for post-ACK idle disconnect to fire cleanly
        await asyncio.sleep(0.15)
        inbox_final = eng.vmail.list_vmails(folder_id=FOLDER_INBOX)
        assert len(inbox_final) == 2
        assert {m["subject"] for m in inbox_final} == {"Hung up again", "Second"}
        assert eng.modem.state.link_state == "DISCONNECTED"
        assert any("<END>" in w for w in sent_wire)
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_vmail_pickup_proposes_qsy_on_cf_for_non_awq_q_peer_and_cancels_on_sm(tmp_path: Path) -> None:
    """Reproduces Dec 10 QSO #11: auto-pickup proposes clear-slot QSY when `<Q>`+`<VW>` peer stalls on CF."""
    eng = _make_engine(tmp_path, auto_accept_qsy=True, send_welcome_on_connect=False)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng._vmail_cf_qsy_grace_sec = 0.05
    sent_wire: list[str] = []

    async def cap_send(payload: str | bytes) -> int:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        sent_wire.append(text)
        return len(text.encode("utf-8"))

    eng.modem.send_data = cap_send  # type: ignore[method-assign]
    try:
        # 1. Peer greets with `3 <Q>` + `4 <VW>` (no <AWQ>) during pickup -> XarAC proposes `6 <Q:75>` after grace
        await eng.rig.set_frequency(14105000)
        eng.vmail_auto.active_mode = "pickup"
        eng.vmail_auto.active_partner_call = "KD6HWZ"
        await eng.initiate_connect("KD6HWZ", bandwidth=500, is_ping=False, operator_initiated=False)
        await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"3 <Q>")
        assert eng.partner_profile.get("qsy_capable") is True
        await eng.handle_modem_control_event("BUFFER 0")
        await eng.handle_modem_data_bytes(b"4 <VW>")
        await eng.handle_modem_control_event("BUFFER 0")
        assert eng._vmail_cf_qsy_task is not None

        await asyncio.sleep(0.09)
        assert eng.pending_qsy_offer_hz == 14105750
        assert any(w == "6 <Q:75>" for w in sent_wire)
        await eng.handle_modem_control_event("DISCONNECTED")

        # 2. If peer starts sending `<SM>` directly on CF within grace window, CF QSY proposal cancels cleanly
        sent_wire.clear()
        await eng.rig.set_frequency(14105000)
        eng.vmail_auto.active_mode = "pickup"
        eng.vmail_auto.active_partner_call = "KD6HWZ"
        await eng.initiate_connect("KD6HWZ", bandwidth=500, is_ping=False, operator_initiated=False)
        await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
        await eng.handle_modem_data_bytes(b"3 <Q>")
        assert eng._vmail_cf_qsy_task is not None
        sm = "<SM><TME:2026-12-10 18:45:00><SBJ:Direct><MSG:Delivered on CF>"
        await eng.handle_modem_data_bytes(f"{len(sm)} {sm}".encode("utf-8"))
        assert eng._vmail_cf_qsy_task is None
        await asyncio.sleep(0.09)
        assert eng.pending_qsy_offer_hz is None
        assert not any("<Q:75>" in w for w in sent_wire)
        await eng.handle_modem_control_event("DISCONNECTED")
    finally:
        await eng.shutdown()
        eng.db.close()


@pytest.mark.asyncio
async def test_operator_takeover_cancels_vmail_auto_pickup_disconnect(tmp_path: Path) -> None:
    """Reproduces Dec 9 QSO #4: operator typing/chatting yields active vmail_auto pickup without disconnecting."""
    eng = _make_engine(tmp_path, send_welcome_on_connect=False, ignore_dcd=True)
    eng.modem.state.control_connected = True
    eng.modem.state.data_connected = True
    eng.vmail_auto._pickup_no_mail_timeout_sec = 0.12
    eng.vmail_auto._pickup_vmail_waiting_timeout_sec = 0.12
    eng.vmail_auto._delivery_timeout_sec = 2.0
    sent_wire: list[str] = []
    disconnect_calls = 0

    async def cap_send(payload: str | bytes) -> int:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        sent_wire.append(text)
        return len(text.encode("utf-8"))

    async def spy_disc() -> None:
        nonlocal disconnect_calls
        disconnect_calls += 1
        await eng.handle_modem_control_event("DISCONNECTED")

    eng.modem.send_data = cap_send  # type: ignore[method-assign]
    eng.modem.disconnect_station = spy_disc  # type: ignore[method-assign]
    try:
        # 1. Start automated pickup session via _run_automated_connect_session
        session_task = asyncio.create_task(
            eng.vmail_auto._run_automated_connect_session(
                callsign="KD6HWZ",
                band="20m",
                freq_hz=14105000,
                mode="pickup",
            )
        )
        await asyncio.sleep(0.02)
        await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
        assert eng.vmail_auto.active_mode == "pickup"
        assert eng.vmail_auto._auto_disconnect_task is not None

        # Automated internal chat (operator_initiated=False) must NOT cancel pickup automation
        await eng.send_chat_message("Automated greeting", operator_initiated=False)
        assert eng.vmail_auto.active_mode == "pickup"
        assert not session_task.done()

        # Operator sends live chat -> yields automation immediately and cancels auto-disconnect
        await eng.send_chat_message("hi")
        outcome, detail = await asyncio.wait_for(session_task, timeout=0.5)
        assert outcome == "operator_takeover"
        assert "chat send" in detail
        assert eng.vmail_auto.active_mode == ""
        assert eng.vmail_auto._auto_disconnect_task is None

        # Wait well past original 0.12s auto-disconnect deadline -> session MUST stay connected!
        await asyncio.sleep(0.20)
        assert eng.modem.state.link_state == "CONNECTED"
        assert disconnect_calls == 0
        assert not any("<END>" in w for w in sent_wire)
        await eng.handle_modem_control_event("DISCONNECTED")

        # 2. Operator typing (&IT&) also yields active pickup session cleanly
        session_task2 = asyncio.create_task(
            eng.vmail_auto._run_automated_connect_session(
                callsign="KD6HWZ",
                band="20m",
                freq_hz=14105000,
                mode="pickup",
            )
        )
        await asyncio.sleep(0.02)
        await eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")
        await eng.send_typing_indicator()
        outcome2, detail2 = await asyncio.wait_for(session_task2, timeout=0.5)
        assert outcome2 == "operator_takeover"
        assert "typing" in detail2
        await asyncio.sleep(0.18)
        assert eng.modem.state.link_state == "CONNECTED"
        assert disconnect_calls == 0
        await eng.handle_modem_control_event("DISCONNECTED")
    finally:
        await eng.shutdown()
        eng.db.close()
