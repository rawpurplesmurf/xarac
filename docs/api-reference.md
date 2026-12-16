# `xarac` REST API & WebSocket Reference

`xarac` exposes a JSON REST API (`/api/*`), a Kubernetes health probe (`/healthz`), and a real-time WebSocket stream (`/ws/events`) implemented in [`src/xarac/main.py`](../src/xarac/main.py).

For standalone and containerized deployment details, see the **[Setup, Deployment & Operations Guide](deployment-and-operations.md)**.

---

## 1. Health, Status, Configuration & Backend Reconnection

- **`GET /healthz`**
  - Returns `{"status": "ok", "service": "xarac", "version": "1.0"}`.
- **`GET /api/status`**
  - Returns the complete composite station snapshot:
    - `station`: `callsign`, `full_callsign`, `locator`, `name`, `qth`, `ui_mode`, `datastream_view`, `away_enabled`, `away_auto_qsy`, `auto_accept_qsy`, `auto_away_enabled`, `auto_away_timeout_sec`, `away_mode_source`, `idle_seconds`, `previous_chats_preload_count`, `datastream_ttl_days`, `cqframe_ttl_days`, `ptt_disabled`, `beacon_enabled`, `beacon_interval_min`, `last_beacon_tx_ts`, `next_beacon_in_sec`, `bbs_enabled`, `email_gateway_enabled`, `ai_gateway_enabled`, `ai_model_name`, `grid_buster_log_enabled`, `grid_buster_auto_log_on_disconnect`, `carto_api_key`, `tls_enabled`, `tls_certfile`, `tls_keyfile`, `canned_messages`, `gestures`
    - `tls`: `active`, `active_certfile`, `active_keyfile`, `error`, `configured_enabled`, `configured_certfile`, `configured_keyfile`, `restart_required`
    - `database`: `active_backend` (`"sqlite"` | `"mysql"`), `active_prefix`, `mysql_host`, `mysql_port`, `mysql_database`, `mysql_prefix`, `mysql_user`, `mysql_password_set` (never returns plaintext password), `mysql_ssl`, `sqlite_path`, `migration_in_progress`
    - `rig`: `host`, `port`, `connected`, `initialized`, `drift_detected`, `drift_reason`, `vfo`, `split_enabled`, `frequency_hz`, `band`, `calling_freq_hz`, `on_calling_freq`, `slot`, `mode`, `passband_hz`, `ptt`, `ptt_enabled`, `s_meter_db`, `rf_power`, `swr`, `sniffer_active`, `last_conditioning_changes`
    - `modem`: `host`, `control_port`, `data_port`, `kiss_port`, `control_connected`, `data_connected`, `kiss_connected`, `link_state`, `connected_callsign`, `bandwidth_hz`, `ptt`, `busy`, `tx_buffer_bytes`, `his_snr_last`, `his_snr_avg`, `speed_level`, `bitrate_bps`
    - `session`: `qso_guid`, `partner`, `partner_is_typing`, `partner_selecting_file`, `my_snr_report`, `verbose_snr_active`, `verbose_snr_pending_invite`, `pending_qsy_offer_hz`, `pending_qsy_offer_direction` (`"incoming"` | `"outgoing"` | `""`), `qsy_state` (`active`, `phase`, `direction`, `target_freq_hz`, `target_slot`, `partner`, `auto`, `can_cancel`, `message`), `awaiting_remote_greeting`, `cq_slot_wait_remaining_sec`, `cf_qso_warning_remaining_sec`
    - `queue`: `currently_sending`, `in_queue`, `tx_buffer_bytes`
    - `vmail_counts`: `inbox`, `unread_inbox`, `sent`, `outbox`, `parking`, `drafts`
    - `chat_counts`: `unread`, `unread_partners` (`[{"callsign": "...", "count": N}]`)
    - `scheduler`: `schedule_entries`, `scanner_frequencies_hz`, `scan_interval_sec`, `busy_hold_sec`, `send_beacon_on_step`, `scanner_active`, `scanner_index`, `auto_band_enabled`, `auto_band_allowed`, `auto_band_cooldown_sec`, `last_autoband_decision`, `psk`, `band_scores`, `ale_active`, `ale_target_callsign`, `ale_attempt_index`, `ale_candidates`, `ale`
    - `game`: `active`, `game_type`, `board`, `my_turn`, `status`
- **`GET /api/config`**
  - Returns all fields of `StationConfig` ([`src/xarac/config.py`](../src/xarac/config.py)).
- **`PUT /api/config`**
  - Updates any subset of `StationConfig` fields, coerces types (`bool`, `int`, `float`, `list`, `str`), validates port/power bounds (`HTTP 400` on invalid input), persists every updated key into SQLite (`xarac.db` `parameter` table), and reconnects `rigctld` / `xara` if endpoints changed or `"reconnect": true` is passed.
- **`POST /api/connections/reconnect`**
  - Disconnects and reconnects both `RigctldClient` and `XaraModemClient` and broadcasts `"backends_reconnected"` over WebSocket.
- **`GET /api/database/status`**
  - Returns active database engine diagnostics (`active_backend`, `active_prefix`, `server_version`, `schema_version`, `latest_schema_version`, `table_counts`, `total_rows`, `can_migrate`, `block_reason`, `mysql_password_set` — never returns plaintext credentials).
- **`POST /api/database/test`**
  - Body: `{"mysql_host": "db.example.org", "mysql_port": 3306, "mysql_database": "xarac", "mysql_prefix": "IC-705", "mysql_user": "xarac", "mysql_password": "...", "mysql_ssl": false, "use_saved_password": true}`.
  - Tests connectivity, verifies DDL/DML privileges with an ephemeral probe table, normalizes `mysql_prefix` (e.g. `IC-705` → `ic_705_`), and reports any existing prefixed tables and row counts.
- **`POST /api/database/migrate`**
  - Body: `{"target_backend": "mysql" | "sqlite", "mode": "migrate" | "attach", "mysql_host": "...", "mysql_port": 3306, "mysql_database": "...", "mysql_prefix": "...", "mysql_user": "...", "mysql_password": "...", "mysql_ssl": false, "use_saved_password": true}`.
  - Blocks with `HTTP 409` while a P2P session is `CONNECTED`, a file transfer is active, or an ALE hunt is running. Creates an automatic backup/staging copy, copies all 23 tables with exact ID & `LONGBLOB` preservation (in `migrate` mode), verifies per-table `COUNT(*)` parity, persists `<data_dir>/db_config.json` (`0600`), hot-swaps the active database backend live, and broadcasts `"database_updated"` over WebSocket.

---

## 2. Radio Conditioning (`rigctld`), VFO, Slots, Sniffer & QSY

- **`POST /api/rig/initialize?band=20m`**
  - Runs the **7-Step `rigctld` Startup Radio Inspection & Conditioning** state machine (`t`, `v`, `s`, `f`, `m`, `l`, `u`), optionally targeting a band (`160m`–`2m`).
- **`POST /api/rig/restore`**
  - Restores the transceiver to the pre-session snapshot captured before `xarac` conditioned the radio.
- **`POST /api/rig/vfo`**
  - Body: `{"frequency_hz": 14105000, "band": "20m", "slot": 1}` (any combination).
  - Tunes by slot, explicit frequency in Hz, or band Calling Frequency. Sets `xara` bandwidth to `BW500` when on a Calling Frequency (skipped automatically if `link_state == "CONNECTED"`).
- **`POST /api/rig/sniffer`**
  - Body: `{"active": true, "slot": 1, "target_freq_hz": null}`
  - Temporarily tunes VFO to the target slot/frequency while blocking PTT (`active: true`) and returns to the prior frequency when released (`active: false`).
- **`POST /api/qsy/request`**
  - Body: `{"direction": "up", "slot": null, "target_freq_hz": null}` (`direction`: `"up"`, `"down"`, `"freq"`, `"hz"`, `"slot"`, `"qsyu"`, `"qsyd"`, `"qsyi"`, `"qf"`, or `"legacy"`). Returns `HTTP 400` if live `xara` is disconnected.
  - Emits empirically verified Windows VarAC v16.1.0 **signed decahertz `<Q:N>` (`delta_hz // 10`, no `+` sign)** whenever `delta_hz != 0` and divisible by 10 (`+750 Hz` → `6 <Q:75>`, `-750 Hz` → `7 <Q:-75>`), falling back to `<QF:{freq}>` otherwise (with explicit diagnostic overrides). Tracks `pending_qsy_offer_direction = "outgoing"` and returns `{"pending_qsy_offer_hz", "wire", "direction", "auto_qsy", "retune_pending"}`.
  - Against `<AWQ>` peers, `xarac` waits for queue-aware `BUFFER 0` (`60 s` L1 budget) + `6.0 s` continuous `PTT OFF`/RX-event silence (`15.0 s` cap, ignoring `xara`'s persistent connected-mode `BUSY ON`) before retuning VFO, preserves active link bandwidth, sends **`4 <TL>`** (*Test Link*) + any deferred handshake/VMail after a `1.5 s` rig settle delay, enforces a `1.0 s` post-retune confirmation deadband, confirms `<QSYR>` on the working slot, and arms a `35 s` safety fallback timer. Interactive non-`<AWQ>` peers exchange `<QSYR>` on CF prior to retuning.
- **`POST /api/qsy/respond`**
  - Body: `{"accept": true}`
  - Rejects `accept: true` with **`HTTP 400`** when `pending_qsy_offer_direction == "outgoing"` (prevents self-accepting your own outgoing QSY offer with `<QSYR>`).
  - When `accept: true` with a valid incoming offer, prioritizes `<QSYR>` ahead of queued CF `3 <Q>` / welcome text, defers VFO retuning until `BUFFER 0` + `c21` `PTT OFF` + `6.0 s` continuous `PTT OFF`/RX-event quiet window (`15.0 s` cap, preserving active link bandwidth, or `14.0 s` peer-jump follow-through if the peer goes silent on CF), enforces the `1.0 s` post-retune confirmation deadband, arms the `35 s` fallback timer, and returns `{"accepted": true, "frequency_hz": ..., "wire": "<QSYR>", "retune_pending": true|false}`.
  - When `accept: false` (or cancelling an outgoing offer / declining an incoming offer), sends `<QSYJ>` (on incoming) or cancels pending retune cleanly and returns `{"accepted": false, "wire": ...}`.

---

## 3. P2P Session, Conversational Chat & Dual Outgoing Queue

> **Live Disconnected Guard (`HTTP 400`)**: Whenever `xara` Data socket is live (`data_connected == True`) and `link_state != "CONNECTED"`, all connected-only endpoints (`/api/chat/send`, `/api/chat/react`, `/api/chat/clear-watermark`, `/api/qsy/request`, `/api/inquire/send`, `/api/bbs/remote-list`, `/api/bbs/remote-get`, `/api/files/send`, `/api/games/action`, `/api/vmail/push-active`) return `HTTP 400` so no stale frames leak into future links.

- **`POST /api/session/connect`** — Body: `{"callsign": "W1AW", "via": "", "bandwidth": 2300, "is_ping": false}` (`HTTP 400` if `ptt_disabled` is enabled or if LBT channel-busy timeout expires). Waits up to `12.0 s` + continuous **`1.0 s` post-`BUSY OFF` settle** before issuing `CONNECT`, enforces `BW500` on Calling Frequency, recovers immediately if `xara` replies `WRONG`, and uses responder-first turn order (`30 s` wait + up to `10 s` active-RX grace deferral) with standalone `3 <Q>` + compact handshake (deferred off CF for `<AWQ>` peers).
- **`POST /api/session/disconnect`** — Sends `5 <END>` + `DISCONNECT`, holds the active off-CF working slot until `xara` emits `DISCONNECTED` (`45 s` safety fallback), finalizes QSO in SQLite, optionally pushes to **Grid Buster → Wavelog** only when `grid_buster_auto_log_on_disconnect` is explicitly enabled (`false` by default) and `_should_auto_log_qso()` confirms two-way non-Away interactive chat, cancels active timers, and returns to CF (`BW500`) if `auto_return_cf_on_disconnect` is enabled.
- **`POST /api/session/abort`** — Immediately sends `ABORT` and resets link state.
- **`GET /api/station/conversations`** — Returns permanent per-partner conversation threads from `station_stream` (ordered by latest activity, with unread counts, preview, and active-connection indicator).
- **`GET /api/station/messages?partner=&category=&limit=100`** — Returns chronological two-way station communications (`chat`, `file`, `image`, `vmail`, `email_gw`, `session`) for a partner or unified station timeline.
- **`POST /api/station/conversations/{callsign}/read`** & **`POST /api/station/mark-all-read`** — Marks unread incoming P2P chats/files for a partner (or all partners) as read and returns updated `chat_counts`.
- **`DELETE /api/station/conversations/{callsign}`** — Permanently deletes all `station_stream` conversation entries for a partner thread (supports callsigns, email gateway threads, and compound `CALL/P` identifiers; preserves `qso`, `contact`, and `vmail` tables), emits `station_conversation_deleted`, and returns `{"partner_callsign", "deleted", "chat_counts"}` (`HTTP 400` if blank, `HTTP 404` if not found).
- **`POST /api/station/activity`** — Body (optional): `{"source": "ui"}` — Records operator UI interaction, resets the server-side 2-minute Auto-Away idle timer, and wakes `Away: ON` back to `Away: OFF`.
- **`GET /api/chat/datastream?callsign=&limit=200&search=&entry_type=`** — Returns raw operational `datastream` entries (link, QSY, handshake, modem trace — TTL-retained, viewed in the top-nav **`DataStream`** modal) or two-way `station_stream` chats when `callsign` is provided.
- **`POST /api/datastream/prune`** — Body (optional): `{"datastream_ttl_days": 14, "cqframe_ttl_days": 30}` — Runs TTL pruning on expired raw `datastream` and `cqframe` rows (never touching `station_stream`, `vmail`, `qso`, or `contact`).
- **`POST /api/chat/send`** — Body: `{"text": "Hello <HNAME>!", "reply_on_chat_id": null}` — Expands Canned Message macros, records the message permanently in `station_stream`, and enqueues live-verified plain length-framed UTF-8 text (using `<C:id=...,re=...>` only when `reply_on_chat_id` is provided).
- **`POST /api/chat/react`** — Body: `{"chat_id": "a1b2c3d4", "reaction_id": "👍"}` — Sends `&L<chat_id>:<reaction_id>`.
- **`POST /api/chat/typing`** — Sends `&IT&` typing indicator, rate-limited to once per `15 s` and skipped when disconnected or while `tx_buffer_bytes > 0` / outgoing queue is active; returns `{"sent": true|false}`.
- **`POST /api/chat/clear-watermark`** — Sends `<CWM>` (*Clear Watermark*).
- **`POST /api/chat/queue/clear-sending`** — Flushes `xara` TX buffer (`CLEANTXBUFFER`) and transmits `<MAB>` (*Message Aborted*).
- **`POST /api/chat/queue/clear-pending`** — Clears waiting items in `in_queue`.
- **`POST /api/chat/queue/pop-edit`** — Pops the next waiting message from `in_queue` and returns `{"edited_text": "..."}` for editing in the composer.
- **`POST /api/chat/translate`** — Body: `{"text": "...", "target_lang": "en"}`.

---

## 4. File Transfer (`<SF:...>`/`<SFB>`), Image Shrinker & Sandboxed BBS

- **`POST /api/files/selecting`** — Sends `<SFI>` (*Selecting File*) indicator.
- **`POST /api/files/send`** — Body: `{"filename": "notes.txt", "content_base64": "...", "offset": 0, "is_inline_image": false}` (`HTTP 400` if on Calling Frequency).
- **`POST /api/files/respond-size-gate`** — Body: `{"accept": true}` — Responds with `<SFRD>` or `<SFAB>`.
- **`POST /api/files/abort`** — Aborts active file transfer and sends `<SFAB>`.
- **`POST /api/images/preview-shrink`** — Body: `{"filename": "photo.jpg", "content_base64": "...", "max_width": 320, "max_height": 240, "quality": 45}` — Returns original/shrunk byte counts, `reduction_pct`, base64 preview, and `estimated_tx_seconds`.
- **`POST /api/images/send-shrunk`** — Shrinks the image and initiates an inline image file transfer (`HTTP 400` if on Calling Frequency).
- **`GET /api/files/gallery`** & **`GET /api/files/download/{filename}?inline=0|1`** — Lists transfer history and safely serves sent or received files from `/data/files/` with `X-Content-Type-Options: nosniff` (`HTTP 404` if missing or path-invalid). Sets `Content-Disposition: inline` strictly when `inline=1` and the extension is a safe raster image (`.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`), forcing `attachment` for `.svg` and all other files.
- **`GET /api/bbs/local`** — Lists local `/data/bbs` files (with `estimated_tx_sec_365bps`), `bbs_enabled`, `bbs_dir`, and cached remote partner BBS catalog.
- **`POST /api/bbs/local/upload`** — Body: `{"filename": "bulletin.txt", "content_base64": "...", "overwrite": true}` — Validates filename, enforces 5 MB size cap and `os.path.commonpath` confinement inside `/data/bbs`, writes atomically, and returns file metadata.
- **`GET /api/bbs/local/download/{filename}`** — Downloads a locally hosted BBS file (`HTTP 404` if missing).
- **`DELETE /api/bbs/local/{filename}`** — Deletes a locally hosted BBS file (`HTTP 404` if missing).
- **`POST /api/bbs/remote-list`** — Sends `<BLR>` to query the connected partner's BBS catalog.
- **`POST /api/bbs/remote-get`** — Body: `{"filename": "bulletin.txt"}` — Sends `<BG:bulletin.txt>`.

---

## 5. Remote Inquire & Peeking

- **`POST /api/inquire/send`**
  - Body: `{"inquiry_type": "snr", "target_callsign": ""}`
  - Supported `inquiry_type` values: `"snr"` (`<SR>`), `"services"` (`<SQ>`), `"verbose_snr_start"` (`<VSI>`), `"verbose_snr_stop"` (`<VSS>`), `"info"` (`<INFO>`), `"locator"` (`<LOCR>`), `"gps"` (`<GPSR>`), `"version"` (`<VER>`), `"peek_lh_all"` (`<LHR>`), `"peek_lh_call"` (`<LHC:CALL>`), `"peek_schedule"` (`<FSR>`), `"peek_vmail"` (`<VRP>`), `"peek_emcomm_conns"` (`<LCR>`), `"email_gw_addr"` (`<EGA>`).
- **`POST /api/inquire/verbose-snr-respond`** — Body: `{"accept": true}` (`<VSIR>` / `<VSIJ>`).

---

## 6. Unconnected KISS (`:8100`), VMail, Path Finder, Scheduler & ALE

- **`GET /api/kiss/heard?limit=100`** — Returns recent `cqframes` (Beacons & CQs) and `broadcasts`.
- **`POST /api/kiss/cq`** — Body: `{"cq_type": "CQ", "bandwidth": 2300, "slot": 1, "auto_select_slot": true, "free_text": ""}` — Transmits CQ on CF and auto-QSYs to the listening slot with the 90 s CQ Slot Wait timer.
- **`POST /api/kiss/beacon`** — Transmits a compact `0x02` XarAC Beacon frame on `:8100`.
- **`POST /api/kiss/broadcast`** — Body: `{"to_callsign": "ALL", "via_callsign": "", "message": "..."}`.
- **`POST /api/kiss/emcomm-checkin`** — Transmits an `<EC>` EmComm Check-In frame on `:8100`.
- **`GET /api/vmail?folder_id=1`** / **`POST /api/vmail`** / **`PUT /api/vmail/{guid}`** / **`DELETE /api/vmail/{guid}`** — Folder IDs: `1`=Inbox, `2`=Sent, `3`=Outbox, `4`=Parking, `5`=Drafts. `POST /api/vmail` and `PUT /api/vmail/{guid}` accept either `to_callsign` or `recipient_email` (so Email Gateway messages do not require a destination callsign; `HTTP 400` if both are blank, email format is invalid, or message body is empty). `PUT /api/vmail/{guid}` edits Outbox/Draft VMails and supports moving Drafts to Outbox (`HTTP 400` for Inbox/Sent/Parking, `HTTP 404` if missing).
- **`POST /api/vmail/{guid}/read`** — Body (optional): `{"is_read": true}` — Marks a VMail read/unread and returns updated `vmail_counts` (`HTTP 404` if missing).
- **`POST /api/vmail/mark-all-read`** — Marks all unread Inbox VMails as read and returns `{"updated", "vmail_counts"}`.
- **`GET /api/vmail/templates`** — Loads Radiogram / IARU EmComm templates from `templates.ini`.
- **`GET /api/vmail/relay-notifications`** — Lists received `<SMP>` / `<VM>` VMail Relay Notifications.
- **`GET /api/vmail/pathfinder`** — Returns accumulated live Path Finder relay results plus recent persisted `history`.
- **`GET /api/vmail/pathfinder/history?target=&relay=&max_age_hours=168&limit=100`** — Queries persisted active RF Path Finder, passively correlated RF Path Finder, and Grid Buster PSKReporter hearing reports from `pathfinder_report`.
- **`POST /api/vmail/pathfinder`** — Body: `{"target_callsign": "K1ABC"}` — Broadcasts `^<TARGET>` Path Finder query over KISS (`:8100`).
- **`GET /api/vmail/auto-deliver/status`** — Returns hands-off VMail automation status, active/persisted `vmail_delivery_job` list, inbound `<SMP>` pickup queue, and rolling 1-hour RF TX pacing budget (`tx_budget_used_1h`, `tx_budget_max_1h`, `next_tx_allowed_in_sec`).
- **`POST /api/vmail/auto-deliver/{guid}/start`** — Body (optional): `{"watch_minutes": 120, "auto_park": true}` — Starts or restarts hands-off delivery for an Outbox VMail.
- **`POST /api/vmail/auto-deliver/{guid}/park-now`** — Body (optional): `{"relay_callsign": ""}` — Skips remaining watch time and immediately transitions to Stage 4 two-hop relay parking (or parks via an explicit relay callsign).
- **`POST /api/vmail/auto-deliver/{guid}/cancel`** — Cancels active auto-delivery for a VMail (leaving the message safely in `Outbox`).
- **`GET /api/vmail/relay-candidates/{callsign}?refresh_psk=1`** — Scores candidate `<S:V>` relays on `auto_band_allowed` combining full `cqframe` history (Hop 1 SNR/recency/24h uptime) + persisted Path Finder + PSKReporter spotters + live Grid Buster VOACAP `POST /api/voacap/api/paths` skywave/skip-zone propagation predictions.
- **`POST /api/vmail/push-active`** — Queues any waiting Outbox/Parked VMails for delivery over the active connected P2P session (`HTTP 400` if disconnected).
- **`POST /api/vmail/relay-email`** — Body: `{"guid": "...", "recipient_email": ""}` — Relays a stored VMail to Internet email via configured cluster Postfix SMTP (`EMAIL_GATEWAY_ENABLED=true`).
- **`GET /api/scheduler`** & **`PUT /api/scheduler`** — Reads/updates Auto-Band `auto_band_allowed` whitelist, `auto_band_cooldown_sec`, UTC fallback schedule entries, and Multi-Band Scanner frequencies/timers (plus live `band_scores` and `psk` summary).
- **`GET /api/psk/spots?refresh=0`** — Returns cached (or force-refreshed when `refresh=1`) Grid Buster `VARAC` PSKReporter corridor spots and per-band propagation scores.
- **`POST /api/scanner/control`** — Body: `{"active": true}` — Starts or stops the Multi-Band Scanner (strictly filtered by `auto_band_allowed`).
- **`GET /api/ale/candidates/{callsign}?lookback_days=14&refresh=0`** — Ranks candidate bands using `lookback_days` local RF history (`cqframe`, `broadcast`, `qso`) + `±2 h` UTC diurnal boost, live Grid Buster PSKReporter per-callsign spots (`/api/psk/spots`) and corridor band scores, and Path Finder replies, strictly marking each band `allowed` vs `locked` against `auto_band_allowed`.
- **`POST /api/ale/start`** — Body: `{"callsign": "KD6HWZ", "lookback_days": 14, "bandwidth": 2300, "mode": "smart|call_direct|passive_only", "listen_dwell_sec": 20, "max_bands": 4, "is_ping": false, "probe_pathfinder": false, "restore_start_freq": true}` — Starts the asynchronous multi-band ALE hunt (passive beacon scan with instant lock-on + sequential calling across allowed bands).
- **`POST /api/ale/skip`** — Immediately skips the active ALE hunt to the next allowed candidate band (`HTTP 400` if no hunt is running).
- **`POST /api/ale/stop`** — Cancels the active ALE hunt, aborts any in-flight connect attempt, and restores the starting band/frequency when configured.

---

## 7. Alerts, Callsign History, Contact Editor, Analytics, QSL, Games & Integrations

- **`GET /api/alerts?archived=0`** & **`POST /api/alerts/{guid}/archive`**
- **`GET /api/history/{callsign}`** — Returns the 5-tab Callsign History Dossier (`contact`, `qsos`, `beacons`, `cqs`, `broadcasts`, `chats`).
- **`PUT /api/contact/{callsign}`** — Updates contact record (`name`, `qth`, `locator`, `rig`, `power`, `antenna`, `email`, `age`, `profession`, `hobbies`, `callsign_tag`, `notes`, `favorite`, `is_blocked`).
- **`GET /api/qso?limit=100`** & **`POST /api/qso`** — Lists or manually logs a QSO locally in SQLite and forwards to **Grid Buster → Wavelog** (`POST {grid_buster_url}/api/qso` with `mode: "DYNAMIC"`, `submode: "VARA HF"` / `"VARA FM"`), returning `{"guid", "grid_buster_sync"}`.
- **`GET /api/qso/{guid}/snr-chart`** — Returns SENT/RCVD SNR time-series samples for a QSO.
- **`GET /api/qso/export-adif`** — Exports all non-ping logged QSOs as an ADIF 3.1.4 (`.adi`) file.
- **`GET /api/analytics/path-analyzer?callsign=&band=&locator_prefix=`** — Returns the 24-hour UTC propagation heatmap (`utc_hour`, `avg_snr`, `max_snr`, `callsign_count`, `frame_count`).
- **`GET /api/analytics/stats`** — Returns station KPI counters (`total_qsos`, `total_beacons`, `total_cqs`, `total_broadcasts`, `total_vmails`, `total_alerts`, `qsos_by_band`).
- **`POST /api/qsl/generate`** — Generates and saves a custom SVG QSL card (`/data/qsl/`), returning `filename`, `saved_path`, `svg`, `svg_size_bytes`, and `gzip_size_bytes` with normalized signed SNRs.
- **`GET /api/qsl/list?limit=30`** & **`GET /api/qsl/download/{filename}`** — Lists recently generated QSL cards (bounded `os.scandir` + `heapq` scan) and safely downloads a saved card (`Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`).
- **`GET /api/map/stations?band=`** — Returns heard RF & logged QSO stations with Maidenhead coordinates, distance (`km` / `miles`), and azimuth bearing (`°`).
- **`GET /api/map/data?band=`** — Returns composite interactive Leaflet map payload: `home` QTH coordinates, `stations` (heard RF Beacons/CQs + Logged QSOs), live `psk_spots` (Grid Buster `VARAC` corridor spots with lat/lon, SNR, distance & bearing), and `carto_api_key` for authenticated CARTO basemap tiles.
- **`GET /api/cluster/status`** & **`POST /api/cluster/query-remote`** (`<CCR>`).
- **`POST /api/games/action`** — Body: `{"action": "invite|accept|reject|move|rematch|abort", "game_type": "TTT|C4", "move": "0"}` (`HTTP 400` if inviting on Calling Frequency).
- **`POST /api/integrations/test-smtp`** — Runs a safe `EHLO + NOOP` health check against the configured Postfix SMTP relay (sends no mail).
- **`POST /api/integrations/test-ai`** — Body: `{"prompt": "..."}` — Sends a test prompt to the configured `ai-gateway` (`qwen3.5:0.8b`) and returns the sanitized HF-ready reply.
- **`GET /api/integrations/interlock?refresh=0`** — Returns live Grid Buster TX interlock state (`enabled`, `fail_closed`, `lease_ttl_sec`, `reachable`, `fail_open_warning`, `lease_held`, `blocked`, `blocking_port`, `blocking_protocol`, `reason`, `error`); pass `?refresh=1` to run a fresh clearance probe.
- **`POST /api/integrations/test-interlock`** — Runs a live diagnostic clearance check against Grid Buster (`GET /api/interlock/can-transmit`, falling back to `/api/interlock/status` on older gateways) without acquiring a TX lease. Manual TX routes (`/api/session/connect`, `/api/kiss/*`, `/api/vmail/pathfinder`) return **`HTTP 409 Conflict`** when blocked by the TX interlock.
- **`POST /api/tls/validate`** — Body: `{"tls_certfile": "/path/to/cert.crt", "tls_keyfile": ""}` — Resolves and validates a local PEM certificate and private key pair (auto-detecting a sibling `.key` when `tls_keyfile` is blank, enforcing owner-only `0600`/`0400` private key permissions on POSIX, and loading the chain with `ssl.SSLContext(PROTOCOL_TLS_SERVER)`). Returns `{"ok", "certfile", "keyfile", "auto_key", "error"}`.

---

## 8. WebSocket Event Stream (`/ws/events`)

Connecting to `/ws/events` immediately emits `{"type": "initial_status", "data": { ... }}`. Sending `{"action": "ping"}` returns `{"type": "pong"}`; sending `{"action": "ui_activity", "source": "ws"}` refreshes the server-side Auto-Away idle timer and returns `{"type": "ui_activity_ack", "data": { ... }}`.

Subsequent broadcasts emit:

```json
{
  "type": "telemetry_tick | interlock_update | modem_control | modem_wrong | session_connecting | session_connected | session_disconnected | session_connect_failed | away_changed | ping_result | ping_timeout | chat_tx | chat_rx | station_event | station_read | station_conversation_deleted | file_tx_offered | file_tx_streaming | file_tx_complete | file_tx_failed | file_rx_complete | file_size_gate | partner_away | partner_away_qsy | qsy_update | qsy_invitation | qsy_accepted | qsy_rejected | qsy_fallback | ale_update | ale_finished | vmail_received | vmail_delivered | vmail_auto_update | vmail_auto_pickup_complete | email_gateway_sent | email_gateway_error | kiss_cqframe | kiss_broadcast | kiss_relay_notify | kiss_pathfinder | kiss_emcomm | config_updated | backends_reconnected",
  "data": { ... },
  "timestamp": "2026-11-26T01:49:00Z"
}
```
