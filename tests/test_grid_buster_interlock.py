"""Offline unit tests for XarAC <-> Grid Buster bidirectional multi-radio TX interlock."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from xarac.config import StationConfig
from xarac.db import XaracDatabase
from xarac.integrations import ExternalIntegrations
import xarac.main as main_mod
from xarac.session_engine import InterlockBlockedError, XaracSessionEngine


class FakeAsyncClient:
    """Minimal mocked httpx.AsyncClient driving scripted HTTP responses offline."""

    def __init__(self, handler, **kwargs: Any) -> None:
        self._handler = handler
        self.kwargs = kwargs

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return self._handler("GET", url, params=params, json_body=None)

    async def post(self, url: str, json: dict[str, Any] | None = None) -> httpx.Response:
        return self._handler("POST", url, params=None, json_body=json)

    async def delete(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return self._handler("DELETE", url, params=params, json_body=None)


def _make_engine(tmp_path: Path, **cfg_overrides: Any) -> XaracSessionEngine:
    cfg = StationConfig(
        callsign="K7NGS",
        full_callsign="K7NGS",
        locator="CN86rx",
        data_dir=str(tmp_path),
        grid_buster_url="https://grid-buster.example.org",
        grid_buster_radio_port=2238,
        grid_buster_interlock_enabled=cfg_overrides.pop("grid_buster_interlock_enabled", True),
        grid_buster_interlock_fail_closed=cfg_overrides.pop("grid_buster_interlock_fail_closed", False),
        grid_buster_interlock_lease_ttl_sec=cfg_overrides.pop("grid_buster_interlock_lease_ttl_sec", 60),
        **cfg_overrides,
    )
    db = XaracDatabase(str(tmp_path / "xarac.db"))
    eng = XaracSessionEngine(config=cfg, db=db)
    eng.rig.ensure_no_drift_before_tx = AsyncMock(return_value=True)
    eng.rig.set_frequency = AsyncMock(return_value=True)
    eng.rig.set_slot = AsyncMock(return_value=True)
    eng.rig.set_ptt = AsyncMock(return_value=True)
    eng.modem.send_control_cmd = AsyncMock(return_value=None)
    eng.modem.send_kiss_frame = AsyncMock(return_value=None)
    return eng


def test_config_persists_and_validates_interlock_settings(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, grid_buster_interlock_enabled=False)

    # Validation rejects out-of-range TTL and preserves prior config
    with pytest.raises(ValueError, match="between 15 and 300"):
        asyncio.run(eng.apply_config_updates({"grid_buster_interlock_lease_ttl_sec": 5}))
    assert eng.config.grid_buster_interlock_lease_ttl_sec == 60

    updated = asyncio.run(
        eng.apply_config_updates(
            {
                "grid_buster_interlock_enabled": True,
                "grid_buster_interlock_fail_closed": True,
                "grid_buster_interlock_lease_ttl_sec": 90,
            }
        )
    )
    assert updated["grid_buster_interlock_enabled"] is True
    assert updated["grid_buster_interlock_fail_closed"] is True
    assert updated["grid_buster_interlock_lease_ttl_sec"] == 90

    # Reload from persisted parameter table on restart
    eng2 = XaracSessionEngine(config=StationConfig(data_dir=str(tmp_path)), db=XaracDatabase(str(tmp_path / "xarac.db")))
    try:
        assert eng2.config.grid_buster_interlock_enabled is True
        assert eng2.config.grid_buster_interlock_fail_closed is True
        assert eng2.config.grid_buster_interlock_lease_ttl_sec == 90
    finally:
        eng2.db.close()
        eng.db.close()


def test_integrations_acquire_conflict_fallback_and_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any, Any]] = []
    mode = {"scenario": "ok"}

    def handler(method: str, url: str, params: Any = None, json_body: Any = None) -> httpx.Response:
        calls.append((method, url, params, json_body))
        req = httpx.Request(method, url)
        if mode["scenario"] == "ok":
            if method == "POST" and url.endswith("/api/interlock/lease"):
                return httpx.Response(200, request=req, json={"ok": True, "acquired": True, "ttl_sec": 45})
            if method == "DELETE" and "/api/interlock/lease/" in url:
                return httpx.Response(200, request=req, json={"ok": True, "released": True})
            if method == "GET" and url.endswith("/api/interlock/can-transmit"):
                return httpx.Response(200, request=req, json={"ok": True, "allowed": True, "actionTaken": "ALLOWED"})
        elif mode["scenario"] == "conflict":
            return httpx.Response(
                409,
                request=req,
                json={
                    "ok": False,
                    "acquired": False,
                    "reason": "Active FT8 QSO with JA1XYZ on IC-7300 (Port 2235)",
                    "blockingPort": 2235,
                    "blockingProtocol": "ft8",
                },
            )
        elif mode["scenario"] == "legacy_404":
            if url.endswith("/api/interlock/lease") or url.endswith("/api/interlock/can-transmit"):
                return httpx.Response(404, request=req, json={"error": "not found"})
            if url.endswith("/api/interlock/status"):
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "ok": True,
                        "any_local_tx_now": False,
                        "ft8_qso_active": True,
                        "ft8_qso_port": 2235,
                        "ft8_qso_call": "W1AW",
                    },
                )
        elif mode["scenario"] == "network_error":
            raise httpx.ConnectError("Connection refused", request=req)
        return httpx.Response(500, request=req)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: FakeAsyncClient(handler, **kw))

    cfg = StationConfig(
        data_dir=str(tmp_path),
        grid_buster_url="https://grid-buster.example.org",
        grid_buster_radio_port=2238,
        grid_buster_interlock_enabled=True,
        grid_buster_interlock_fail_closed=False,
    )
    integ = ExternalIntegrations(cfg, XaracDatabase(str(tmp_path / "xarac.db")))

    # 1. Acquire & release OK
    acq = asyncio.run(integ.acquire_grid_buster_tx_lease(callsign="KH7JF", operator_initiated=True, ttl_sec=45))
    assert acq["acquired"] is True
    assert acq["allowed"] is True
    rel = asyncio.run(integ.release_grid_buster_tx_lease())
    assert rel["released"] is True

    # 2. HTTP 409 Conflict blocks cleanly
    mode["scenario"] = "conflict"
    blk = asyncio.run(integ.acquire_grid_buster_tx_lease(callsign="KH7JF", operator_initiated=True))
    assert blk["allowed"] is False
    assert blk["blocked"] is True
    assert blk["blocking_port"] == 2235
    assert blk["blocking_protocol"] == "ft8"

    # 3. 404 fallback evaluates legacy /api/interlock/status
    mode["scenario"] = "legacy_404"
    leg = asyncio.run(integ.acquire_grid_buster_tx_lease(callsign="KH7JF"))
    assert leg["reachable"] is True
    assert leg["legacy_fallback"] is True
    assert leg["allowed"] is False
    assert leg["blocking_port"] == 2235

    # 4. Unreachable Fail-Open vs Fail-Closed
    mode["scenario"] = "network_error"
    fo = asyncio.run(integ.acquire_grid_buster_tx_lease(callsign="KH7JF"))
    assert fo["reachable"] is False
    assert fo["allowed"] is True
    assert fo["fail_open_active"] is True

    cfg.grid_buster_interlock_fail_closed = True
    fc = asyncio.run(integ.acquire_grid_buster_tx_lease(callsign="KH7JF"))
    assert fc["reachable"] is False
    assert fc["allowed"] is False
    assert fc["blocked"] is True
    assert fc["fail_open_active"] is False
    integ.db.close()


def test_session_engine_gates_manual_and_automated_tx_and_manages_lease_lifecycle(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, grid_buster_interlock_enabled=True)

    # Blocked by another radio -> manual CONNECT / CQ / Beacon / PathFinder raise InterlockBlockedError
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(
        return_value={
            "ok": False,
            "reachable": True,
            "acquired": False,
            "allowed": False,
            "blocked": True,
            "fail_open_active": False,
            "blocking_port": 2235,
            "blocking_protocol": "ft8",
            "reason": "Active FT8 QSO on IC-7300 (Port 2235)",
            "error": "Active FT8 QSO on IC-7300 (Port 2235)",
        }
    )
    eng.integrations.release_grid_buster_tx_lease = AsyncMock(return_value={"ok": True, "released": True})

    with pytest.raises(InterlockBlockedError, match="Active FT8 QSO"):
        asyncio.run(eng.initiate_connect("W1AW"))
    with pytest.raises(InterlockBlockedError):
        asyncio.run(eng.transmit_cq())
    with pytest.raises(InterlockBlockedError):
        asyncio.run(eng.transmit_beacon(operator_initiated=True))
    with pytest.raises(InterlockBlockedError):
        asyncio.run(eng.transmit_pathfinder("W1AW", operator_initiated=True))

    # Automated beacon / pathfinder defers politely without raising
    auto_bcn = asyncio.run(eng.transmit_beacon(operator_initiated=False))
    assert auto_bcn["transmitted"] is False
    assert auto_bcn["interlock_blocked"] is True
    auto_pf = asyncio.run(eng.transmit_pathfinder("W1AW", operator_initiated=False))
    assert auto_pf["transmitted"] is False
    assert auto_pf["interlock_blocked"] is True
    eng.modem.send_kiss_frame.assert_not_awaited()

    # Now Grid Buster grants clearance -> connect acquires lease, disconnect releases lease
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(
        return_value={
            "ok": True,
            "reachable": True,
            "acquired": True,
            "allowed": True,
            "blocked": False,
            "fail_open_active": False,
            "ttl_sec": 60,
            "reason": "",
            "error": "",
        }
    )
    asyncio.run(eng.initiate_connect("W1AW"))
    assert eng._interlock_lease_held is True
    assert eng.get_full_status()["interlock"]["lease_held"] is True

    # Disconnecting releases the Grid Buster lease cleanly
    asyncio.run(eng._on_disconnected())
    assert eng._interlock_lease_held is False
    eng.integrations.release_grid_buster_tx_lease.assert_awaited()
    eng.db.close()


def test_fail_open_warning_state_exposed_in_status_and_rest_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = _make_engine(tmp_path, grid_buster_interlock_enabled=True, grid_buster_interlock_fail_closed=False)
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(
        return_value={
            "ok": False,
            "reachable": False,
            "acquired": False,
            "allowed": True,
            "blocked": False,
            "fail_open_active": True,
            "reason": "Grid Buster TX interlock unreachable — operating fail-open (timeout)",
            "error": "timeout",
        }
    )
    eng.integrations.fetch_grid_buster_interlock_status = AsyncMock(
        return_value={
            "ok": False,
            "reachable": False,
            "acquired": False,
            "allowed": True,
            "blocked": False,
            "fail_open_active": True,
            "reason": "Grid Buster TX interlock unreachable — operating fail-open (timeout)",
            "error": "timeout",
        }
    )

    # Fail-Open allows TX while flagging fail_open_warning=True for the UI warning banner
    res = asyncio.run(eng.transmit_beacon(operator_initiated=True))
    assert res["transmitted"] is True
    st = eng.get_full_status()
    assert st["interlock"]["enabled"] is True
    assert st["interlock"]["reachable"] is False
    assert st["interlock"]["fail_open_warning"] is True

    # Verify REST API endpoints (/api/integrations/test-interlock, /api/integrations/interlock, 409 on blocked connect)
    monkeypatch.setattr(main_mod, "engine", eng)
    client = TestClient(main_mod.app)
    test_resp = client.post("/api/integrations/test-interlock")
    assert test_resp.status_code == 200
    assert test_resp.json()["reachable"] is False
    assert test_resp.json()["fail_open_active"] is True

    # Simulate blocked connect -> HTTP 409 Conflict
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(
        return_value={
            "ok": False,
            "reachable": True,
            "acquired": False,
            "allowed": False,
            "blocked": True,
            "fail_open_active": False,
            "blocking_port": 2235,
            "blocking_protocol": "ft8",
            "reason": "Active FT8 QSO on IC-7300 (Port 2235)",
            "error": "Active FT8 QSO on IC-7300 (Port 2235)",
        }
    )
    conn_resp = client.post("/api/session/connect", json={"callsign": "W1AW"})
    assert conn_resp.status_code == 409
    assert "Active FT8 QSO" in conn_resp.json()["detail"]
    eng.db.close()


def test_ui_exposes_editable_interlock_settings_and_fail_open_warning_banner() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    index_html = (repo_root / "ui" / "index.html").read_text(encoding="utf-8")
    app_js = (repo_root / "ui" / "app.js").read_text(encoding="utf-8")
    styles_css = (repo_root / "ui" / "styles.css").read_text(encoding="utf-8")

    assert 'id="interlock-status-pill"' in index_html
    assert 'id="interlock-warning-banner"' in index_html
    assert 'role="alert"' in index_html
    assert 'id="cfg-grid_buster_interlock_enabled"' in app_js
    assert 'id="cfg-grid_buster_interlock_fail_closed"' in app_js
    assert 'id="cfg-grid_buster_interlock_lease_ttl_sec"' in app_js
    assert 'id="btn-test-interlock"' in app_js
    assert "TX INTERLOCK UNREACHABLE (FAIL-OPEN)" in app_js
    assert ".interlock-warning-banner" in styles_css


def test_port_change_releases_original_lease_and_tick_handles_errors(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, grid_buster_interlock_enabled=True)
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(
        return_value={
            "ok": True,
            "reachable": True,
            "acquired": True,
            "allowed": True,
            "blocked": False,
            "fail_open_active": False,
            "port": 2238,
            "ttl_sec": 60,
            "reason": "",
            "error": "",
        }
    )
    eng.integrations.release_grid_buster_tx_lease = AsyncMock(return_value={"ok": True, "released": True})

    asyncio.run(eng.initiate_connect("W1AW"))
    assert eng._interlock_lease_port == 2238

    # Changing radio port in Settings must release the lease on the ORIGINAL port (2238)
    asyncio.run(eng.apply_config_updates({"grid_buster_radio_port": 2235}))
    eng.integrations.release_grid_buster_tx_lease.assert_awaited_once_with(port=2238)
    assert eng._interlock_lease_held is False

    # Unexpected exception during background refresh must not crash telemetry tick
    eng.modem.state.link_state = "CONNECTED"
    eng.integrations.acquire_grid_buster_tx_lease = AsyncMock(side_effect=RuntimeError("boom"))
    asyncio.run(eng._handle_interlock_telemetry_tick(now=1_000_000.0))
    eng.db.close()
