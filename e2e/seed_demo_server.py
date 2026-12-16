"""Launches an isolated localhost XarAC instance with seeded demo RF data for Cypress E2E recordings."""

from __future__ import annotations

import argparse
import os
import tempfile

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated XarAC demo server for Cypress E2E tests.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8198)
    parser.add_argument("--data-dir", default="")
    args = parser.parse_args()

    tmp_obj = None
    data_dir = args.data_dir
    if not data_dir:
        tmp_obj = tempfile.TemporaryDirectory(prefix="xarac-cypress-")
        data_dir = tmp_obj.name

    os.environ["XARAC_DATA_DIR"] = data_dir
    os.environ["XARAC_CALLSIGN"] = "K7NGS"
    os.environ["XARAC_FULL_CALLSIGN"] = "K7NGS"
    os.environ["XARAC_LOCATOR"] = "CN86rx"
    os.environ["XARAC_NAME"] = "Dan"
    os.environ["XARAC_QTH"] = "Newington, CT"
    os.environ["XARAC_RIG"] = "IC-705"
    os.environ["XARAC_POWER"] = "5W"
    os.environ["XARAC_ANTENNA"] = "End-Fed"
    os.environ["XARA_HOST"] = "127.0.0.1"
    os.environ["XARA_CONTROL_PORT"] = "1"
    os.environ["XARA_DATA_PORT"] = "1"
    os.environ["XARA_KISS_PORT"] = "1"
    os.environ["RIGCTLD_HOST"] = "127.0.0.1"
    os.environ["RIGCTLD_PORT"] = "1"
    os.environ["GRID_BUSTER_URL"] = ""
    os.environ["GRID_BUSTER_LOG_ENABLED"] = "false"

    import xarac.main as main_mod

    eng = main_mod.engine
    eng.scheduler.update_psk_corridor_data(
        {
            "ok": True,
            "my_grid": "CN86",
            "summary": {
                "20m": {"count": 4, "home_count": 2, "avg_distance": 2850, "avg_snr": -6, "wanted_count": 2},
                "15m": {"count": 2, "home_count": 1, "avg_distance": 4100, "avg_snr": -9, "wanted_count": 1},
                "40m": {"count": 3, "home_count": 0, "avg_distance": 1200, "avg_snr": -4, "wanted_count": 0},
            },
            "spots": [
                {"sc": "N8CMB", "sl": "EM79", "rc": "K7NGS", "rl": "CN86", "f": 14105000, "s": -5, "md": "VARAC", "t": 1795660000},
                {"sc": "JA1XYZ", "sl": "PM95", "rc": "W7ABC", "rl": "CN87", "f": 21105000, "s": -11, "md": "VARAC", "t": 1795660000},
                {"sc": "K6VAR", "sl": "CM87", "rc": "N7XYZ", "rl": "CN85", "f": 7105000, "s": -2, "md": "VARAC", "t": 1795660000},
            ],
        }
    )
    eng.db.add_cqframe(
        1,
        "KH7JF",
        "20m",
        14105000,
        500,
        -4,
        slot=0,
        locator="BL01XH",
        data="BEACON BL01XH",
        is_bbs=True,
        vmail_parking_allowed=True,
    )
    eng.db.add_cqframe(
        2,
        "KD0REX",
        "20m",
        14106500,
        2300,
        3,
        slot=2,
        locator="DM79OP",
        data="CQ Slot +2",
        is_bbs=True,
        vmail_parking_allowed=True,
        is_emcomm=True,
    )
    eng.db.add_cqframe(
        1,
        "W0TRM",
        "20m",
        14105000,
        500,
        11,
        slot=0,
        locator="DM79OP",
        data="BEACON DM79OP",
        vmail_parking_allowed=True,
        is_email_gateway=True,
        is_ai_gateway=True,
    )
    eng.db.add_broadcast("W0TRM", "ALL", "", "20m", 14105000, 11, "20m XarAC net check-ins open @ARES")
    eng.db.add_alert(1, "W0TRM", "ALL", "20m", 14105000, 11, "@ARES", "20m XarAC net check-ins open @ARES")
    q_guid = eng.db.create_qso(
        callsign="KH7JF",
        my_callsign="K7NGS",
        frequency=14105750,
        band="20m",
        bandwidth=500,
        my_power="5W",
        my_rig="IC-705",
        my_antenna="End-Fed",
    )
    eng.db.finalize_qso(
        q_guid,
        snr_sent="+02",
        snr_received="-03",
        name="Jeff",
        qth="Ewa Beach, HI",
        locator="BL01XH",
        comments="Clean 20m Pacific path",
    )
    eng.db.upsert_contact(
        "KH7JF",
        name="Jeff",
        qth="Ewa Beach, HI",
        locator="BL01XH",
        rig="IC-7300",
        power="50W",
        antenna="Hexbeam",
    )
    with open(os.path.join(eng.files.bbs_dir, "ares_bulletin.txt"), "wb") as f:
        f.write(b"Western Washington ARES HF Digital Bulletin #42\n")

    try:
        uvicorn.run(main_mod.app, host=args.host, port=args.port, log_level="warning")
    finally:
        if tmp_obj is not None:
            tmp_obj.cleanup()


if __name__ == "__main__":
    main()
