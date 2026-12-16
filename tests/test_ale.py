"""Unit tests for Multi-Band ALE (ranking, PSKReporter lookup, passive beacon lock-on, active failover, safety)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.kiss_engine import build_beacon_frame, build_cq_frame, build_pathfinder_response_frame
from xarac.main import app, engine
from xarac.session_engine import XaracSessionEngine


def _iso_offset(now_dt: datetime, *, days: int = 0, hours: int = 0, minutes: int = 0) -> str:
    return (now_dt - timedelta(days=days, hours=hours, minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_ale_candidate_ranking_lookback_utc_psk_pathfinder_and_allowed_bands(tmp_path: Path) -> None:
    cfg = StationConfig(
        callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        auto_band_allowed=["20m", "15m", "10m"],
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)

    try:
        now_dt = datetime(2026, 11, 28, 20, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()

        # Seed: 40m (LOCKED — not in auto_band_allowed) with strong recent signal
        db.add_cqframe(1, "KD6HWZ", "40m", 7105000, 500, snr=10, locator="CN86")
        db.execute(
            "UPDATE cqframe SET cqframe_time = ?, creation_time = ? WHERE band = '40m'",
            (_iso_offset(now_dt, minutes=10), _iso_offset(now_dt, minutes=10)),
        )

        # Seed: 15m old decode outside lookback_days (30 days ago) — MUST be ignored for lookback_days=14
        db.add_cqframe(1, "KD6HWZ", "15m", 21105000, 500, snr=12, locator="CN86")
        db.execute(
            "UPDATE cqframe SET cqframe_time = ?, creation_time = ? WHERE band = '15m'",
            (_iso_offset(now_dt, days=30), _iso_offset(now_dt, days=30)),
        )

        # Seed: 20m historical decode 2 days ago in the same ±2h UTC window
        db.add_cqframe(1, "KD6HWZ", "20m", 14105000, 500, snr=-3, locator="CN86")
        db.execute(
            "UPDATE cqframe SET cqframe_time = ?, creation_time = ? WHERE band = '20m'",
            (_iso_offset(now_dt, days=2, hours=1), _iso_offset(now_dt, days=2, hours=1)),
        )

        # Seed: 10m live PSKReporter VARAC spot 5m ago!
        psk_spots = [
            {
                "sender": "KD6HWZ",
                "receiver": "N9PMI",
                "role": "tx",
                "mode": "VARAC",
                "is_varac": True,
                "band": "10m",
                "frequency_hz": 28105000,
                "snr": 2,
                "timestamp": now_ts - 300,
            }
        ]
        # Seed: Path Finder reply on 15m
        pf_results = [
            {
                "target_callsign": "KD6HWZ",
                "relay_callsign": "KK6QMS",
                "band": "15m",
                "snr": -4,
                "direct": False,
            }
        ]

        cands = eng.scheduler.get_ale_candidates(
            "KD6HWZ",
            lookback_days=14,
            psk_callsign_spots=psk_spots,
            pathfinder_results=pf_results,
            current_band="20m",
            now_ts=now_ts,
        )

        # Allowed bands come BEFORE locked bands even though 40m had a recent decode
        allowed_bands = [c["band"] for c in cands if c["allowed"]]
        locked_bands = [c["band"] for c in cands if not c["allowed"]]
        assert allowed_bands[0] == "10m"  # Live PSKReporter VARAC spot beats older 20m history
        assert "15m" in allowed_bands and "20m" in allowed_bands
        assert locked_bands == ["40m"]
        assert cands[-1]["band"] == "40m" and cands[-1]["status"] == "locked"

        c10 = next(c for c in cands if c["band"] == "10m")
        assert "PSKReporter VARAC" in c10["reason"]
        assert "psk_varac" in c10["sources"]

        c15 = next(c for c in cands if c["band"] == "15m")
        assert c15["heard_count"] == 0  # 30-day-old cqframe excluded by lookback_days=14
        assert "Path Finder" in c15["reason"]

        c20 = next(c for c in cands if c["band"] == "20m")
        assert "±2h UTC match" in c20["reason"]

        # Unseen callsign still returns all allowed bands ordered by corridor score
        eng.scheduler.update_psk_corridor_data(
            {
                "ok": True,
                "my_grid": "CN86",
                "summary": {
                    "15m": {"count": 40, "avg_distance": 3000, "wanted_count": 2},
                    "20m": {"count": 10, "avg_distance": 1500, "wanted_count": 0},
                },
                "spots": [],
            }
        )
        unseen = eng.scheduler.get_ale_candidates("K1ZZ", lookback_days=14, now_ts=now_ts)
        assert [c["band"] for c in unseen if c["allowed"]][0] == "15m"
        assert len(unseen) == 3
    finally:
        db.close()


@pytest.mark.asyncio
async def test_ale_passive_watch_locks_on_beacon_even_when_ptt_disabled(tmp_path: Path) -> None:
    cfg = StationConfig(
        callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        ptt_disabled=True,  # RX-only safety lock ON!
        auto_band_allowed=["20m", "15m"],
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    events: list[tuple[str, dict]] = []

    async def capture(ev: dict) -> None:
        events.append((ev["type"], ev["data"]))

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=capture)
    eng.integrations.fetch_grid_buster_callsign_spots = AsyncMock(  # type: ignore[method-assign]
        return_value={"ok": True, "callsign": "KH7JF", "spots": [], "error": ""}
    )

    try:
        # Active smart mode MUST be rejected when PTT is disabled
        with pytest.raises(ValueError, match="PTT is currently disabled"):
            await eng.start_ale_hunt(callsign="KH7JF", mode="smart")

        # Passive-only mode succeeds even with PTT disabled
        res = await eng.start_ale_hunt(
            callsign="KH7JF",
            mode="passive_only",
            listen_dwell_sec=5,
            max_bands=2,
        )
        assert res["ale_active"] is True
        assert eng.scheduler.ale_mode == "passive_only"

        # Wait briefly until scan tunes band 1, then inject a live KISS beacon from KH7JF
        await asyncio.sleep(0.15)
        await eng.handle_modem_kiss_frame(build_beacon_frame("KH7JF", "BL01xh"))

        assert eng._ale_task is not None
        await asyncio.wait_for(eng._ale_task, timeout=3.0)

        assert eng.scheduler.ale_active is False
        assert eng.scheduler.ale_phase == "beacon_found"
        finished = [d for t, d in events if t == "ale_finished"]
        assert finished and finished[-1]["outcome"] == "beacon_found"
        # Radio remains parked on the band where the beacon was heard
        assert eng.modem.state.link_state == "DISCONNECTED"
    finally:
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_ale_smart_scan_beacon_triggers_immediate_connect_and_multi_band_failover(tmp_path: Path) -> None:
    cfg = StationConfig(
        callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        auto_band_allowed=["20m", "15m", "10m"],
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    events: list[tuple[str, dict]] = []

    async def capture(ev: dict) -> None:
        events.append((ev["type"], ev["data"]))

    eng = XaracSessionEngine(config=cfg, db=db, event_broadcaster=capture)
    eng._ale_connect_timeout_sec = 2.0
    eng._ale_cooldown_between_calls_sec = 0.05
    eng._ale_lbt_wait_sec = 0.1
    eng.integrations.fetch_grid_buster_callsign_spots = AsyncMock(  # type: ignore[method-assign]
        return_value={"ok": True, "callsign": "KD6HWZ", "spots": [], "error": ""}
    )
    # Give 20m highest score, 15m second
    eng.scheduler.update_psk_corridor_data(
        {
            "ok": True,
            "my_grid": "CN86",
            "summary": {
                "20m": {"count": 50, "avg_distance": 2500, "wanted_count": 2},
                "15m": {"count": 25, "avg_distance": 2000, "wanted_count": 1},
            },
            "spots": [],
        }
    )

    try:
        # 1. Direct multi-band failover: 20m fails -> steps to 15m -> connects!
        called_bands: list[str] = []
        orig_connect = eng.initiate_connect

        async def fake_connect(call: str, **kwargs):
            called_bands.append(eng.rig.state.band)
            res = await orig_connect(call, **kwargs)
            if len(called_bands) == 1:
                asyncio.get_running_loop().call_later(
                    0.05, lambda: asyncio.create_task(eng.handle_modem_control_event("DISCONNECTED"))
                )
            else:
                asyncio.get_running_loop().call_later(
                    0.05,
                    lambda: asyncio.create_task(eng.handle_modem_control_event("CONNECTED K7NGS KD6HWZ 500")),
                )
            return res

        with patch.object(eng, "initiate_connect", side_effect=fake_connect):
            await eng.start_ale_hunt(callsign="KD6HWZ", mode="call_direct", max_bands=2)
            assert eng._ale_task is not None
            await asyncio.wait_for(eng._ale_task, timeout=4.0)

        assert called_bands == ["20m", "15m"]
        assert eng.scheduler.ale_active is False
        assert eng.scheduler.ale_phase == "connected"
        assert eng.modem.state.link_state == "CONNECTED"

        # Clean disconnect before scenario 2 (KD6HWZ now has fresh local QSO -> fresh_local_rf=True)
        await eng.handle_modem_control_event("DISCONNECTED")
        kd_cands = eng.scheduler.get_ale_candidates("KD6HWZ", lookback_days=14)
        assert kd_cands[0]["band"] == "15m" and kd_cands[0]["fresh_local_rf"] is True

        # 2. Smart Scan for N9PMI (no fresh RF) -> CQ heard mid-dwell on 20m Slot +1 -> immediate lock-on & call!
        smart_called_freqs: list[int] = []

        async def fake_smart_connect(call: str, **kwargs):
            smart_called_freqs.append(eng.rig.state.frequency_hz)
            res = await orig_connect(call, **kwargs)
            asyncio.get_running_loop().call_later(
                0.05,
                lambda: asyncio.create_task(eng.handle_modem_control_event("CONNECTED K7NGS N9PMI 500")),
            )
            return res

        with patch.object(eng, "initiate_connect", side_effect=fake_smart_connect):
            await eng.start_ale_hunt(callsign="N9PMI", mode="smart", listen_dwell_sec=5, max_bands=2)
            await asyncio.sleep(0.15)
            # Inject CQ frame from N9PMI on Slot +1 (+750 Hz)
            await eng.handle_modem_kiss_frame(build_cq_frame("N9PMI", "CN86rx", slot=1, cq_type="CQ"))
            assert eng._ale_task is not None
            await asyncio.wait_for(eng._ale_task, timeout=4.0)

        assert smart_called_freqs == [14105750]
        assert eng.scheduler.ale_phase == "connected"
        await eng.handle_modem_control_event("DISCONNECTED")

        # 3. Exhaustion + starting frequency restore + Path Finder relay pivot check
        await eng.rig.set_frequency(14105000)

        async def always_fail_connect(call: str, **kwargs):
            res = await orig_connect(call, **kwargs)
            asyncio.get_running_loop().call_later(
                0.03, lambda: asyncio.create_task(eng.handle_modem_control_event("DISCONNECTED"))
            )
            return res

        with patch.object(eng, "initiate_connect", side_effect=always_fail_connect):
            await eng.start_ale_hunt(
                callsign="W1AW",
                mode="call_direct",
                max_bands=2,
                restore_start_freq=True,
            )
            assert eng._ale_task is not None
            await asyncio.wait_for(eng._ale_task, timeout=4.0)

        assert eng.scheduler.ale_active is False
        assert eng.scheduler.ale_phase == "exhausted"
        assert eng.rig.state.frequency_hz == 14105000
    finally:
        await eng.shutdown()
        db.close()


@pytest.mark.asyncio
async def test_ale_skip_stop_and_pathfinder_relay_pivot(tmp_path: Path) -> None:
    cfg = StationConfig(
        callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        auto_band_allowed=["20m", "15m", "10m"],
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)
    eng.integrations.fetch_grid_buster_callsign_spots = AsyncMock(  # type: ignore[method-assign]
        return_value={"ok": True, "callsign": "N3MEL", "spots": [], "error": ""}
    )

    try:
        # Start passive watch on 20m with Path Finder probe -> inject Path Finder relay pointing to 10m -> pivots to 10m
        await eng.start_ale_hunt(
            callsign="N3MEL",
            mode="passive_only",
            listen_dwell_sec=30,
            max_bands=3,
            probe_pathfinder=True,
        )
        await asyncio.sleep(0.15)
        pf_resp = build_pathfinder_response_frame("AD0BF", "K7NGS", "N3MEL", snr=4, band="10m", last_seen="now", age_hours=0)
        await eng.handle_modem_kiss_frame(pf_resp)
        await asyncio.sleep(0.2)
        assert eng.scheduler.ale_current_band == "10m"

        # Skip band advances off 10m cleanly
        await eng.skip_ale_band()
        await asyncio.sleep(0.15)
        assert eng.scheduler.ale_active is True

        # Path Finder relay payload with missing frequency_hz (None) must not crash with TypeError
        eng._ale_signal_payload = {
            "kind": "PATHFINDER_RESP",
            "callsign": "N3MEL",
            "band": "15m",
            "frequency_hz": None,
            "snr": 2,
            "slot": 0,
            "direct": False,
            "relay_callsign": "KK6QMS",
        }
        eng._ale_signal_event.set()
        await asyncio.sleep(0.15)
        assert eng.scheduler.ale_current_band == "15m"

        # Superseding an active hunt cleanly awaits cancellation without state drift
        await eng.start_ale_hunt(
            callsign="W1AW",
            mode="passive_only",
            listen_dwell_sec=30,
            max_bands=2,
        )
        assert eng.scheduler.ale_active is True
        assert eng.scheduler.ale_target_callsign == "W1AW"

        # Stop restores starting frequency
        stop_res = await eng.stop_ale_hunt(restore_freq=True)
        assert stop_res["ale_active"] is False
        assert eng.scheduler.ale_phase == "stopped"
        assert eng.rig.state.frequency_hz == eng.scheduler.ale_start_freq_hz
    finally:
        await eng.shutdown()
        db.close()


def test_ale_api_endpoints_and_psk_callsign_fetch(tmp_path: Path) -> None:
    orig_db = engine.db
    temp_db = XaracDatabase(str(tmp_path / "xarac.db"))
    engine.db = temp_db
    try:
        with patch.object(
            engine.integrations,
            "fetch_grid_buster_callsign_spots",
            new=AsyncMock(
                return_value={
                    "ok": True,
                    "callsign": "W1AW",
                    "spots": [
                        {
                            "sender": "W1AW",
                            "receiver": "K7NGS",
                            "role": "tx",
                            "mode": "VARAC",
                            "is_varac": True,
                            "band": "20m",
                            "frequency_hz": 14105000,
                            "snr": -2,
                            "timestamp": 0,
                        }
                    ],
                    "error": "",
                }
            ),
        ):
            with TestClient(app) as client:
                cands_resp = client.get("/api/ale/candidates/W1AW?lookback_days=14")
                assert cands_resp.status_code == 200
                body = cands_resp.json()
                assert body["callsign"] == "W1AW"
                assert body["psk_spots_count"] == 1
                assert body["candidates"][0]["band"] == "20m"
                assert "PSKReporter VARAC" in body["candidates"][0]["reason"]

                start_resp = client.post(
                    "/api/ale/start",
                    json={"callsign": "W1AW", "mode": "passive_only", "listen_dwell_sec": 30, "max_bands": 2},
                )
                assert start_resp.status_code == 200
                assert start_resp.json()["ale_active"] is True

                skip_resp = client.post("/api/ale/skip")
                assert skip_resp.status_code == 200

                stop_resp = client.post("/api/ale/stop")
                assert stop_resp.status_code == 200
                assert stop_resp.json()["ale_active"] is False

                # Skip when inactive returns HTTP 400
                assert client.post("/api/ale/skip").status_code == 400
    finally:
        engine.db = orig_db
        temp_db.close()


@pytest.mark.asyncio
async def test_fetch_grid_buster_callsign_spots_filters_exact_base_callsign(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    cfg = StationConfig(callsign="K7NGS", data_dir=str(tmp_path), grid_buster_url="https://gb.local")
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                "spots": [
                    {"sc": "KD6HWZ-1", "rc": "K7NGS", "md": "VARAC", "b": "20m", "f": 14105000, "rp": -3, "t": 1700000000},
                    {"sc": "KD6HWZX", "rc": "K7NGS", "md": "FT8", "b": "40m", "f": 7074000, "rp": -10, "t": 1700000000},
                    {"sc": "W1AW", "rc": "KD6HWZ", "md": "JS8", "b": "15m", "f": 21078000, "rp": -8, "t": 1700000000},
                ],
            }

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.get = AsyncMock(return_value=_FakeResp())

    try:
        with patch("xarac.integrations.httpx.AsyncClient", return_value=fake_client):
            res = await eng.integrations.fetch_grid_buster_callsign_spots("KD6HWZ", minutes=90)
        assert res["ok"] is True
        # Excludes substring non-match KD6HWZX; retains KD6HWZ-1 (VARAC tx) and KD6HWZ (JS8 rx)
        assert len(res["spots"]) == 2
        assert any(s["is_varac"] and s["band"] == "20m" and s["role"] == "tx" for s in res["spots"])
        assert any(not s["is_varac"] and s["band"] == "15m" and s["role"] == "rx" for s in res["spots"])
    finally:
        db.close()
