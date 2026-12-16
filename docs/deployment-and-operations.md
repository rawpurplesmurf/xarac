# `xarac` Setup, Deployment & Operations Guide

This guide explains everything required to set up, configure, run, and operate **`xarac`** from scratch — whether on a **standalone Linux PC / Raspberry Pi**, inside **Docker / Podman**, under **PM2** on a shack host, or on **Kubernetes**.

> [!NOTE]
> **Standalone-Friendly Architecture**: `xarac` only requires two local or networked radio daemons: **Hamlib `rigctld`** (radio CAT) and the open-source **`xara`** modem (VARA-compatible Control/Data/KISS TCP). Optional integrations — **Grid Buster / Wavelog logging**, **PSKReporter Auto-Band**, **SMTP Email Gateway**, and **AI Chat Gateway** — are all disabled or gracefully skipped when unconfigured. Even with no radio attached, `xarac` starts cleanly in **offline simulation mode** so you can explore the entire Web UI immediately.

---

## 1. Prerequisites & Radio Stack Overview

```text
Transceiver (USB CAT + USB Audio CODEC)
   ├── Hamlib rigctld (:4532) <── CAT frequency/mode/levels ── xarac (:8080 Web UI)
   └── PipeWire / PulseAudio  <── Audio + PTT (--ptt rigctld) ── xara (:8300 / :8301 / :8100)
                                                                       ▲
                                                                       │ TCP Control/Data/KISS
                                                                   xarac (:8080)
```

Before running `xarac`, prepare three pieces:

1. **Transceiver USB Connection**: Connect your transceiver's USB CAT serial port (e.g. `/dev/ttyUSB0` or `/dev/serial/by-id/...`) and USB Audio CODEC to your Linux host.
2. **Hamlib `rigctld`**: Serves transceiver CAT over TCP (default port `4532`).
3. **Open-Source `xara` Modem**: Provides VARA-compatible HF/FM modulation over three TCP sockets — **Control** (`:8300`), **Data** (`:8301`), and **KISS** (`:8100`) — and owns hardware PTT via `--ptt rigctld:...`.

---

## 2. Step 1 — Set Up Hamlib `rigctld`

Install Hamlib (`rigctld` and `rigctl`):

```bash
# Debian / Ubuntu / Raspberry Pi OS
sudo apt update && sudo apt install -y libhamlib-utils

# Find your stable USB serial device path
ls -l /dev/serial/by-id/
```

Launch `rigctld` using your radio's Hamlib model ID (`rigctld -l | grep -i <model>`):

```bash
# Example: Icom IC-7300 (model 3073, 115200 baud)
rigctld -m 3073 -r /dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_IC-7300_*-if00-port0 \
  -s 115200 -T 0.0.0.0 -t 4532

# Example: Icom IC-705 (model 3085, 115200 baud)
rigctld -m 3085 -r /dev/serial/by-id/usb-Icom_Inc._IC-705_*-if00 \
  -s 115200 -T 0.0.0.0 -t 4535

# Example: Yaesu FT-991A (model 1035, 38400 baud)
rigctld -m 1035 -r /dev/serial/by-id/usb-Silicon_Labs_CP2105_Dual_USB_to_UART_Bridge_Controller_*-if00-port0 \
  -s 38400 -T 0.0.0.0 -t 4534
```

Verify `rigctld` responds over TCP before starting `xara` or `xarac`:

```bash
rigctl -m 2 -r 127.0.0.1:4532 f m
# Expected output: current frequency in Hz, mode (e.g. PKTUSB), and passband width (e.g. 3000)
```

---

## 3. Step 2 — Set Up the `xara` Modem & Audio Calibration

Launch `xara` connected to your radio's PipeWire/PulseAudio USB Audio CODEC and configured to key PTT directly through `rigctld`:

```bash
# Example HF 2300 Hz launch (adjust audio device names and ports to match your host)
xara \
  --radio \
  --mode hf \
  --bw 2300 \
  --control-port 8300 \
  --data-port 8301 \
  --kiss-port 8100 \
  --ptt rigctld:127.0.0.1:4532 \
  --ptt-lead-ms 140
```

### Critical `xara` Setup Guardrails (Verified on Live 20 m RF)

1. **Let `xara` Own Hardware PTT (`RIGCTLD_PTT_ENABLED=false`)**:
   - Running `xara` with `--ptt rigctld:127.0.0.1:<port> --ptt-lead-ms 140` while leaving `xarac`'s `RIGCTLD_PTT_ENABLED=false` (the default) eliminates dual-PTT `T 1` / `T 0` contention on `rigctld`. Only enable `RIGCTLD_PTT_ENABLED=true` if your modem does **not** key PTT itself.
2. **Single-Client TCP Socket Rule**:
   - `xara` allows **only one** client connected to Control (`:8300`), Data (`:8301`), and KISS (`:8100`) at a time. Never run two `xarac` instances (or `xarac` + another VARA app) against the same `xara` ports simultaneously.
3. **Audio Drive & ALC Calibration (OFDM Linearity)**:
   - VARA HF uses multi-carrier OFDM waveforms that require clean linear transmit audio. Set your radio's digital RF power (`Settings → Tab 2 → Target RF Power Drive`, e.g., `0.50` = 5 W on IC-705 or 50 W on 100 W rigs) and adjust the host USB audio playback volume (`pavucontrol` / `wpctl`) while transmitting a short beacon (`[Send Beacon]`) so your transceiver's **ALC meter stays at or below 30–50%** of the ALC zone with zero clipping.
   - Ensure transceiver **Noise Blanker (`NB`)**, **Noise Reduction (`NR`)**, and **Speech Processor / Compressor** are OFF (`xarac`'s 7-step conditioner disables `NB` and `NR` automatically).
   - Ensure the transceiver uses USB-Data mode (`PKTUSB`) with a **`3000 Hz` IF filter** so 2300 Hz / 2750 Hz VARA signals are never clipped by a narrow voice/CW filter.

---

## 4. Step 3 — Install & Run `xarac` (Choose One Deployment Path)

### Option A — Standalone Linux / Raspberry Pi (Python `venv` + `systemd` or `PM2`)

1. **Clone & Install Dependencies (Python 3.11+ / 3.12 recommended)**:

   ```bash
   git clone <repo-url> ~/xarac
   cd ~/xarac
   python3 -m venv .venv
   .venv/bin/pip install --upgrade pip
   .venv/bin/pip install -r requirements.txt
   mkdir -p ~/xarac/data
   ```

2. **Test Launch Directly in Your Terminal**:

   ```bash
   XARAC_CALLSIGN="N0CALL" \
   XARAC_FULL_CALLSIGN="N0CALL" \
   XARAC_LOCATOR="FN31pr" \
   XARAC_NAME="Your Name" \
   XARAC_QTH="City, ST" \
   XARAC_RIG="IC-7300" \
   XARAC_POWER="50W" \
   XARAC_ANTENNA="Dipole" \
   XARAC_DATA_DIR="$HOME/xarac/data" \
   RIGCTLD_HOST="127.0.0.1" \
   RIGCTLD_PORT="4532" \
   RIGCTLD_PTT_ENABLED="false" \
   XARA_HOST="127.0.0.1" \
   XARA_CONTROL_PORT="8300" \
   XARA_DATA_PORT="8301" \
   XARA_KISS_PORT="8100" \
   GRID_BUSTER_LOG_ENABLED="false" \
   GRID_BUSTER_AUTO_LOG_ON_DISCONNECT="false" \
   PYTHONPATH=src .venv/bin/python -m xarac --host 0.0.0.0 --port 8080
   ```

   Open **`http://<your-host>:8080`** (or **`https://<your-host>:8080`** once Local HTTPS/TLS is enabled) in any browser!

   > [!TIP]
   > **Enabling Local HTTPS / TLS (for Browser Desktop Notifications on LAN hosts)**: Running `python -m xarac` automatically loads `tls_enabled`, `tls_certfile`, and `tls_keyfile` from SQLite (`Settings → Tab 5 → Local HTTPS / TLS Certificate`), env vars (`XARAC_TLS_ENABLED`, `XARAC_TLS_CERTFILE`, `XARAC_TLS_KEYFILE`), or CLI flags (`--ssl-certfile`, `--ssl-keyfile`). Private keys must be owner-only (`chmod 600`); leave `tls_keyfile` blank to auto-detect a sibling `.key` alongside the certificate. Leave Local HTTPS disabled when TLS terminates at a Kubernetes Ingress or reverse proxy.

3. **Run Persistently with `systemd` (Standalone Linux Service)**:

   Create `/etc/systemd/system/xarac.service`:

   ```ini
   [Unit]
   Description=XarAC Linux Amateur Radio Web Controller
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=youruser
   WorkingDirectory=/home/youruser/xarac
   Environment=XARAC_DATA_DIR=/home/youruser/xarac/data
   Environment=XARAC_CALLSIGN=N0CALL
   Environment=XARAC_LOCATOR=FN31pr
   Environment=RIGCTLD_HOST=127.0.0.1
   Environment=RIGCTLD_PORT=4532
   Environment=RIGCTLD_PTT_ENABLED=false
   Environment=XARA_HOST=127.0.0.1
   Environment=XARA_CONTROL_PORT=8300
   Environment=XARA_DATA_PORT=8301
   Environment=XARA_KISS_PORT=8100
   Environment=PYTHONPATH=/home/youruser/xarac/src
   Environment=GRID_BUSTER_LOG_ENABLED=false
   Environment=GRID_BUSTER_AUTO_LOG_ON_DISCONNECT=false
   ExecStart=/home/youruser/xarac/.venv/bin/python -m xarac --host 0.0.0.0 --port 8080
   Restart=on-failure
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```

   Enable and start:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now xarac
   journalctl -u xarac -f
   ```

4. **Or Run Persistently with `PM2` (Shack Host Example)**:

   ```bash
   PYTHONPATH=~/xarac/src pm2 start ~/xarac/.venv/bin/python \
     --name xarac-ic705 \
     --cwd ~/xarac \
     -- -m xarac --host 0.0.0.0 --port 8080
   pm2 save

   # Updating later on a shack host (check link_state == DISCONNECTED first!)
   cd ~/xarac && git pull --ff-only origin main && pm2 restart xarac-ic705 --update-env && pm2 save
   ```

---

### Option B — Docker / Podman Container (Docker Compose or PM2 Wrapper)

The repository includes a hardened non-root [`Dockerfile`](../Dockerfile) (default UID/GID **`10001:10001`**, `ENV XARAC_DATA_DIR=/data`, `CMD ["python3", "-m", "xarac"]`, and a TLS-/port-aware `python3 -m xarac.healthcheck`), [`docker-compose.yml`](../docker-compose.yml), [`.env.example`](../.env.example), and foreground PM2 wrapper scripts under [`deploy/docker/`](../deploy/docker/).

#### B1 — Quickstart with Docker Compose (Standalone & Community Evaluation)

1. **Configure `.env` and Start (Named Volume — Zero `chown` Required)**:

   ```bash
   cp .env.example .env
   # Edit .env with your callsign, grid locator, rigctld port, and xara ports
   docker compose up -d --build
   docker compose ps        # Expect status: Up ... (healthy)
   ```

   - The default named volume (`xarac_data:/data`) inherits `10001:10001` ownership automatically from the image.
   - `docker-compose.yml` uses **bridge networking by default** (`ports: 8080:8080` + `extra_hosts: host.docker.internal:host-gateway`), preserving container isolation on Linux, macOS, and Windows Docker Desktop (`RIGCTLD_HOST=host.docker.internal`, `XARA_HOST=host.docker.internal`). Single-host Linux shack deployments that need `127.0.0.1` loopback access can optionally switch to `network_mode: host` (removing `ports:`).
   - To enable **Local HTTPS / TLS** inside the container, mount your cert directory read-only at `/certs` (private key `chmod 600` and owned by `XARAC_DOCKER_USER`), set `XARAC_TLS_ENABLED=true` and `XARAC_TLS_CERTFILE=/certs/server.crt`, and configure the sibling CA (`root_ca.crt`) or self-signed cert so `xarac.healthcheck` verifies loopback HTTPS automatically.

#### B2 — Running XarAC in Docker Managed by PM2 (Shack Host Workflow)

When running `rigctld` (systemd) and `xara` (PM2) natively on a Linux shack host alongside containerized `xarac`, use [`deploy/docker/run-xarac-docker.sh`](../deploy/docker/run-xarac-docker.sh). It runs `docker run --rm` in the **foreground** (never `-d`) and traps `SIGINT`/`SIGTERM` to issue `docker stop -t 10`, preventing orphaned containers from holding `xara`'s single-consumer TCP sockets.

1. **Build Locally or Pull from Your Container Registry**:

   ```bash
   docker build -t xarac:latest .
   # Or pull from your preferred container registry (e.g. GHCR / Docker Hub):
   # docker pull ghcr.io/<owner>/xarac:latest
   ```

2. **Create a Per-Rig PM2 Wrapper (e.g. `~/.local/bin/run-xarac-ic705.sh`)**:

   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   export CONTAINER_NAME="xarac-ic705"
   export XARAC_IMAGE="xarac:latest"
   export XARAC_DATA_DIR="${HOME}/xarac/data"
   export XARAC_CERTS_DIR="${HOME}/certs"
   export DOCKER_USER="$(id -u):$(id -g)"
   export WEB_PORT="8080"
   export RIGCTLD_HOST="127.0.0.1" RIGCTLD_PORT="4532"
   export XARA_HOST="127.0.0.1" XARA_CONTROL_PORT="8300" XARA_DATA_PORT="8301" XARA_KISS_PORT="8100"
   exec "${HOME}/xarac/deploy/docker/run-xarac-docker.sh"
   ```

   Register with PM2 using a `15 s` kill timeout so `docker stop -t 10` always finishes graceful shutdown:

   ```bash
   pm2 start "${HOME}/.local/bin/run-xarac-ic705.sh" --name xarac-ic705 --kill-timeout 15000
   pm2 save
   ```

3. **Safe Updates & Rollbacks**:

   ```bash
   # Idle-checked pull + restart (refuses to restart if link_state != DISCONNECTED, PTT ON, or ALE active)
   "${HOME}/xarac/deploy/docker/update-xarac-docker.sh" \
     --name xarac-ic705 \
     --image ghcr.io/<owner>/xarac:latest \
     --port 8080 --scheme https --ca-cert "${HOME}/certs/root_ca.crt"

   # Roll back to any tagged release or commit SHA
   XARAC_IMAGE="ghcr.io/<owner>/xarac:<tag>" pm2 restart xarac-ic705 --update-env
   ```

#### B3 — Building Multi-Arch Images for External Distribution (`amd64` + `arm64`)

Because `xarac` installs pure-Python dependencies on `python:3.14-slim` with zero hardware-specific native binaries, you can publish a multi-architecture image for both x86_64 Linux PCs and Raspberry Pi 4/5 (`arm64`) using `docker buildx`:

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --build-arg APP_VERSION=1.0 \
  --build-arg VCS_REF="$(git rev-parse --short=8 HEAD)" \
  -t ghcr.io/<owner>/xarac:latest \
  -t ghcr.io/<owner>/xarac:1.0 \
  --push .
```

---

### Option C — Stateless Multi-Radio Kubernetes Deployment (MySQL + S3)

For multi-radio clusters using **MySQL / MariaDB** (per-radio table prefixes via `XARAC_MYSQL_PREFIX`, optional shared station mailbox via `XARAC_MYSQL_SHARED_VMAIL=true`) and an **S3-compatible object store** (Garage, MinIO, etc. via `XARAC_S3_*`), XarAC can run as **100% stateless, zero-PVC per-radio Deployments** while `xara` modems and `rigctld` remain on the radio host(s):

- Set `XARAC_DATA_DIR=/tmp/xarac-data` (backed by an `emptyDir` scratch volume with `readOnlyRootFilesystem: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `capabilities.drop: ["ALL"]`).
- Set `XARAC_RUNTIME_ENV_OVERRIDE=true` and `XARAC_DB_CONFIG_OVERRIDE=true` so declarative ConfigMap values (`XARA_HOST`, `RIGCTLD_HOST`, ports, `XARAC_TLS_ENABLED=false` behind Ingress TLS termination) take precedence over legacy DB rows while preserving operator preferences.
- Mount secrets as files under `/run/secrets/db/XARAC_MYSQL_PASSWORD`, `/run/secrets/s3/XARAC_S3_ACCESS_KEY_ID`, `/run/secrets/s3/XARAC_S3_SECRET_ACCESS_KEY`, and optionally `/run/secrets/map/CARTO_API_KEY` (avoiding secret env vars in pod specs).

> [!IMPORTANT]
> **Single-Replica Modem Constraint (`replicas: 0` or `1`, `Recreate`)**: Because each `xara` modem instance maintains a single stateful P2P ARQ session per radio, never scale any XarAC Deployment above `1` replica or switch to `RollingUpdate`.

---

## 5. First-Launch Verification Checklist (5 Minutes)

Once `xarac` is running, open the Web UI (`http://<host>:8080`) and verify:

1. **Open `⚙ Settings`**:
   - **Tab 1 (`Station & Profile`)**: Enter your Callsign, Grid Locator, Name, QTH, Rig, Power, and Antenna.
   - **Tab 2 (`Radio Control`)**: Verify `rigctld` host/port, `PKTUSB`, `3000 Hz`, default Calling Frequency (`14105000` for 20 m), target RF power drive, and confirm **`Send PTT via rigctld` is UNCHECKED** (when `xara --ptt rigctld:...` owns PTT).
   - **Tab 3 (`Modem`)**: Verify `xara` host and Control/Data/KISS ports (`8300`/`8301`/`8100` or your per-radio ports).
   - **Tab 5 (`Files, BBS, Privacy & Gateways`)**: Leave `Auto-Log on Disconnect` unchecked (default), disable Grid Buster if running standalone, and enable/disable BBS, VMail Parking, SMTP Email Gateway, or AI Gateway as desired.
   - Click **`[Save & Reconnect xara / rigctld]`**.
2. **Confirm Telemetry Pills**:
   - **`xara: ONLINE (.../.../...)`** (all 3 sockets connected).
   - **`rigctld: READY (...) | S: -XXdB`** and VFO showing **`14.105000 MHz | PKTUSB 3000Hz | ON CALLING FREQ (CF)`**.
   - Click **`[Init Radio]`** once to verify the 7-step conditioning sequence turns off Split/NB/NR and sets `PKTUSB 3000`.
3. **Verify RX & First Safe TX**:
   - Watch **Heard Beacons & CQs** (Right Sidebar) and the Center DataStream for live `[RF BEACON]` / `[RF CQ]` decodes on `14.105000 MHz`.
   - Click **`[Send Beacon]`** to verify a clean ~4–6 s TX burst, clean ALC/SWR, and prompt return to `PTT: RX`.
   - Pick a strong heard station and click **`[Ping]`** for an automated 10-second SNR verification.

---

## 6. Environment Variable Reference & SQLite Persistence Precedence

> [!IMPORTANT]
> **SQLite Persistence Precedence**: Environment variables set the **initial startup defaults**. Once you click **`[Save Settings]`** in the UI (or call `PUT /api/config`), those keys are saved into the `parameter` table inside `<data_dir>/xarac.db` and reloaded on future startups (taking precedence over env vars). Update saved settings via **`⚙ Settings`** or `PUT /api/config` (with `"reconnect": true` when changing host/port).

| Variable | Default | Description |
| :--- | :--- | :--- |
| `XARAC_CALLSIGN` | `N0CALL` | Base station callsign (used for VARA `MYCALL` / `CONNECT`). |
| `XARAC_FULL_CALLSIGN` | `N0CALL` | Full/compound callsign sent in `<FC:...>`. |
| `XARAC_LOCATOR` | `FN31pr` | 6-character Maidenhead grid locator. |
| `XARAC_NAME` | `Operator` | Operator name (`<NAME:...>` and `<NAME>` macro). |
| `XARAC_QTH` | `Linux Shack` | Operator QTH (`<QTH:...>` and `<QTH>` macro). |
| `XARAC_EMAIL` | `op@example.org` | Operator email (`<EM:...>` and `<EMAIL>` macro). |
| `XARAC_RIG` | `IC-7300` | Transceiver description (`RIG:` in `<INFO>`). |
| `XARAC_POWER` | `50W` | TX power description (`PWR:` in `<INFO>`). |
| `XARAC_ANTENNA` | `Dipole` | Antenna description (`ANT:` in `<INFO>`). |
| `XARAC_AGE` | *(blank)* | Optional Icebreaker operator age (`AGE:` in `<INFO>`). |
| `XARAC_PROFESSION` | `Engineering` | Optional Icebreaker profession (`PROFESSION:` in `<INFO>`). |
| `XARAC_HOBBIES` | `Amateur Radio, Linux` | Optional Icebreaker hobbies (`HOBBIES:` in `<INFO>`). |
| `XARAC_DATA_DIR` | `/tmp/xarac-data` (`/data` in container) | Directory for `xarac.db`, `files/`, `bbs/`, and `qsl/`. |
| `WEB_HOST` | `0.0.0.0` | Bind address for `python -m xarac` (`--host` override). |
| `WEB_PORT` | `8080` | Bind TCP port for `python -m xarac` (`--port` override). |
| `XARAC_TLS_ENABLED` | `false` | Enable Local HTTPS/TLS on startup in `python -m xarac` (leave `false` behind K8s Ingress). |
| `XARAC_TLS_CERTFILE` | *(blank)* | Path to local PEM certificate chain for HTTPS (`--ssl-certfile` override; configurable in Settings Tab 5). |
| `XARAC_TLS_KEYFILE` | *(blank — auto-detects sibling `.key`)* | Path to local PEM private key (`chmod 600` required; `--ssl-keyfile` override). |
| `XARA_HOST` | `127.0.0.1` | Hostname/IP of the `xara` modem. |
| `XARA_CONTROL_PORT` | `8300` | `xara` VARA Control TCP port. |
| `XARA_DATA_PORT` | `8301` | `xara` VARA Data Stream TCP port. |
| `XARA_KISS_PORT` | `8100` | `xara` AX.25 UI / KISS TCP port. |
| `RIGCTLD_HOST` | `127.0.0.1` | Hostname/IP of Hamlib `rigctld`. |
| `RIGCTLD_PORT` | `4532` | Hamlib `rigctld` TCP port. |
| `RIGCTLD_INIT_ON_STARTUP` | `true` | Run the 7-step `rigctld` conditioning sequence on startup. |
| `RIGCTLD_PTT_ENABLED` | `false` | Issue `T 1`/`T 0` via `rigctld` on `PTT ON`/`OFF` (keep `false` when `xara --ptt` owns PTT). |
| `RIGCTLD_DEFAULT_MODE` | `PKTUSB` | Preferred digital mode (`PKTUSB`, `USB`, `PKTFM`, `FM`). |
| `RIGCTLD_DEFAULT_PASSBAND_HZ` | `3000` | Transceiver IF filter width in Hz. |
| `RIGCTLD_DEFAULT_CF_HZ` | `14105000` | Startup Calling Frequency in Hz (`14.105000 MHz`). |
| `GRID_BUSTER_URL` | `http://localhost:3000` | Optional Grid Buster URL for Wavelog logging and PSKReporter corridor spots. |
| `GRID_BUSTER_RADIO_PORT` | `2238` | Optional Grid Buster radio port identifier. |
| `GRID_BUSTER_LOG_ENABLED` | `true` | Allow manual **Log QSO to Wavelog** pushes (`set false` if not using Grid Buster). |
| `GRID_BUSTER_AUTO_LOG_ON_DISCONNECT` | `false` | Auto-log on disconnect (**false by default**; even when true, skips Pings, Away, VMail/BBS-only, and zero-chat sessions). |
| `GRID_BUSTER_VERIFY_SSL` | `false` | Verify TLS certs when calling `GRID_BUSTER_URL`. |
| `EMAIL_GATEWAY_ENABLED` | `false` | Enable RF VMail Email Gateway (`<EG>` / `<RE:email>`) via SMTP. |
| `SMTP_HOST` | `localhost` | Outbound SMTP relay hostname (e.g. `mail.example.org`). |
| `SMTP_PORT` | `25` | Outbound SMTP relay port (`25` or `587` with `SMTP_USE_TLS=true`). |
| `SMTP_FROM` | *(blank — uses Station Email)* | Optional envelope `From` override. |
| `SMTP_USE_TLS` | `false` | Enable SMTP `STARTTLS`. |
| `AI_GATEWAY_ENABLED` | `false` | Enable connected RF AI Chat Gateway (`AI:` prefix / `<ACIE>`). |
| `AI_GATEWAY_URL` | `http://localhost:11434` | OpenAI-compatible LLM base URL (`/v1/chat/completions`, works with Ollama or compatible gateways). |
| `AI_MODEL_NAME` | `qwen3.5:0.8b` | Model ID requested from `AI_GATEWAY_URL`. |
| `AI_MAX_RESPONSE_CHARS` | `380` | Hard character cap on sanitized HF AI replies. |
| `AI_GATEWAY_VERIFY_SSL` | `true` | Verify TLS certs for HTTPS `AI_GATEWAY_URL`. |
| `CARTO_API_KEY` | *(blank)* | Optional CARTO raster basemap API key (`carto.com/basemaps/apikey`) appended as `?key=...` in `ui/map.js`. Configurable directly in **⚙ Settings → Tab 5 → Interactive Map (CARTO Basemaps)** (persisted in SQLite or shared across all prefixed MySQL radios via `station_parameter`), or loaded via `CARTO_API_KEY`, `CARTO_API_KEY_FILE`, or mounted Kubernetes Secret files (`/run/secrets/map/CARTO_API_KEY`, `/run/secrets/carto/CARTO_API_KEY`, `/run/secrets/db/CARTO_API_KEY`, `/run/secrets/CARTO_API_KEY`). |
| `XARAC_DB_BACKEND` | `sqlite` | Storage engine fallback (`sqlite` or `mysql`) when `<data_dir>/db_config.json` is not present (configurable live in **⚙ Settings → Tab 6**). |
| `XARAC_DB_CONFIG_OVERRIDE` | `false` | Set `true` to force `XARAC_DB_*` env vars to take precedence over `<data_dir>/db_config.json`. |
| `XARAC_MYSQL_HOST` | *(blank)* | MySQL / MariaDB hostname or IP (e.g. `db.example.org`). |
| `XARAC_MYSQL_PORT` | `3306` | MySQL / MariaDB TCP port. |
| `XARAC_MYSQL_DATABASE` | *(blank)* | Target MySQL / MariaDB database name (e.g. `xarac`). |
| `XARAC_MYSQL_PREFIX` | *(blank)* | Optional table prefix (normalized to lowercase `[a-z0-9_]+_`, e.g. `IC-705` → `ic_705_`) allowing multiple XarAC radios to share one database cleanly. |
| `XARAC_MYSQL_USER` | *(blank)* | MySQL / MariaDB username with DDL/DML privileges on `XARAC_MYSQL_DATABASE`. |
| `XARAC_MYSQL_PASSWORD` | *(blank)* | MySQL / MariaDB password (stored only in `0600` `<data_dir>/db_config.json` or env/Secret; never exposed over HTTP or saved in the SQL `parameter` table). |
| `XARAC_MYSQL_SSL` | `false` | Enable TLS/SSL when connecting to MySQL / MariaDB. |
| `XARAC_MYSQL_SHARED_VMAIL` | `true` (env/K8s) | Share unprefixed `vmail`, `vmail_folder`, `vmail_attachment`, and `vmail_delivery_job` tables across all prefixed XarAC radios in the same MySQL/MariaDB database (atomically consolidating legacy `<prefix>_vmail*` rows on startup) while keeping per-radio tables isolated. |

---

## 7. Backups & Offline QA Verification

### Database & Data Directory Backups

All station state lives under `<data_dir>` (`xarac.db` in SQLite WAL mode, `files/`, `bbs/`, and `qsl/`). Take safe online SQLite backups without stopping `xarac`:

```bash
sqlite3 /path/to/data/xarac.db ".backup '/path/to/backups/xarac-$(date -u +%Y%m%dT%H%M%SZ).db'"
```

### Automated Offline QA, Selenium & Cypress Recordings

[`run_qa.sh`](../run_qa.sh) runs completely offline against an isolated temporary `127.0.0.1` instance (zero RF transmission):

```bash
# Fast static + unit QA (Ruff, Bandit, Pytest >= 80% coverage)
./run_qa.sh

# Headless Chrome Selenium E2E suite (tests/test_ui_selenium.py)
./run_qa.sh --selenium

# Cypress E2E suite with MP4 video recordings (e2e/cypress/videos/*.mp4)
./run_qa.sh --cypress

# Full verification (Unit + Lint + Bandit + Selenium + Cypress)
./run_qa.sh --all
```

---

## 8. Operational Troubleshooting

- **`rigctld: SIMULATED (offline)` or `xara: SIMULATED (offline)`**:
  - `xarac` automatically enters offline simulation mode when either daemon is unreachable. For transient `rigctld` restarts, `xarac` reconnects automatically every 5 s while idle without pulling an active working slot back to CF. Verify host/ports in **Settings Tabs 2 & 3** and click **`[Save & Reconnect xara / rigctld]`**.
- **`rigctld: DRIFT (...)`**:
  - An external app or front-panel dial changed mode/split. Click **`[Init Radio]`** in the VFO bar to re-apply `PKTUSB 3000`, `VFOA`, and `Split OFF`.
- **Radio keys up but no TX audio / high ALC distortion**:
  - Verify `xara` is pointed at the transceiver's USB Audio CODEC playback sink, confirm the radio is in `PKTUSB` (USB-Data, not plain `USB` with mic input), and set host audio volume so ALC stays ≤ 30–50%.
- **PTT gets stuck or `rigctld` times out during TX**:
  - Confirm **`Settings → Tab 2 → Send PTT via rigctld`** is **unchecked** (`RIGCTLD_PTT_ENABLED=false`) when `xara` is launched with `--ptt rigctld:...`.
- **`CONNECT` rejected with `WRONG` on busy Calling Frequency**:
  - `xarac` automatically enforces a continuous `1.0 s` post-`BUSY OFF` LBT quiet margin and reverts `CONNECTING` → `DISCONNECTED` immediately if `xara` still replies `WRONG`. Wait for the channel to clear and retry.
- **No remote reply after QSY**:
  - `xarac` sends signed decahertz `<Q:75>` (`+750 Hz`), waits for `BUFFER 0` (`60 s` queue-aware L1 budget) + `6.0 s` continuous `PTT OFF`/RX-event silence (`15.0 s` cap) before retuning, preserves active VARA link bandwidth (no mid-link `BW` command), transmits `4 <TL>`, enforces a `1.0 s` post-retune confirmation deadband, and automatically restores the pre-QSY VFO frequency after `35 s` if no RF activity arrives on the working slot.
- **Map tiles show `API KEY REQUIRED`**:
  - Open **⚙ Settings → Tab 5 → Interactive Map (CARTO Basemaps)** (or click **`[Configure CARTO Key]`** inside the Map modal), paste your CARTO basemap API key from `https://carto.com/basemaps/apikey`, and click **`[Save Settings]`** (or set `CARTO_API_KEY` via environment variable).
- **Top-bar notification button shows `🔔 Notify: HTTPS Req`**:
  - Browsers block native Desktop Notifications on plain HTTP LAN origins (`http://<host>:8080`). Open **⚙ Settings → Tab 5 → Local HTTPS / TLS Certificate**, enter your local PEM certificate path (leaving private key blank to auto-detect the sibling `.key` with `chmod 600`), click **`Verify Certificate`**, enable Local HTTPS, restart `xarac` (`python -m xarac`), and browse to `https://<host>:8080`.
- **QSL Card / File Transfer disabled or rejected on `Slot 0`**:
  - VarAC prohibits binary file and QSL image transfers on the Calling Frequency (`Slot 0`). Click **`[QSY +1 First]`** inside the QSL modal (or let Auto-Accept QSY move you off CF); the **`Send QSL Card Over HF`** button unlocks automatically as soon as the rig tunes to a working slot.
- **Browser shows old UI behavior right after a `git pull` + PM2 restart**:
  - Perform a hard reload (`Ctrl+Shift+R` / `Cmd+Shift+R`) so the browser fetches the latest cache-busted `app.js` and `styles.css`.
