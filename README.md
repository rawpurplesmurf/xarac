# `xarac` (`v1.0`) — Linux-Native Amateur Radio Digital Web Console

`xarac` `v1.0` is a 100% Linux-native, containerized, web-based Amateur Radio digital chat, store-and-forward VMail, file transfer, BBS, Emergency Communications (EmComm), and Automatic Link Establishment (ALE) station controller with **live on-air verified over-the-air interoperability with Windows VarAC v16.1.0 stations**.

Run it standalone on any Linux shack host or Raspberry Pi (`Python 3.11+` / `systemd` / `PM2`), in **Docker / Podman**, or on **Kubernetes** — speaking directly to:

- **Open-Source `xara` Modem** over asynchronous TCP sockets (`Control :8300`, `Data :8301`, `KISS :8100`).
- **Hamlib `rigctld`** over asynchronous TCP (`:4532`) with automatic **7-Step Startup Radio Inspection & Conditioning**, external VFO/mode drift detection, 5 s auto-reconnect recovery, and exit state restoration.

All optional external integrations (**Wavelog / Grid Buster**, **PSKReporter Auto-Band**, **SMTP Email Gateway**, and **AI Chat Gateway**) are cleanly decoupled so `xarac` works standalone with nothing more than `rigctld` + `xara`.

---

## On-Air Verified VarAC v16.1.0 Interoperability Highlights

Every core protocol layer in `xarac` was validated and refined through live 20 m (`14.105000 MHz`) over-the-air testing against Windows VarAC v16.1.0 peers (`K9AHO`, `N5YYF`, `KK6QMS`, `KH7JF`, `N9HEL`, `KE4ZV`, `KD6HWZ`, `K7DPD`, `WB8SKP`, `WJ9H`, `WX5OKE`, `KL7QR`, `N3MEL`, `W0TRM`, `VO1CBL`, `CO2DC`, `K7SPY`, `N1AMD`), 6 passive Windows-to-Windows QSY captures, and 2,274 decoded beacons (see **[docs/protocol-reference.md](docs/protocol-reference.md)** for all **17** empirical discoveries, wire captures, and rationale):

- **Signed Decahertz QSY (`6 <Q:75>` = `+750 Hz`), Default-On Auto-Accept / Away Auto-QSY & Clear-Slot Move**: Uses empirically proved `10 Hz` signed decahertz offsets (no `+` sign), enables both `auto_accept_qsy = True` and `away_auto_qsy = True` by default (prioritizing `6 <QSYR>` ahead of queued CF `3 <Q>` / welcome text with `14.0 s` early peer-jump follow-through), automatically moves off Calling Frequency to a clear working slot (`_pick_clear_qsy_slot()`) when calling `<AWQ>` peers or non-`<AWQ>` `<Q>` peers during VMail pickup/delivery (yielding immediately on operator takeover), defers `de <CALL> <R±XX>` + waiting `<SM>` VMails off CF, waits for queue-aware `BUFFER 0` (`60 s` L1 budget) + `6.0 s` continuous `PTT OFF`/RX-event silence (`15.0 s` cap, immune to `xara`'s persistent connected-mode `BUSY ON`), preserves active link bandwidth, confirms continuity with **`4 <TL>`** (*Test Link*) behind a `1.0 s` post-retune confirmation deadband, exposes live `qsy_state` progress banners + inline chat QSY cards, and arms a `35 s` safety fallback.
- **VarAC v16.1.0 Single-Frame VMail & Email Gateway (`<SM><TME:...><TO:...><SBJ:...><MSG:...><EG>` → `5 <SMR>` → `4 <ER>`)**: Full RX/TX support for multiline bodies, embedded `>` characters, `<TO:>`/`<FRM:>`/`<VIA:>` parking, callsign-free and multi-recipient `<S:E>` Email Gateway delivery with trailing `<EG>` and two-step `<SMR>` → `<ER>` / `<EF>` confirmation, plus legacy `<VM:...>` RX compatibility.
- **Live-Verified BBS (`<BL:...>`) & `.VarAC_gzip` + Base64 `<SFB>` + MD5 File / Visual QSL Card Transfers**: Parses `\r\n`-delimited `filename|YYYY-MM-DD|size` catalogs and `<BL:No file>` empty sentinels, handles pipe-delimited `<SF:<name>[.VarAC_gzip]|<size>|<md5>>` offers with split-packet Base64 `<SFB>` reassembly, MD5 verification, and bomb-protected decompression, and transmits Visual QSL Cards (`480×300` browser `<canvas>` JPEG rendered inline in Windows VarAC v16, or ~550 B gzipped SVG) with live `file_tx_*` events and inline chat thumbnails.
- **Authentic `0x02` Compact Beacons (`20`/`21` + `'A'..'P'`) & `0x01` Long-Callsign AX.25 UI**: Transmits and decodes `2<scan><flag:A..P><GRID6><CALL11>` beacons (eliminating false `[EmComm]` flags), 20-byte numeric-slot CQs (`111EM95MIKK1LL  PLAY`), `0x01` Path Finder queries/replies (`^<TARGET>` → `~NNBH` / `«R±XX»`), `<SMP>`/`<SMU>` VMail relay notifications, and cross-socket `wait_for_fresh_snr()` SNR correlation.
- **Authentic Responder-First Handshake, LBT, Typing Throttle, Binary RX Guard & Clean Disconnect**: Enforces `1.0 s` continuous post-`BUSY OFF` LBT before `CONNECT`, recovers immediately from `xara` `WRONG`, transmits standalone `3 <Q>` (CF only) + compact `de <CALL> <R±XX>` (`de<FC:...>` for compound calls, no spurious `<VW>`/`<VMR>`), throttles `&IT&` typing indicators (`15 s` + TX-idle guard), drops leaked CF `0x21` binary frames on `:8301`, and holds working slots on `[DISC]` until `xara` finishes `QRT` (`DISCONNECTED`).

---

## Key Capabilities

1. **7-Step `rigctld` Radio Conditioning & Single PTT Ownership**: Enforces `T 0`, `V VFOA`, `S 0 VFOA`, `M PKTUSB 3000` (fallback `USB 3000` / `PKTFM`), Calling Frequency, `L SQL 0`, configured `L RFPOWER`, and `U NB 0` / `U NR 0`; leaves hardware PTT to `xara` (`--ptt rigctld:...`) by default (`RIGCTLD_PTT_ENABLED=false`).
2. **Dedicated Station P2P Chat, Zero-Flicker Auto-QSY, Auto-Away, Multi-Channel Alerts & Local HTTPS**: Permanent `station_stream` storage (P2P chat TX/RX, inline image thumbnails, VMail/Email-GW cards, QSO/QSY milestones) separated cleanly from TTL-retained raw `datastream` operational logs (on-demand **`DataStream`** modal) with zero cross-table RF beacon duplication; live Windows VarAC plain length-prefixed UTF-8 chat TX (`<len> <text>`); `15 s`/TX-idle throttled `&IT&` typing & leaked binary RX guard; default-on Auto-Accept QSY + live `qsy_state` progress banner; 2-minute server-side Auto-Away with click-to-wake and one-shot off-CF Away auto-reply; Web Audio chimes, browser Desktop Notifications (with configurable **Local HTTPS / TLS Certificate** in Settings → Tab 5), Live QSO Banner, unread badges, IME-safe `Enter`-to-send composer, 2-stage outgoing queue, and 20 Canned Message macros (`F1`–`F5`).
3. **Hands-Off Two-Way VMail Mailbox (`modal-vmail` & `#vmail-auto-banner`)**: 5 folders (`Inbox`, `Outbox`, `Sent`, `Parking`, `Drafts`), optional **Shared Station VMail Mailbox** across multi-radio MySQL/MariaDB deployments (`XARAC_MYSQL_SHARED_VMAIL=true`, automatically consolidating legacy `<prefix>_vmail*` tables while preserving per-radio isolation for `qso`/`parameter`/`station_stream`), 4-stage unattended Outbox auto-delivery (**direct attempt → persisted RF Path Finder + PSKReporter gathering → 2-hour Allowed-Band watch with instant delivery on target beacon → two-hop scored `<S:V>` relay parking** combining `cqframe` uptime/SNR, RF Path Finder, PSKReporter spotters, and live Grid Buster VOACAP `POST /api/voacap/api/paths` with skip-zone avoidance), callsign-free Email Gateway auto-delivery, **inbound automatic pickup on `<SMP>`/`<SMU>`**, respectful RF pacing guardrails (`60 s` min TX gap, `8/hr` automated TX cap, `30 min` PF cooldown), **Best Relays** inspector, amber unread counter badge + `(N)` tab title + full-width `#vmail-reader-panel` (`Read` button, clickable Subject/Preview/rows, `Prev`/`Next`, `Mark Unread`/`Mark Read` toggle, and direct jump from Station Chat cards), 1-click **Reply** / **Edit** / **Park Now**, and ICS/ARRL/IARU templates.
4. **File Transfers, Visual QSL Card HF Transfer, Browser `<canvas>` Image Shrinker & Sandboxed BBS**: Off-CF file transfers with live `file_tx_*` / `file_rx_complete` progress toasts, Incoming File Size Gate, Visual QSL Card generator (`modal-qsl`) with browser `<canvas>` `480×300` JPEG rasterization (VarAC v16 inline-compatible) + ~550 B gzipped SVG option + local download + HF `<SF:>` send, real browser `<canvas>` **Image Shrinker** (`modal-shrinker`), inline lazy-loaded chat image thumbnails (`nosniff` + forced attachment for `.svg`), and chroot-sandboxed BBS with drag-and-drop web upload/download/delete (`365 bps` TX estimates) and remote `<BLR>`/`<BG:>` browsing.
5. **Operator UX, Multi-Band ALE & Interactive Leaflet Map**: Searchable **`? Help`** modal, distinct **`Simple`** / **`Advanced`** / **`EmComm`** layouts, 1-click Broadcast Reply (`↩ Bcast`), 5-tab Callsign History Dossier, 24 h UTC Propagation Path Analyzer & consolidated Live RF Path Finder (`^<TARGET>`), hardware-safe **Multi-Band ALE** (combining local RF history, UTC diurnal window, Grid Buster PSKReporter callsign spots, and passive beacon scanning with instant lock-on + live `#ale-banner`), Alert Center, HamPlay Games (`Tic-Tac-Toe`, `Connect-4`), and offline-vendored **Leaflet 1.9.4 Map** with 3 authenticated CARTO basemaps (API key configurable in Settings Tab 5, automatically shared across all multi-radio MySQL instances via `station_parameter`, or loaded via `CARTO_API_KEY` env/mounted Kubernetes secret files), Maidenhead Grid, UTC Solar Greyline, and great-circle paths.
6. **Safe QSO Logging, Bidirectional TX Interlock & Optional Gateways**: **Auto-Log on Disconnect defaults OFF** (`Auto-Log: OFF` top-bar toggle + `Log QSO` modal checkbox + Settings Tab 5 split Manual/Auto toggles; even when ON, skips Pings, Away, VMail/BBS-only, and zero-chat sessions), optional **Grid Buster Multi-Radio TX Interlock** (editable in Settings Tab 5 with `Fail-Closed` / `Fail-Open + Warning Banner` behavior, configurable `15–300 s` lease TTL, live `#interlock-status-pill`, and `Test TX Interlock` check), local ADIF 3.1.4 export, optional Grid Buster → Wavelog & PSKReporter Auto-Band (`Auto Band` default OFF with strict Allowed Bands whitelist), optional SMTP Email Gateway, and optional OpenAI-compatible `AI:` Chat Gateway.

---

## Quick Start (Docker Compose, Standalone Linux, or Local Dev)

See **[Setup, Deployment & Operations Guide](docs/deployment-and-operations.md)** for full `rigctld` + `xara` + Docker Compose + PM2 Docker wrapper + `systemd` + Local HTTPS/TLS + multi-arch build + Kubernetes instructions.

### Option 1 — Docker Compose (Recommended for Standalone & Evaluation)

```bash
cp .env.example .env            # Edit XARAC_CALLSIGN, XARAC_LOCATOR, RIGCTLD_*, XARA_*
docker compose up -d --build    # Uses named volume xarac_data:/data (no chown needed)
# Open http://localhost:8080 (offline simulation mode works even with no radio attached)
```

### Option 2 — Local Python `venv`

```bash
# 1. Install dependencies (Python 3.11+)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. Launch xarac via `python -m xarac` (loads SQLite/env Local HTTPS TLS if configured;
#    runs in offline simulation mode automatically if xara/rigctld are not yet running)
XARAC_CALLSIGN="N0CALL" \
XARAC_LOCATOR="FN31pr" \
XARAC_DATA_DIR="$PWD/data" \
RIGCTLD_HOST="127.0.0.1" RIGCTLD_PORT="4532" \
XARA_HOST="127.0.0.1" XARA_CONTROL_PORT="8300" XARA_DATA_PORT="8301" XARA_KISS_PORT="8100" \
PYTHONPATH=src .venv/bin/python -m xarac --host 0.0.0.0 --port 8080

# 3. Open http://localhost:8080 (or https://... when Local TLS is enabled) and configure ⚙ Settings
```

### Offline QA, Selenium & Cypress Recordings

```bash
pip install -r requirements-dev.txt
./run_qa.sh            # Ruff lint + Bandit SAST + 56 Pytest unit tests (~93% coverage, >= 80% gate)
./run_qa.sh --selenium # 8 Headless Chrome Selenium E2E browser tests
./run_qa.sh --cypress  # 4 Cypress E2E specs + MP4 video recordings
./run_qa.sh --all      # Run every check end-to-end
```

---

## Documentation Index

- **[Over-the-Air Protocol Reference (`docs/protocol-reference.md`)](docs/protocol-reference.md)** — Detailed catalog of all **17 on-air empirical protocol discoveries** from live 20 m testing, verified `<AWQ>` QSY sequence diagram, `xara` `:8300`/`:8301` framing & wire tags, QSL/file transfers, and KISS `0x02`/`0x01`/`0x00` specifications.
- **[Operator & User Guide (`docs/user-guide.md`)](docs/user-guide.md)** — Complete feature-by-feature manual covering every cockpit control, view mode, Auto-Accept QSY & progress banners, Multi-Band ALE, VMail mailbox, BBS, Visual QSL Card HF transfer, Image Shrinker, Inquire/Peeking, Map, Auto-Band, Wavelog logging, Local HTTPS/TLS, MySQL/MariaDB storage migration, and 6-tab Settings Editor.
- **[Setup, Deployment & Operations Guide (`docs/deployment-and-operations.md`)](docs/deployment-and-operations.md)** — End-to-end setup for Hamlib `rigctld`, `xara` modem + audio/ALC tuning, standalone Python/`systemd`/`PM2`, Local HTTPS/TLS certificates, Docker/Podman, Kubernetes, environment variables, SQLite & MySQL/MariaDB storage, backups, and troubleshooting.
- **[Architecture Guide (`docs/architecture.md`)](docs/architecture.md)** — Component architecture, module responsibilities, 7-step `rigctld` state machine, verified QSY handover sequence, and dual-dialect 25-table SQLite/MySQL schema (`schema_version 1630`).
- **[REST API & WebSocket Reference (`docs/api-reference.md`)](docs/api-reference.md)** — Complete `/api/*` REST endpoints, `/healthz`, and `/ws/events` real-time event catalog.
- **[20m Live Over-the-Air & VMail Operator Test Plan (`docs/vmail-and-20m-live-test-plan.md`)](docs/vmail-and-20m-live-test-plan.md)** — 6-phase 20 m (`14.105000 MHz`) operator test walkthrough and verified live RF results log.

---

## Repository Structure

```text
xarac/
├── LICENSE                          # GNU General Public License v3.0 (GPL-3.0-or-later)
├── CHANGELOG.md                     # Release & Verification History
├── run_qa.sh                        # Unified QA Script (Ruff, Bandit, Pytest, Selenium, Cypress)
├── Dockerfile                       # Non-root (10001:10001) container build with TLS-aware healthcheck
├── .dockerignore                    # Minimal build context exclusions
├── docker-compose.yml               # Turnkey Docker Compose quickstart (named volume + read-only rootfs)
├── .env.example                     # Standalone operator environment template
├── deploy/docker/                   # Foreground PM2 Docker launcher & idle-checked update helper
├── src/xarac/                       # Python 3.11+ FastAPI + Asyncio Backend
│   ├── __main__.py                  # CLI Entrypoint (`python -m xarac`) with Local HTTPS/TLS Loader
│   ├── healthcheck.py               # Container/CLI `/healthz` Probe (HTTP + Local HTTPS + custom WEB_PORT)
│   ├── config.py                    # Environment, SQLite Parameter Persistence & Runtime Settings
│   ├── tls_config.py                # Local PEM Cert/Key Resolution, POSIX 0600 Checks & SSLContext Validation
│   ├── models.py                    # Pydantic API & WebSocket Schemas
│   ├── db_config.py                 # Storage Backend Config, Table Prefix Normalization & 0600 Bootstrap JSON
│   ├── db_schema.py                 # Dual-Dialect (SQLite & MySQL/MariaDB) 25-Table DDL & SQL Rewriter
│   ├── db.py                        # Dual-Dialect Database Facade (`schema_version 1630`, Versioned Migrations)
│   ├── db_migrator.py               # Bidirectional SQLite <-> MySQL Migrator, Backups & Row-Count Verification
│   ├── s3_store.py                  # Zero-Dependency SigV4 Garage S3 Storage (`files/`, `bbs/`, `qsl/`)
│   ├── vmail_relay_planner.py       # Two-Hop Relay Scoring (cqframe + Path Finder + PSKReporter + VOACAP)
│   ├── vmail_automator.py           # Hands-Off Outbox Delivery State Machine, RF Pacing & <SMP> Auto-Pickup
│   ├── stream_reassembler.py        # UTF-8 Multi-Packet, Length-Framed & <SFB> Binary/Base64 Reassembler
│   ├── protocol_tags.py             # 150+ Wire Tags, <len> Framer/Parser & 20 Canned Macros
│   ├── kiss_engine.py               # AX.25 UI / KISS (0x00 / 0x01 / 0x02) Frame Encoder & Decoder
│   ├── rig_client.py                # Async rigctld Client, 7-Step Conditioner & Auto-Reconnect
│   ├── modem_xara.py                # Async xara Control (:8300), Data (:8301), KISS (:8100) & SNR Sync
│   ├── file_transfer.py             # Compressed/MD5 File Transfer, Safe Inline Raster Serving & Web BBS
│   ├── vmail_engine.py              # 5-Folder VMail (<SM>/<EG>), Unread Tracking, Relay Parking & Path Finder
│   ├── scheduler_ale.py             # PSKReporter Auto-Band, UTC Scheduler, Scanner & Multi-Source ALE
│   ├── analytics_qsl.py             # Maidenhead Math, History Dossier, Path Analyzer, Map Data & QSL Cards
│   ├── integrations.py              # Grid Buster (Wavelog + PSK), SMTP Email GW, AI Chat GW & GPS
│   ├── session_engine.py            # P2P Session, Auto-QSY, ALE Hunt, Queue, Typing/Binary Guards & Gateways
│   └── main.py                      # FastAPI REST & WebSocket (/ws/events) Entrypoint
├── ui/                              # Responsive Dark-Theme Single-Page Web Application
│   ├── index.html
│   ├── styles.css
│   ├── app.js                       # Cockpit SPA, Station Chat, ALE, QSY Banner, Canvas QSL/Shrinker
│   ├── map.js                       # Interactive Leaflet Map (CARTO, Maidenhead Grid, Greyline, PSK)
│   └── vendor/leaflet/              # Vendored Leaflet 1.9.4 JS & CSS (zero external CDN dependency)
├── tests/                           # 119 Offline Pytest Unit Tests (~91% Coverage) & 9 Headless Selenium E2E
├── e2e/                             # 4 Cypress E2E Specs & Automated MP4 Video Recordings
└── docs/                            # Protocol, User, Setup/Operations, Architecture, API & Live Test Docs
```

---

## License

`xarac` is licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE](LICENSE) for the full license text.
