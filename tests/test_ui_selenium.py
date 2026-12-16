"""Headless Chrome Selenium E2E browser test suite for the XarAC Web Console."""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
from collections.abc import Generator

import httpx
import pytest
import uvicorn

try:
    from selenium import webdriver
    from selenium.common.exceptions import StaleElementReferenceException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import Select, WebDriverWait

    SELENIUM_AVAILABLE = True
except ImportError:  # pragma: no cover
    SELENIUM_AVAILABLE = False

pytestmark = [
    pytest.mark.selenium,
    pytest.mark.skipif(not SELENIUM_AVAILABLE, reason="selenium package is not installed"),
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_demo_state(engine) -> None:
    """Seeds realistic heard stations, broadcasts, BBS file, alert, and QSO history into temp SQLite."""
    engine.config.callsign = "K7NGS"
    engine.config.full_callsign = "K7NGS"
    engine.config.locator = "CN86rx"
    engine.config.name = "Dan"
    engine.config.qth = "Newington, CT"
    engine.config.rig = "IC-705"
    engine.config.power = "5W"
    engine.config.antenna = "End-Fed"

    engine.db.add_cqframe(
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
    engine.db.add_cqframe(
        2,
        "KD0REX",
        "20m",
        14106500,
        2300,
        +3,
        slot=2,
        locator="DM79OP",
        data="CQ Slot +2",
        is_bbs=True,
        vmail_parking_allowed=True,
        is_emcomm=True,
    )
    engine.db.add_cqframe(
        1,
        "W0TRM",
        "20m",
        14105000,
        500,
        +11,
        slot=0,
        locator="DM79OP",
        data="BEACON DM79OP",
        vmail_parking_allowed=True,
        is_email_gateway=True,
        is_ai_gateway=True,
    )
    engine.db.add_broadcast("W0TRM", "ALL", "", "20m", 14105000, 11, "20m XarAC net check-ins open @ARES")
    engine.db.add_alert(1, "W0TRM", "ALL", "20m", 14105000, 11, "@ARES", "20m XarAC net check-ins open @ARES")

    q_guid = engine.db.create_qso(
        callsign="KH7JF",
        my_callsign="K7NGS",
        frequency=14105750,
        band="20m",
        bandwidth=500,
        my_power="5W",
        my_rig="IC-705",
        my_antenna="End-Fed",
    )
    engine.db.finalize_qso(
        q_guid,
        snr_sent="+02",
        snr_received="-03",
        name="Jeff",
        qth="Ewa Beach, HI",
        locator="BL01XH",
        comments="Clean 20m Pacific path",
    )
    engine.db.upsert_contact(
        "KH7JF",
        name="Jeff",
        qth="Ewa Beach, HI",
        locator="BL01XH",
        rig="IC-7300",
        power="50W",
        antenna="Hexbeam",
    )
    with open(os.path.join(engine.files.bbs_dir, "ares_bulletin.txt"), "wb") as f:
        f.write(b"Western Washington ARES HF Digital Bulletin #42\n")

    engine.scheduler.update_psk_corridor_data(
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


@pytest.fixture(scope="module")
def live_server() -> Generator[tuple[str, object], None, None]:
    """Starts an isolated local XarAC Uvicorn instance backed by a temporary SQLite database."""
    with tempfile.TemporaryDirectory(prefix="xarac-selenium-") as tmpdir:
        os.environ["XARAC_DATA_DIR"] = tmpdir
        os.environ["XARA_HOST"] = "127.0.0.1"
        os.environ["XARA_CONTROL_PORT"] = "1"
        os.environ["XARA_DATA_PORT"] = "1"
        os.environ["XARA_KISS_PORT"] = "1"
        os.environ["RIGCTLD_HOST"] = "127.0.0.1"
        os.environ["RIGCTLD_PORT"] = "1"
        os.environ["GRID_BUSTER_URL"] = ""
        os.environ["GRID_BUSTER_LOG_ENABLED"] = "false"

        import xarac.main as main_mod
        from xarac.config import StationConfig
        from xarac.session_engine import XaracSessionEngine

        cfg = StationConfig(
            data_dir=tmpdir,
            xara_host="127.0.0.1",
            xara_control_port=1,
            xara_data_port=1,
            xara_kiss_port=1,
            rigctld_host="127.0.0.1",
            rigctld_port=1,
            grid_buster_url="",
            grid_buster_log_enabled=False,
        )
        test_engine = XaracSessionEngine(config=cfg, event_broadcaster=main_mod.ws_hub.broadcast)
        _seed_demo_state(test_engine)

        orig_engine = main_mod.engine
        main_mod.engine = test_engine

        port = _pick_free_port()
        uv_cfg = uvicorn.Config(app=main_mod.app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(uv_cfg)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                resp = httpx.get(f"{base_url}/healthz", timeout=0.5)
                if resp.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            server.should_exit = True
            raise RuntimeError("Isolated XarAC Uvicorn test server did not become healthy in time")

        try:
            yield base_url, test_engine
        finally:
            server.should_exit = True
            thread.join(timeout=4.0)
            test_engine.db.close()
            main_mod.engine = orig_engine


@pytest.fixture(scope="module")
def driver() -> Generator[webdriver.Chrome, None, None]:
    """Provides a headless Chrome WebDriver sized for desktop operator layout."""
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--remote-debugging-pipe")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--window-size=1440,960")

    try:
        drv = webdriver.Chrome(options=chrome_options)
    except Exception as exc:
        pytest.skip(f"Chrome WebDriver could not be initialized: {exc}")

    try:
        yield drv
    finally:
        drv.quit()


def _make_wait(driver: webdriver.Chrome, timeout: float = 8.0) -> WebDriverWait:
    return WebDriverWait(driver, timeout, ignored_exceptions=(StaleElementReferenceException,))


def _wait_for_modal_title(wait: WebDriverWait, expected_substring: str) -> None:
    wait.until(EC.visibility_of_element_located((By.ID, "modal-backdrop")))
    wait.until(lambda d: expected_substring in d.find_element(By.ID, "modal-title").text)


def _close_modal(driver: webdriver.Chrome, wait: WebDriverWait) -> None:
    driver.find_element(By.CSS_SELECTOR, ".modal-header button").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))


def test_01_cockpit_hydration_header_controls_and_datastream_views(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)

    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)
    assert "CN86rx" in driver.find_element(By.ID, "hdr-locator").text
    assert "14.105000 MHz" in driver.find_element(By.ID, "vfo-freq").text
    assert "ON CALLING FREQ" in driver.find_element(By.ID, "vfo-cf-badge").text
    assert "DISCONNECTED" in driver.find_element(By.ID, "led-link").text

    # Heard Beacons & CQs + Broadcasts hydrate with capability pills and Ping/Connect actions
    wait.until(lambda d: "KH7JF" in d.find_element(By.ID, "heard-list").text)
    heard_text = driver.find_element(By.ID, "heard-list").text
    assert "KD0REX" in heard_text
    assert "W0TRM" in heard_text
    assert "VMail" in heard_text and "BBS" in heard_text
    assert "20m XarAC net check-ins open" in driver.find_element(By.ID, "broadcast-list").text

    # UI Mode switch (Simple -> EmComm -> Advanced) with real layout differentiation
    driver.find_element(By.CSS_SELECTOR, 'button[data-uimode="Simple"]').click()
    wait.until(lambda d: d.find_element(By.TAG_NAME, "body").get_attribute("data-ui-mode") == "Simple")
    assert not driver.find_element(By.XPATH, "//nav//button[normalize-space()='Path Analyzer']").is_displayed()
    assert not driver.find_element(By.ID, "emcomm-mode-banner").is_displayed()

    driver.find_element(By.CSS_SELECTOR, 'button[data-uimode="EmComm"]').click()
    wait.until(lambda d: d.find_element(By.TAG_NAME, "body").get_attribute("data-ui-mode") == "EmComm")
    assert driver.find_element(By.ID, "emcomm-mode-banner").is_displayed()
    driver.find_element(By.ID, "chk-emcomm-filter").click()
    wait.until(lambda d: "KH7JF" not in d.find_element(By.ID, "heard-list").text)
    assert "KD0REX" in driver.find_element(By.ID, "heard-list").text
    driver.find_element(By.ID, "chk-emcomm-filter").click()
    wait.until(lambda d: "KH7JF" in d.find_element(By.ID, "heard-list").text)
    driver.find_element(By.XPATH, "//button[normalize-space()='Insert EmComm SITREP']").click()
    assert "EMCOMM SITREP de <CALL>" in driver.find_element(By.ID, "chat-input").get_attribute("value")
    driver.find_element(By.ID, "chat-input").clear()

    driver.find_element(By.CSS_SELECTOR, 'button[data-uimode="Advanced"]').click()
    wait.until(lambda d: d.find_element(By.TAG_NAME, "body").get_attribute("data-ui-mode") == "Advanced")
    assert driver.find_element(By.XPATH, "//nav//button[normalize-space()='Path Analyzer']").is_displayed()

    # Inline ? toggletip & searchable ? Help modal
    driver.find_element(By.CSS_SELECTOR, 'button[popovertarget="tip-autoband"]').click()
    wait.until(lambda d: d.find_element(By.ID, "tip-autoband").is_displayed())
    assert "Allowed Bands" in driver.find_element(By.ID, "tip-autoband").text
    driver.find_element(By.CSS_SELECTOR, ".brand-badge").click()

    driver.find_element(By.XPATH, "//nav//button[contains(., 'Help')]").click()
    _wait_for_modal_title(wait, "OPERATOR HELP")
    help_search = wait.until(EC.presence_of_element_located((By.ID, "help-search-input")))
    help_search.send_keys("Postfix")
    visible_sections = [
        el for el in driver.find_elements(By.CSS_SELECTOR, "#help-sections-list .help-section")
        if "hidden" not in (el.get_attribute("class") or "")
    ]
    assert len(visible_sections) >= 1 and any("Postfix" in el.text for el in visible_sections)
    help_search.clear()
    _close_modal(driver, wait)

    # Away, Sound, Notify & PTT Disabled toggles
    away_btn = driver.find_element(By.ID, "btn-away")
    away_btn.click()
    wait.until(lambda d: "Away: ON" in d.find_element(By.ID, "btn-away").text)
    away_btn.click()
    wait.until(lambda d: "Away: OFF" in d.find_element(By.ID, "btn-away").text)

    sound_btn = driver.find_element(By.ID, "btn-sound-toggle")
    sound_btn.click()
    wait.until(lambda d: "Sound: OFF" in d.find_element(By.ID, "btn-sound-toggle").text)
    sound_btn.click()
    wait.until(lambda d: "Sound: ON" in d.find_element(By.ID, "btn-sound-toggle").text)

    ptt_btn = driver.find_element(By.ID, "btn-ptt-disable")
    ptt_btn.click()
    wait.until(lambda d: "PTT Disabled: ON" in d.find_element(By.ID, "btn-ptt-disable").text)
    ptt_btn.click()
    wait.until(lambda d: "PTT Disabled: OFF" in d.find_element(By.ID, "btn-ptt-disable").text)

    autolog_btn = driver.find_element(By.ID, "btn-autolog")
    assert "Auto-Log: OFF" in autolog_btn.text
    autolog_btn.click()
    wait.until(lambda d: "Auto-Log: ON" in d.find_element(By.ID, "btn-autolog").text)
    autolog_btn.click()
    wait.until(lambda d: "Auto-Log: OFF" in d.find_element(By.ID, "btn-autolog").text)

    # Toggle Chat Bubbles <-> Classic Terminal view
    driver.find_element(By.ID, "btn-chat-classic").click()
    assert "hidden" in (driver.find_element(By.ID, "chat-messages-feed").get_attribute("class") or "")
    assert "hidden" not in (driver.find_element(By.ID, "chat-messages-classic").get_attribute("class") or "")
    driver.find_element(By.ID, "btn-chat-classic").click()
    assert "hidden" not in (driver.find_element(By.ID, "chat-messages-feed").get_attribute("class") or "")

    # On-demand Raw Operational DataStream Modal
    driver.find_element(By.ID, "btn-nav-datastream").click()
    _wait_for_modal_title(wait, "DATASTREAM")
    wait.until(EC.presence_of_element_located((By.ID, "ds-modal-search")))
    assert "Retention TTL" in driver.find_element(By.ID, "modal-body").text
    _close_modal(driver, wait)


def test_02_vfo_band_slot_sniffer_init_and_qsy_banner(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)

    # Auto Band checkbox defaults OFF for amp safety, toggles cleanly ON/OFF
    ab_chk = driver.find_element(By.ID, "chk-autoband")
    assert not ab_chk.is_selected()
    ab_chk.click()
    wait.until(lambda d: "Auto-Band: ON" in d.find_element(By.ID, "autoband-status-pill").text)
    driver.find_element(By.ID, "chk-autoband").click()
    wait.until(lambda d: "Auto-Band: OFF" in d.find_element(By.ID, "autoband-status-pill").text)

    # Band switch to 40m -> 7.105000 MHz, then back to 20m -> 14.105000 MHz
    Select(driver.find_element(By.ID, "band-select")).select_by_value("40m")
    wait.until(lambda d: "7.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)
    Select(driver.find_element(By.ID, "band-select")).select_by_value("20m")
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)

    # Slot selector (+2 -> 14.106500 MHz), Return CF -> 14.105000 MHz
    Select(driver.find_element(By.ID, "slot-select")).select_by_value("2")
    wait.until(lambda d: "14.106500 MHz" in d.find_element(By.ID, "vfo-freq").text)
    assert "WORKING FREQ" in driver.find_element(By.ID, "vfo-cf-badge").text

    driver.find_element(By.XPATH, "//button[normalize-space()='Return CF']").click()
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)
    assert "ON CALLING FREQ" in driver.find_element(By.ID, "vfo-cf-badge").text

    # Init Radio conditioning button
    driver.find_element(By.XPATH, "//button[normalize-space()='Init Radio']").click()
    wait.until(lambda d: "Radio conditioned" in d.find_element(By.ID, "toast-container").text)

    # Hold Slot Sniffer mousedown -> tunes +1, mouseup -> returns to CF
    sniffer_btn = driver.find_element(By.XPATH, "//button[contains(., 'Hold Slot Sniffer')]")
    ActionChains(driver).click_and_hold(sniffer_btn).perform()
    wait.until(lambda d: "14.105750 MHz" in d.find_element(By.ID, "vfo-freq").text)
    ActionChains(driver).release(sniffer_btn).perform()
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)

    # QSY + triggers outgoing QSY Pending banner (14.105750 MHz) without an Accept QSY button, and Cancel clears it
    driver.find_element(By.XPATH, "//button[normalize-space()='QSY +']").click()
    wait.until(lambda d: "hidden" not in (d.find_element(By.ID, "qsy-invite-banner").get_attribute("class") or ""))
    banner_text = driver.find_element(By.ID, "qsy-invite-banner").text
    assert "14.105750 MHz" in banner_text and "QSY Pending" in banner_text
    assert not driver.find_elements(By.XPATH, "//div[@id='qsy-invite-banner']//button[contains(., 'Accept QSY')]")
    driver.find_element(By.XPATH, "//div[@id='qsy-invite-banner']//button[normalize-space()='Cancel']").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "qsy-invite-banner").get_attribute("class") or ""))

    # Return cleanly to CF
    driver.find_element(By.XPATH, "//button[normalize-space()='Return CF']").click()
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)


def test_03_session_chat_canned_reply_reactions_and_dual_queue(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    # Ensure clean session/queue baseline regardless of prior test order
    httpx.post(f"{base_url}/api/session/disconnect", timeout=3.0)
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    # Initiate connect to W1AW
    target_input = driver.find_element(By.ID, "input-target-call")
    target_input.clear()
    target_input.send_keys("W1AW")
    driver.find_element(By.ID, "btn-connect").click()
    wait.until(lambda d: "CONNECTING" in d.find_element(By.ID, "led-link").text)

    # Insert F1 canned message into composer and send -> goes to CURRENTLY SENDING
    Select(driver.find_element(By.ID, "canned-quick-select")).select_by_index(1)
    chat_input = driver.find_element(By.ID, "chat-input")
    assert "<NAME>" in chat_input.get_attribute("value")
    driver.find_element(By.CSS_SELECTOR, ".btn-send").click()
    wait.until(lambda d: "Newington, CT" in d.find_element(By.ID, "chat-messages-feed").text)
    assert "(Idle)" not in driver.find_element(By.ID, "q-currently-sending").text

    # Send second message -> enters IN QUEUE (Waiting)
    chat_input.send_keys("Second selenium queued line")
    driver.find_element(By.CSS_SELECTOR, ".btn-send").click()
    wait.until(lambda d: "Second selenium queued line" in d.find_element(By.ID, "q-in-queue").text)

    # Pop from IN QUEUE via EDIT -> pulls text back into composer
    driver.find_element(By.XPATH, "//button[normalize-space()='EDIT']").click()
    wait.until(lambda d: "Second selenium queued line" in d.find_element(By.ID, "chat-input").get_attribute("value"))
    assert "(Empty)" in driver.find_element(By.ID, "q-in-queue").text

    # Re-queue and clear pending via CLR, then abort CURRENTLY SENDING via CLR (MAB)
    driver.find_element(By.CSS_SELECTOR, ".btn-send").click()
    wait.until(lambda d: "Second selenium queued line" in d.find_element(By.ID, "q-in-queue").text)
    driver.find_element(By.XPATH, "//button[normalize-space()='CLR']").click()
    wait.until(lambda d: "(Empty)" in driver.find_element(By.ID, "q-in-queue").text)

    driver.find_element(By.XPATH, "//button[normalize-space()='CLR (MAB)']").click()
    wait.until(lambda d: "(Idle)" in driver.find_element(By.ID, "q-currently-sending").text)

    # Reply button & emoji reaction on a chat row
    reply_btn = driver.find_element(By.XPATH, "//div[@id='chat-messages-feed']//button[normalize-space()='↩']")
    reply_btn.click()
    wait.until(lambda d: "hidden" not in (d.find_element(By.ID, "reply-badge").get_attribute("class") or ""))
    driver.find_element(By.ID, "reply-badge").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "reply-badge").get_attribute("class") or ""))

    driver.find_element(By.XPATH, "//div[@id='chat-messages-feed']//button[normalize-space()='👍']").click()
    wait.until(lambda d: "👍" in d.find_element(By.ID, "chat-messages-feed").text)

    # Clear Watermark & Disconnect cleanly
    driver.find_element(By.XPATH, "//button[normalize-space()='Clear WM']").click()
    wait.until(lambda d: "Clear Watermark" in d.find_element(By.ID, "toast-container").text)
    driver.find_element(By.XPATH, "//button[normalize-space()='DISC']").click()
    wait.until(lambda d: "DISCONNECTED" in d.find_element(By.ID, "led-link").text)

    # Delete a conversation thread via sidebar ✕ button + native <dialog> confirmation (Cancel then Delete)
    _, engine = live_server
    engine.db.add_station_entry("KC0TAF", "KC0TAF", "rx", "chat", "6", read_status=1)
    driver.get(base_url)
    wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "button.chat-thread-delete[data-delete-partner='KC0TAF']")) == 1)
    driver.find_element(By.CSS_SELECTOR, "button.chat-thread-delete[data-delete-partner='KC0TAF']").click()
    dialog = wait.until(lambda d: d.find_element(By.ID, "confirm-delete-thread-dialog"))
    wait.until(lambda d: dialog.get_attribute("open") is not None)
    assert "KC0TAF" in dialog.text
    dialog.find_element(By.CSS_SELECTOR, "button[value='cancel']").click()
    wait.until(lambda d: dialog.get_attribute("open") is None)
    assert len(driver.find_elements(By.CSS_SELECTOR, "button.chat-thread-item[data-partner='KC0TAF']")) == 1

    driver.find_element(By.CSS_SELECTOR, "button.chat-thread-delete[data-delete-partner='KC0TAF']").click()
    wait.until(lambda d: dialog.get_attribute("open") is not None)
    dialog.find_element(By.CSS_SELECTOR, "button[value='delete']").click()
    wait.until(lambda d: dialog.get_attribute("open") is None)
    wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "button.chat-thread-item[data-partner='KC0TAF']")) == 0)


def test_04_kiss_beacon_emcomm_cq_slot_and_broadcast_modals(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    # Send Beacon & EmComm Check-In
    driver.find_element(By.XPATH, "//button[normalize-space()='Send Beacon']").click()
    wait.until(lambda d: "Transmitted Unconnected Beacon" in d.find_element(By.ID, "toast-container").text)
    driver.find_element(By.XPATH, "//button[contains(., 'Check-In')]").click()
    wait.until(lambda d: "EmComm Check-In" in d.find_element(By.ID, "toast-container").text)

    # Call CQ Modal -> Slot +1 -> triggers CQ Slot Wait countdown banner -> Return CF Now
    driver.find_element(By.XPATH, "//button[normalize-space()='Call CQ (Slot)']").click()
    _wait_for_modal_title(wait, "CALL CQ")
    Select(driver.find_element(By.ID, "cq-type")).select_by_value("POTA")
    driver.find_element(By.ID, "cq-freetext").send_keys("US-3189")
    driver.find_element(By.XPATH, "//button[contains(., 'Transmit CQ Frame')]").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))
    wait.until(lambda d: "14.105750 MHz" in d.find_element(By.ID, "vfo-freq").text)
    wait.until(lambda d: "Waiting on Slot #1" in d.find_element(By.ID, "countdown-banner").text)
    driver.find_element(By.XPATH, "//button[normalize-space()='Return CF Now']").click()
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)

    # Broadcast Modal -> send unconnected broadcast -> appears in log
    driver.find_element(By.XPATH, "//button[normalize-space()='Broadcast']").click()
    _wait_for_modal_title(wait, "UNCONNECTED KISS BROADCAST")
    wait.until(EC.presence_of_element_located((By.ID, "bcast-msg"))).send_keys("Selenium KISS broadcast check")
    driver.find_element(By.XPATH, "//button[normalize-space()='Transmit Broadcast']").click()
    wait.until(lambda d: "Broadcast sent" in d.find_element(By.ID, "toast-container").text)
    _close_modal(driver, wait)


def test_05_five_tab_settings_editor_save_and_persistence(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    driver.find_element(By.XPATH, "//button[contains(., 'Settings')]").click()
    _wait_for_modal_title(wait, "SETTINGS")
    wait.until(EC.presence_of_element_located((By.ID, "cfg-qth")))

    # Verify all 6 tabs open cleanly, including Tab 6 (Database Storage)
    for target_id in ("cfg-tab-rig", "cfg-tab-modem", "cfg-tab-slots", "cfg-tab-integrations"):
        driver.find_element(By.CSS_SELECTOR, f'button[data-tabtarget="{target_id}"]').click()
        assert "active" in (driver.find_element(By.ID, target_id).get_attribute("class") or "")
    assert driver.find_element(By.ID, "cfg-smtp_host").get_attribute("value") == "localhost"
    assert driver.find_element(By.ID, "cfg-ai_model_name").get_attribute("value") == "qwen3.5:0.8b"
    assert driver.find_element(By.ID, "cfg-grid_buster_url") is not None
    assert driver.find_element(By.ID, "cfg-cluster_enabled") is not None
    carto_el = driver.find_element(By.ID, "cfg-carto_api_key")
    assert carto_el.get_attribute("type") == "password"
    toggle_btn = driver.find_element(By.ID, "btn-toggle-carto-key")
    assert toggle_btn.get_attribute("aria-pressed") == "false"
    toggle_btn.click()
    assert carto_el.get_attribute("type") == "text"
    assert toggle_btn.get_attribute("aria-pressed") == "true"
    carto_el.clear()
    carto_el.send_keys("selenium_test_carto_key")

    # Verify Local HTTPS / TLS Certificate settings controls & validation feedback
    tls_cert_el = driver.find_element(By.ID, "cfg-tls_certfile")
    tls_key_el = driver.find_element(By.ID, "cfg-tls_keyfile")
    tls_enabled_el = driver.find_element(By.ID, "cfg-tls_enabled")
    assert tls_enabled_el.is_selected() is False
    tls_cert_el.clear()
    tls_cert_el.send_keys("/tmp/nonexistent-selenium-cert.crt")
    tls_key_el.clear()
    driver.find_element(By.ID, "btn-verify-tls").click()
    wait.until(lambda d: "TLS Error" in d.find_element(By.ID, "tls-test-result").text)
    assert tls_cert_el.get_attribute("aria-invalid") == "true"
    tls_cert_el.clear()
    tls_cert_el.send_keys("/certs/server.crt")
    assert tls_cert_el.get_attribute("aria-invalid") == "false"

    assert len(driver.find_elements(By.ID, "cfg-adif_udp_host")) == 0
    assert len(driver.find_elements(By.ID, "cfg-dx_cluster_host")) == 0
    assert len(driver.find_elements(By.ID, "cfg-pstrotator_host")) == 0

    # Verify Tab 6 (Database Storage): status summary, MySQL toggle, radio-name prefix helper & preview
    driver.find_element(By.CSS_SELECTOR, 'button[data-tabtarget="cfg-tab-database"]').click()
    assert "active" in (driver.find_element(By.ID, "cfg-tab-database").get_attribute("class") or "")
    wait.until(lambda d: "SQLite" in d.find_element(By.ID, "db-status-summary").text)
    driver.find_element(By.ID, "db-backend-mysql").click()
    driver.find_element(By.ID, "btn-db-use-rig-prefix").click()
    prefix_val = driver.find_element(By.ID, "db-mysql_prefix").get_attribute("value") or ""
    assert prefix_val.endswith("_")
    assert f"{prefix_val}qso" in driver.find_element(By.ID, "db-prefix-preview").text
    driver.find_element(By.ID, "db-backend-sqlite").click()

    driver.find_element(By.CSS_SELECTOR, 'button[data-tabtarget="cfg-tab-station"]').click()
    assert "active" in (driver.find_element(By.ID, "cfg-tab-station").get_attribute("class") or "")

    # Edit QTH and save
    qth_el = driver.find_element(By.ID, "cfg-qth")
    qth_el.clear()
    qth_el.send_keys("Newington, CT (Selenium Verified)")
    driver.find_element(By.XPATH, "//button[normalize-space()='Save Settings']").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))

    # Reload page and verify persisted SQLite value
    driver.refresh()
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)
    driver.find_element(By.XPATH, "//button[contains(., 'Settings')]").click()
    _wait_for_modal_title(wait, "SETTINGS")
    wait.until(EC.presence_of_element_located((By.ID, "cfg-qth")))
    assert driver.find_element(By.ID, "cfg-qth").get_attribute("value") == "Newington, CT (Selenium Verified)"
    driver.find_element(By.CSS_SELECTOR, 'button[data-tabtarget="cfg-tab-integrations"]').click()
    assert driver.find_element(By.ID, "cfg-carto_api_key").get_attribute("value") == "selenium_test_carto_key"
    assert driver.find_element(By.ID, "cfg-tls_certfile").get_attribute("value") == "/certs/server.crt"
    _close_modal(driver, wait)


def test_06_vmail_mailbox_templates_compose_and_delete(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    driver.find_element(By.ID, "btn-nav-vmail").click()
    _wait_for_modal_title(wait, "VMAIL MAILBOX")
    assert "PATH FINDER" not in driver.find_element(By.ID, "modal-title").text.upper()
    wait.until(EC.presence_of_element_located((By.ID, "vm-tpl")))
    assert not driver.find_elements(By.ID, "pf-target")
    assert "Path Finder" not in driver.find_element(By.ID, "modal-body").text

    # Load first Radiogram template, compose, and queue in Outbox
    Select(driver.find_element(By.ID, "vm-tpl")).select_by_index(1)
    to_el = driver.find_element(By.ID, "vm-to")
    to_el.clear()
    to_el.send_keys("W1AW")
    subj_el = driver.find_element(By.ID, "vm-subj")
    subj_el.clear()
    subj_el.send_keys("Selenium Offline VMail Test")
    driver.find_element(By.ID, "btn-vmail-submit-outbox").click()
    wait.until(lambda d: "Selenium Offline VMail Test" in d.find_element(By.ID, "modal-body").text)

    # Verify Outbox renders a Connect / Push Now button directly under the callsign
    outbox_connect = driver.find_element(By.CSS_SELECTOR, "#modal-body .vmail-call-cell .vmail-cell-connect")
    status_resp = httpx.get(f"{base_url}/api/status", timeout=5.0).json()
    expected_label = (
        "Push Now"
        if status_resp["modem"]["link_state"] == "CONNECTED"
        and status_resp["modem"]["connected_callsign"].split("-")[0].upper() == "W1AW"
        else "Connect"
    )
    assert outbox_connect.text.strip() == expected_label

    # Verify Hands-Off VMail controls and Best Relays inspector render in VMail modal
    assert driver.find_element(By.ID, "btn-toggle-vmail-auto-deliver").is_displayed()
    assert driver.find_element(By.ID, "btn-toggle-vmail-auto-pickup").is_displayed()
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Best Relays']").click()
    wait.until(lambda d: "RECOMMENDED TWO-HOP" in d.find_element(By.ID, "vmail-relays-panel").text)
    driver.find_element(By.XPATH, "//div[@id='vmail-relays-panel']//button[normalize-space()='Close']").click()

    # Edit Outbox VMail -> save as Draft -> Move back to Outbox
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Edit']").click()
    wait.until(lambda d: "EDITING VMAIL" in d.find_element(By.ID, "vmail-compose-heading").text)
    subj_el = driver.find_element(By.ID, "vm-subj")
    subj_el.clear()
    subj_el.send_keys("Selenium Edited VMail")
    driver.find_element(By.ID, "btn-vmail-save-draft").click()
    wait.until(lambda d: "Drafts" in d.find_element(By.ID, "vmail-folder-heading").text)
    wait.until(lambda d: "Selenium Edited VMail" in d.find_element(By.ID, "modal-body").text)
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Move to Outbox']").click()
    wait.until(lambda d: "Outbox" in d.find_element(By.ID, "vmail-folder-heading").text)
    wait.until(lambda d: "Selenium Edited VMail" in d.find_element(By.ID, "modal-body").text)

    # Seed two Inbox VMails, verify wide modal, nav unread badge, NEW pill, dedicated Reader Pane,
    # auto-mark-read, re-opening an ALREADY-READ VMail, Mark Unread/Read toggle, Prev/Next, and Reply pre-fill
    resp_older = httpx.post(
        f"{base_url}/api/vmail",
        json={
            "to_callsign": "K7NGS",
            "subject": "older check-in",
            "msg": "Earlier inbox message body for Prev/Next reader verification.",
            "folder_id": 1,
        },
        timeout=5.0,
    )
    assert resp_older.status_code == 200
    resp = httpx.post(
        f"{base_url}/api/vmail",
        json={
            "to_callsign": "K7NGS",
            "subject": "great sig",
            "msg": "Line one of a longer VMail message over sixty characters so reader displays full text.\n73 Clifford - KK6QMS",
            "folder_id": 1,
        },
        timeout=5.0,
    )
    assert resp.status_code == 200
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[starts-with(normalize-space(), 'Inbox')]").click()
    wait.until(lambda d: "great sig" in d.find_element(By.ID, "modal-body").text)
    assert "modal-wide" in (driver.find_element(By.ID, "modal-card").get_attribute("class") or "")
    wait.until(lambda d: d.find_element(By.ID, "vmail-unread-badge").text.strip() == "2")
    assert "(2)" in driver.title
    assert driver.find_elements(By.CSS_SELECTOR, "#modal-body tr.vmail-row-unread .vmail-new-badge")

    # Click Subject button to open full VMail in the dedicated Reader Pane and auto-mark read
    great_sig_subj_btn = driver.find_element(
        By.XPATH, "//tbody[@id='vmail-table-body']//button[contains(@class,'vmail-subj-btn') and contains(., 'great sig')]"
    )
    great_sig_subj_btn.click()
    wait.until(lambda d: d.find_element(By.ID, "vmail-reader-panel").is_displayed())
    assert "great sig" in driver.find_element(By.ID, "vmail-reader-subject").text
    assert "73 Clifford - KK6QMS" in driver.find_element(By.ID, "vmail-reader-body").text
    wait.until(lambda d: d.find_element(By.ID, "vmail-unread-badge").text.strip() == "1")
    assert "(1)" in driver.title

    # Close reader and re-open the ALREADY-READ VMail via its explicit Read button (regression check)
    driver.find_element(By.ID, "btn-vmail-reader-close").click()
    wait.until(lambda d: not d.find_element(By.ID, "vmail-reader-panel").is_displayed())
    great_sig_read_btn = driver.find_element(
        By.XPATH,
        "//tbody[@id='vmail-table-body']//tr[contains(., 'great sig')]//button[contains(@class,'vmail-btn-read')]",
    )
    great_sig_read_btn.click()
    wait.until(lambda d: d.find_element(By.ID, "vmail-reader-panel").is_displayed())
    assert "73 Clifford - KK6QMS" in driver.find_element(By.ID, "vmail-reader-body").text

    # Toggle Mark Unread -> badge returns to 2 -> Mark Read -> badge drops back to 1
    driver.find_element(By.ID, "btn-vmail-reader-toggle-read").click()
    wait.until(lambda d: d.find_element(By.ID, "vmail-unread-badge").text.strip() == "2")
    driver.find_element(By.ID, "btn-vmail-reader-toggle-read").click()
    wait.until(lambda d: d.find_element(By.ID, "vmail-unread-badge").text.strip() == "1")

    # Step Next to older check-in -> auto-marks second Inbox VMail read -> nav badge hides
    driver.find_element(By.ID, "btn-vmail-reader-next").click()
    wait.until(lambda d: "older check-in" in d.find_element(By.ID, "vmail-reader-subject").text)
    assert "Earlier inbox message body" in driver.find_element(By.ID, "vmail-reader-body").text
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "vmail-unread-badge").get_attribute("class") or ""))
    assert "(1)" not in driver.title

    # Step Prev back to great sig and verify Reply pre-fill from reader action bar
    driver.find_element(By.ID, "btn-vmail-reader-prev").click()
    wait.until(lambda d: "great sig" in d.find_element(By.ID, "vmail-reader-subject").text)
    driver.find_element(By.ID, "btn-vmail-reader-reply").click()
    assert driver.find_element(By.ID, "vm-subj").get_attribute("value") == "Re: great sig"

    # Switch back to Outbox and delete the test VMail cleanly
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[starts-with(normalize-space(), 'Outbox')]").click()
    wait.until(lambda d: "Selenium Edited VMail" in d.find_element(By.ID, "modal-body").text)

    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Delete']").click()
    wait.until(lambda d: "Selenium Edited VMail" not in d.find_element(By.ID, "modal-body").text)

    # Compose and queue an Email Gateway VMail WITHOUT a destination callsign
    to_el = driver.find_element(By.ID, "vm-to")
    to_el.clear()
    via_el = driver.find_element(By.ID, "vm-via")
    via_el.clear()
    email_el = driver.find_element(By.ID, "vm-email")
    email_el.clear()
    email_el.send_keys("seensaturday@gmail.com")
    subj_el = driver.find_element(By.ID, "vm-subj")
    subj_el.clear()
    subj_el.send_keys("SEEN Saturday Check-in")
    body_el = driver.find_element(By.ID, "vm-body")
    body_el.clear()
    body_el.send_keys("K7NGS, Dan, Newington, CT, HF. Checking in with XarAC.")
    driver.find_element(By.ID, "btn-vmail-submit-outbox").click()
    wait.until(lambda d: "seensaturday@gmail.com" in d.find_element(By.ID, "modal-body").text)
    assert "SEEN Saturday Check-in" in driver.find_element(By.ID, "modal-body").text
    assert driver.find_element(By.ID, "vm-to").get_attribute("aria-invalid") == "false"
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Delete']").click()
    wait.until(lambda d: "SEEN Saturday Check-in" not in d.find_element(By.ID, "modal-body").text)
    _close_modal(driver, wait)


def test_07_connected_tools_files_shrinker_bbs_inquire_games_and_qsl(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    # Move to Slot +1 so file/game actions are allowed off Calling Frequency
    Select(driver.find_element(By.ID, "slot-select")).select_by_value("1")
    wait.until(lambda d: "14.105750 MHz" in d.find_element(By.ID, "vfo-freq").text)

    # 1. File Transfer Modal (upload a temporary text file)
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
        tf.write(b"Hello Selenium File Transfer over XarAC!")
        temp_txt = tf.name
    try:
        driver.find_element(By.XPATH, "//button[normalize-space()='Send File']").click()
        _wait_for_modal_title(wait, "FILE TRANSFER")
        wait.until(EC.presence_of_element_located((By.ID, "file-upload-input"))).send_keys(temp_txt)
        driver.find_element(By.XPATH, "//button[normalize-space()='Start File Transfer']").click()
        wait.until(lambda d: "Offered" in d.find_element(By.ID, "toast-container").text)
        driver.find_element(By.XPATH, "//button[contains(., 'Abort Active Transfer')]").click()
        _close_modal(driver, wait)
    finally:
        os.unlink(temp_txt)

    # 2. Image Shrinker Modal (verify accurate Original/Shrunk/reduction % with zero 'undefined')
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(b"\x89PNG\r\n\x1a\n" + b"X" * 2400)
        temp_img = tf.name
    try:
        driver.find_element(By.XPATH, "//button[normalize-space()='Image Shrinker']").click()
        _wait_for_modal_title(wait, "IMAGE SHRINKER")
        wait.until(EC.presence_of_element_located((By.ID, "shrink-file"))).send_keys(temp_img)
        driver.find_element(By.XPATH, "//button[contains(., 'Preview Size')]").click()
        wait.until(lambda d: "hidden" not in (d.find_element(By.ID, "shrink-preview-box").get_attribute("class") or ""))
        preview_txt = driver.find_element(By.ID, "shrink-preview-box").text
        assert "undefined" not in preview_txt.lower()
        assert "2408 B" in preview_txt
        assert "seconds" in preview_txt
        _close_modal(driver, wait)
    finally:
        os.unlink(temp_img)

    # 3. BBS Files Modal -> sees seeded ares_bulletin.txt, uploads & deletes a file via web UI, and queries <BLR>
    with tempfile.NamedTemporaryFile(suffix="_bbs_test.txt", delete=False) as tf:
        tf.write(b"Selenium BBS upload verification payload\n")
        temp_bbs = tf.name
        temp_bbs_name = os.path.basename(temp_bbs)
    try:
        driver.find_element(By.XPATH, "//button[normalize-space()='BBS Files']").click()
        _wait_for_modal_title(wait, "BULLETIN BOARD")
        wait.until(lambda d: "ares_bulletin.txt" in d.find_element(By.ID, "modal-body").text)
        wait.until(EC.presence_of_element_located((By.ID, "bbs-upload-input"))).send_keys(temp_bbs)
        driver.find_element(By.ID, "btn-bbs-upload").click()
        wait.until(lambda d: temp_bbs_name in d.find_element(By.ID, "modal-body").text)
        driver.find_element(
            By.XPATH, f"//tr[contains(., '{temp_bbs_name}')]//button[normalize-space()='Del']"
        ).click()
        wait.until(lambda d: temp_bbs_name not in d.find_element(By.ID, "modal-body").text)
        driver.find_element(By.XPATH, "//button[contains(., 'Query Remote BBS')]").click()
        wait.until(lambda d: "Requested remote BBS catalog" in d.find_element(By.ID, "toast-container").text)
        _close_modal(driver, wait)
    finally:
        os.unlink(temp_bbs)

    # 4. Inquire / Peek Modal -> <INFO>
    driver.find_element(By.XPATH, "//button[normalize-space()='Inquire / Peek']").click()
    _wait_for_modal_title(wait, "REMOTE INQUIRE")
    driver.find_element(By.XPATH, "//button[contains(., 'Request Station Info')]").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))

    # 5. HamPlay Games Modal -> Invite TTT, play center square, Abort
    driver.find_element(By.XPATH, "//button[normalize-space()='HamPlay Game']").click()
    _wait_for_modal_title(wait, "HAMPLAY")
    driver.find_element(By.XPATH, "//button[contains(., 'Invite Partner')]").click()
    wait.until(lambda d: "INVITING" in d.find_element(By.ID, "modal-body").text)
    driver.find_elements(By.CSS_SELECTOR, ".game-cell")[4].click()
    wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".game-cell")[4].text == "X")
    driver.find_element(By.XPATH, "//button[contains(., 'Abort')]").click()
    wait.until(lambda d: "IDLE" in d.find_element(By.ID, "modal-body").text)
    _close_modal(driver, wait)

    # 6. Visual QSL Card Generator & HF Transfer (SVG preview, browser canvas JPEG, Download + Send Over HF)
    driver.find_element(By.XPATH, "//button[normalize-space()='QSL Card']").click()
    _wait_for_modal_title(wait, "VISUAL QSL CARD")
    driver.find_element(By.XPATH, "//button[normalize-space()='Generate QSL Card']").click()
    wait.until(lambda d: "hidden" not in (d.find_element(By.ID, "qsl-preview-box").get_attribute("class") or ""))
    qsl_html = driver.find_element(By.ID, "qsl-preview-box").get_attribute("innerHTML")
    assert "<svg" in qsl_html
    assert "undefined" not in driver.find_element(By.ID, "qsl-preview-box").text.lower()
    wait.until(lambda d: "480×300 JPEG" in d.find_element(By.ID, "qsl-jpeg-meta").text)
    assert driver.find_element(By.ID, "btn-qsl-download").is_displayed()
    send_qsl_btn = driver.find_element(By.ID, "btn-qsl-send-hf")
    assert send_qsl_btn.is_enabled()
    send_qsl_btn.click()
    wait.until(lambda d: "Offered" in d.find_element(By.ID, "qsl-hf-eligibility").text)
    _close_modal(driver, wait)

    # Return cleanly to CF
    driver.find_element(By.XPATH, "//button[normalize-space()='Return CF']").click()
    wait.until(lambda d: "14.105000 MHz" in d.find_element(By.ID, "vfo-freq").text)


def test_08_alerts_history_analytics_scheduler_ale_canned_and_logqso_modals(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    base_url, _ = live_server
    driver.get(base_url)
    wait = _make_wait(driver)
    wait.until(lambda d: "K7NGS" in d.find_element(By.ID, "hdr-callsign").text)

    # 1. Alerts Modal -> sees seeded @ARES alert & archives it
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Alerts']").click()
    _wait_for_modal_title(wait, "ALERT CENTER")
    wait.until(lambda d: "@ARES" in d.find_element(By.ID, "modal-body").text)
    driver.find_element(By.XPATH, "//div[@id='modal-body']//button[normalize-space()='Archive']").click()
    wait.until(lambda d: "No active unarchived alerts" in d.find_element(By.ID, "modal-body").text)
    _close_modal(driver, wait)

    # 2. 5-Tab Callsign History Dossier -> lookup KH7JF, check tabs, save notes
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='History']").click()
    _wait_for_modal_title(wait, "CALLSIGN HISTORY DOSSIER")
    s_call = wait.until(EC.presence_of_element_located((By.ID, "hist-search-call")))
    s_call.clear()
    s_call.send_keys("KH7JF")
    driver.find_element(By.XPATH, "//button[normalize-space()='Lookup Callsign']").click()
    wait.until(lambda d: "Ewa Beach, HI" in d.find_element(By.ID, "contact-qth").get_attribute("value"))
    driver.find_element(By.CSS_SELECTOR, 'button[data-tabtarget="hist-tab-qsos"]').click()
    assert "20m" in driver.find_element(By.ID, "hist-tab-qsos").text
    driver.find_element(By.CSS_SELECTOR, 'button[data-tabtarget="hist-tab-summary"]').click()
    driver.find_element(By.XPATH, "//button[normalize-space()='Save Contact Record']").click()
    wait.until(lambda d: "Saved Contact Record for KH7JF" in d.find_element(By.ID, "toast-container").text)
    _close_modal(driver, wait)

    # 3. Path Analyzer & Live RF Path Finder -> Path Finder query + 24 UTC hours with no 'undefined'
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Path Analyzer']").click()
    _wait_for_modal_title(wait, "PROPAGATION PATH ANALYZER")
    wait.until(lambda d: "23:00 UTC" in d.find_element(By.ID, "modal-body").text)
    path_txt = driver.find_element(By.ID, "modal-body").text
    assert "00:00 UTC" in path_txt and "23:00 UTC" in path_txt
    assert "undefined" not in path_txt.lower()
    pf_el = driver.find_element(By.ID, "pf-target")
    pf_el.clear()
    pf_el.send_keys("KH7JF")
    driver.find_element(By.XPATH, "//button[contains(., 'Broadcast Path Finder')]").click()
    wait.until(lambda d: "Path Finder" in d.find_element(By.ID, "toast-container").text)
    _close_modal(driver, wait)

    # 4. Interactive Leaflet Station & Propagation Map -> Leaflet canvas, basemap cycle, PSK spots, Station Table, no Aim Rotator
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Map']").click()
    _wait_for_modal_title(wait, "PROPAGATION MAP")
    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#xarac-leaflet-map.leaflet-container")))
    basemap_btn = driver.find_element(By.ID, "map-btn-basemap")
    assert "Dark + Labels" in basemap_btn.text
    basemap_btn.click()
    wait.until(lambda d: "Clean Dark" in d.find_element(By.ID, "map-btn-basemap").text)
    driver.find_element(By.ID, "map-btn-paths").click()
    driver.find_element(By.XPATH, "//summary[contains(., 'Station Directory Table')]").click()
    wait.until(lambda d: "KH7JF" in d.find_element(By.ID, "modal-body").text)
    map_txt = driver.find_element(By.ID, "modal-body").text
    assert "BL01XH" in map_txt and "N8CMB" in map_txt and "km" in map_txt
    assert "Aim Rotator" not in map_txt
    _close_modal(driver, wait)

    # 5. Statistics Dashboard -> real counts & no '[object Object]'
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Stats']").click()
    _wait_for_modal_title(wait, "STATION STATISTICS")
    wait.until(lambda d: "1 QSOs" in d.find_element(By.ID, "modal-body").text)
    stats_txt = driver.find_element(By.ID, "modal-body").text
    assert "20m" in stats_txt and "[object Object]" not in stats_txt
    _close_modal(driver, wait)

    # 6. Auto-Band (PSKReporter), Allowed Bands & Multi-Band Scanner -> toggle ON/OFF
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Auto-Band / Scan']").click()
    _wait_for_modal_title(wait, "AUTO-BAND")
    wait.until(lambda d: "PSKREPORTER CORRIDOR BAND SCORES" in d.find_element(By.ID, "modal-body").text)
    assert "ALLOWED" in driver.find_element(By.ID, "modal-body").text
    assert "LOCKED" in driver.find_element(By.ID, "modal-body").text
    wait.until(EC.element_to_be_clickable((By.XPATH, "//button[normalize-space()='Start Multi-Band Scanner']"))).click()
    wait.until(lambda d: "SCANNING ACTIVE" in d.find_element(By.ID, "modal-body").text)
    driver.find_element(By.XPATH, "//button[normalize-space()='Stop Scanner']").click()
    wait.until(lambda d: "IDLE" in d.find_element(By.ID, "modal-body").text)
    _close_modal(driver, wait)

    # 7. ALE Modal -> rank candidates for KH7JF, launch passive watch, verify live cockpit banner, Skip & Stop
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='ALE']").click()
    _wait_for_modal_title(wait, "AUTOMATIC LINK ESTABLISHMENT")
    ale_in = wait.until(EC.presence_of_element_located((By.ID, "ale-call")))
    ale_in.clear()
    ale_in.send_keys("KH7JF")
    driver.find_element(By.XPATH, "//button[contains(., 'Refresh Intel')]").click()
    wait.until(lambda d: "RANKED CANDIDATE BANDS FOR KH7JF" in d.find_element(By.ID, "modal-body").text)
    assert "ALLOWED" in driver.find_element(By.ID, "modal-body").text
    Select(driver.find_element(By.ID, "ale-mode")).select_by_value("passive_only")
    driver.find_element(By.XPATH, "//button[normalize-space()='Launch ALE Hunt']").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))
    ale_banner = driver.find_element(By.ID, "ale-banner")
    wait.until(lambda d: "hidden" not in (ale_banner.get_attribute("class") or ""))
    assert "KH7JF" in ale_banner.text
    ale_banner.find_element(By.XPATH, ".//button[normalize-space()='Stop ALE']").click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "ale-banner").get_attribute("class") or ""))

    # 8. Canned Messages Modal -> save F1-F5
    driver.find_element(By.XPATH, "//nav//button[normalize-space()='Canned/Gestures']").click()
    _wait_for_modal_title(wait, "CANNED MESSAGES")
    wait.until(EC.element_to_be_clickable((By.XPATH, "//button[normalize-space()='Save Canned Messages']"))).click()
    wait.until(lambda d: "hidden" in (d.find_element(By.ID, "modal-backdrop").get_attribute("class") or ""))

    # 9. Log QSO (Grid Buster -> Wavelog, no DX Spotter or PSTRotator)
    driver.find_element(By.XPATH, "//button[normalize-space()='Log QSO']").click()
    _wait_for_modal_title(wait, "LOG QSO")
    log_call = wait.until(EC.presence_of_element_located((By.ID, "log-call")))
    log_call.clear()
    log_call.send_keys("KL7QR")
    driver.find_element(By.XPATH, "//button[normalize-space()='Log QSO to Wavelog']").click()
    wait.until(lambda d: "KL7QR" in d.find_element(By.ID, "modal-body").text)
    log_txt = driver.find_element(By.ID, "modal-body").text
    assert "Send Telnet DX Spot" not in log_txt
    assert "PSTRotator" not in log_txt
    _close_modal(driver, wait)


def test_09_multiday_chat_utc_date_dividers_and_timestamps(
    driver: webdriver.Chrome, live_server: tuple[str, object]
) -> None:
    """Multi-day threads show sticky UTC day dividers and full YYYY-MM-DD HH:MM:SS UTC timestamps."""
    base_url, engine = live_server

    rows_to_seed = [
        ("KD6HWZ", "SYSTEM", "sys", "session", "Auto-QSY", "Moving to Slot +1 (14.105750 MHz)", "2026-12-09T22:40:50Z"),
        ("KD6HWZ", "K7NGS", "tx", "chat", "", "Checking in on day one", "2026-12-09T22:41:46Z"),
        ("KD6HWZ", "SYSTEM", "sys", "session", "Outgoing QSO Connected", "Outgoing QSO on 20m (14.104975 MHz)", "2026-12-10T18:44:34Z"),
        ("KD6HWZ", "KD6HWZ", "rx", "vmail", "QSY Issues", "Multi-day VMail body", "2026-12-10T18:49:01Z"),
        ("KD6HWZ", "KD6HWZ", "rx", "chat", "", "Day two QSY worked cleanly", "2026-12-10T18:54:50Z"),
        ("KD6HWZ", "K7NGS", "tx", "file", "notes.txt", "Sent file notes.txt (120 B)", "2026-12-12T03:15:22Z"),
    ]
    for partner, sender, direction, cat, subj, body, ts in rows_to_seed:
        entry = engine.db.add_station_entry(
            partner,
            sender,
            direction,
            cat,
            body,
            subject=subj,
            band="20m",
            snr="+19",
            read_status=1,
        )
        engine.db.execute(
            "UPDATE station_stream SET creation_time = ? WHERE guid = ?",
            (ts, entry["guid"]),
        )

    driver.get(base_url)
    wait = _make_wait(driver)
    thread_btn = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, "button.chat-thread-item[data-partner='KD6HWZ']"))
    )
    thread_time = thread_btn.find_element(By.CSS_SELECTOR, "time.chat-thread-time")
    assert thread_time.text.strip() in {"12-12 03:15", "2026-12-12"}
    assert thread_time.get_attribute("datetime") == "2026-12-12T03:15:22Z"
    assert thread_time.get_attribute("title") == "2026-12-12 03:15:22 UTC"

    thread_btn.click()
    wait.until(lambda d: "Day two QSY worked cleanly" in d.find_element(By.ID, "chat-messages-feed").text)

    day_dividers = driver.find_elements(By.CSS_SELECTOR, "#chat-messages-feed .chat-date-divider")
    assert [el.get_attribute("data-utc-date") for el in day_dividers] == [
        "2026-12-09",
        "2026-12-10",
        "2026-12-12",
    ]
    assert "Wed · 2026-12-09 UTC" in day_dividers[0].text
    assert "Thu · 2026-12-10 UTC" in day_dividers[1].text
    assert "Sat · 2026-12-12 UTC" in day_dividers[2].text

    feed_text = driver.find_element(By.ID, "chat-messages-feed").text
    assert "2026-12-09 22:40:50 UTC" in feed_text
    assert "2026-12-09 22:41:46 UTC" in feed_text
    assert "2026-12-10 18:44:34 UTC" in feed_text
    assert "2026-12-10 18:49:01 UTC" in feed_text
    assert "2026-12-10 18:54:50 UTC" in feed_text
    assert "2026-12-12 03:15:22 UTC" in feed_text

    # Classic View preserves date headers and full timestamps
    driver.find_element(By.ID, "btn-chat-classic").click()
    classic_text = driver.find_element(By.ID, "chat-messages-classic").text
    assert "=== Wed · 2026-12-09 UTC" in classic_text
    assert "=== Thu · 2026-12-10 UTC" in classic_text
    assert "=== Sat · 2026-12-12 UTC" in classic_text
    assert "[2026-12-10 18:54:50] <KD6HWZ> Day two QSY worked cleanly" in classic_text
    driver.find_element(By.ID, "btn-chat-classic").click()

    # Right sidebar Heard Beacons & Live Broadcasts include full YYYY-MM-DD HH:MM:SS dates
    heard_time = driver.find_element(By.CSS_SELECTOR, "#heard-list .feed-item-time time")
    assert len(heard_time.text.strip()) == 19 and "-" in heard_time.text
    bcast_time = driver.find_element(By.CSS_SELECTOR, "#broadcast-list .feed-item-time time")
    assert len(bcast_time.text.strip()) == 19 and "-" in bcast_time.text

