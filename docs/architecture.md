# `xarac` Architecture Guide

`xarac` is architected as an asynchronous, single-process Python 3.12+ service (`FastAPI` + `asyncio` + dual-dialect `SQLite` / `MySQL / MariaDB`) paired with a zero-build Vanilla ES2022 Web SPA (`ui/`).

---

## 1. High-Level Component Architecture

```mermaid
flowchart LR
    subgraph Browser["Operator Browser (Web SPA)"]
        UI["Dark-Theme Cockpit & Leaflet Map\n(ui/index.html + app.js + map.js)"]
    end

    subgraph Container["xarac Service (Container UID 10001 or PM2)"]
        API["FastAPI REST + /ws/events\n(src/xarac/main.py)"]
        SE["SessionEngine\n(src/xarac/session_engine.py)"]
        SR["StreamReassembler\n(src/xarac/stream_reassembler.py)"]
        PT["ProtocolTags & Macros\n(src/xarac/protocol_tags.py)"]
        KE["KISSEngine (0x00 / 0x01 / 0x02)\n(src/xarac/kiss_engine.py)"]
        VM["VMailEngine & Templates\n(src/xarac/vmail_engine.py)"]
        FT["FileTransfer & Web BBS\n(src/xarac/file_transfer.py)"]
        ALE["Auto-Band, Scheduler & ALE\n(src/xarac/scheduler_ale.py)"]
        AN["Analytics, Map Data & QSL SVG\n(src/xarac/analytics_qsl.py)"]
        INT["Integrations (Grid Buster / Postfix / ai-gateway)\n(src/xarac/integrations.py)"]
        MX["XaraModemClient\n(src/xarac/modem_xara.py)"]
        RC["RigctldClient (7-Step Conditioner)\n(src/xarac/rig_client.py)"]
        DB[("SQLite or Prefixed MySQL/MariaDB\n(25-Table Dual-Dialect Engine)")]
    end

    subgraph Shack["Linux Ham Radio Shack / Network"]
        XARA["Open-Source xara Modem\nControl :8300 | Data :8301 | KISS :8100"]
        RIG["Hamlib rigctld\nTCP :4532"]
    end

    UI <-->|"HTTPS REST + WSS /ws/events"| API
    API <--> SE
    SE --> SR
    SE --> PT
    SE --> KE
    SE --> VM
    SE --> FT
    SE --> ALE
    SE --> AN
    SE --> INT
    SE <--> DB
    SE <--> MX
    SE <--> RC
    MX <-->|"TCP :8300 / :8301 / :8100"| XARA
    RC <-->|"TCP :4532"| RIG
    XARA -.->|"--ptt rigctld:127.0.0.1:4532"| RIG
```

---

## 2. Core Engine Responsibilities

| Module | File | Responsibility |
| :--- | :--- | :--- |
| **Configuration** | [`src/xarac/config.py`](../src/xarac/config.py) | Loads environment defaults and mounted secret files (`XARAC_*`, `XARA_*`, `RIGCTLD_*`, `CARTO_API_KEY` / `CARTO_API_KEY_FILE` / `/run/secrets/*/CARTO_API_KEY`, `XARAC_TLS_*`), coerces types, and overlays persisted SQLite/MySQL `parameter` and station-wide shared `station_parameter` rows at startup (including `auto_accept_qsy = True`). |
| **Local HTTPS / TLS Loader** | [`src/xarac/tls_config.py`](../src/xarac/tls_config.py), [`src/xarac/__main__.py`](../src/xarac/__main__.py) | Resolves SQLite/MySQL/env/CLI PEM certificate & key paths (reading from whichever DB backend `/data/db_config.json` selects, with sibling `.key` auto-detection), enforces POSIX `0600`/`0400` private-key permissions, validates chains with `ssl.SSLContext(PROTOCOL_TLS_SERVER)`, and falls back cleanly to HTTP on startup error. |
| **Database Engine & Migrator** | [`src/xarac/db_config.py`](../src/xarac/db_config.py), [`src/xarac/db_schema.py`](../src/xarac/db_schema.py), [`src/xarac/db.py`](../src/xarac/db.py), [`src/xarac/db_migrator.py`](../src/xarac/db_migrator.py) | Thread-safe dual-dialect facade supporting local SQLite (`<data_dir>/xarac.db` with legacy `VarAC.db` fallback) and remote MySQL/MariaDB (`PyMySQL` with transparent reconnect, normalized per-radio table prefixes such as `ic_705_` / `ic_910_`, `GENERATED STORED` VMail unique index parity, and versioned cross-dialect `schema_version` migrations). Includes verified bidirectional SQLite ↔ MySQL migration, automatic pre-migration backups/staging, `0600` `/data/db_config.json` bootstrap persistence, and live backend hot-swapping. |
| **Stream Reassembler** | [`src/xarac/stream_reassembler.py`](../src/xarac/stream_reassembler.py) | Preserves split multi-byte UTF-8 sequences (`last_utf8_arr`) prior to buffering incomplete `<utf16_len> <payload>` frames (including multi-packet `[1]\n...` `<LHR>` tables, `<BL:...>` catalogs, and Unicode `<INFO>`/`<SM>` frames), and demultiplexes both Base64 (`93 <SFB>...`) and legacy raw binary `<SFB>` file chunks. |
| **Protocol Tags & Macros** | [`src/xarac/protocol_tags.py`](../src/xarac/protocol_tags.py) | Implements `.NET String.Length` (`<utf16_len> <payload>`) wire framing (`frame_wire_payload`, `utf16_code_unit_len`), 150+ over-the-air wire tags (including `<AWQ>`, `<VW>`, `<NAME:...>`, signed decahertz `<Q:N>`, `<TL>`, `<SM><SBJ:...><MSG:...>`, `<SMR>`, `<IE>`, `<SQ>`, `<QSYR:...>`, `<VRP:...>`), and 20 Canned Message macros. |
| **KISS Framing Engine** | [`src/xarac/kiss_engine.py`](../src/xarac/kiss_engine.py) | Encodes and decodes authentic `0x02` 20-byte compact beacons (`20`/`21` + `'A'..'P'`) & numeric-slot CQs, `0x01` 7-char Ax25Long frames (`CQF1`..`CQFU`, `^<CALL>`, `~NNBH`, `«R±XX»`, `<SMP>`, `<SMU>`, `<EC>`), and `0x00` standard AX.25 UI frames while filtering binary RF noise. |
| **`rigctld` Client** | [`src/xarac/rig_client.py`](../src/xarac/rig_client.py) | Asynchronous TCP client for `rigctld` implementing the 7-step startup radio conditioner (best-effort `U RIT 0`/`U XIT 0`/`J 0`/`Z 0` RIT/XIT clearing, Kenwood DSP `L SLOPE_LOW 50`/`L SLOPE_HIGH 3000` passband widening and effective-width drift checks, `L SQL 0` on HF SSB vs `L SQL 0.15` on VHF/UHF `FM`/`PKTFM`), readback-verified `set_frequency()` retries against transient CAT / TX→RX tail drops, pre-session snapshot/restore, external drift detection, 5 s auto-reconnect recovery (preserving working slots once initialized), `750 Hz` HF slot math, and Slot Sniffer. |
| **`xara` Modem Client** | [`src/xarac/modem_xara.py`](../src/xarac/modem_xara.py) | Asynchronous TCP client for `xara` Control, Data, and KISS sockets with HF vs VARA FM initialization (`MYCALL`, `PUBLIC ON`, `COMPRESSION TEXT`, `LISTEN ON`, `CHAT ON`, plus `CWID ON`/`BW*` on HF only), selective 5 s idle socket auto-heal (`ensure_connected`), settled full reconnect (`reconnect_all`), `1.0 s` continuous post-`BUSY OFF` LBT wait, mid-link `BW` guard, immediate `WRONG` state recovery, and graceful offline simulation fallback. |
| **File Transfer & BBS** | [`src/xarac/file_transfer.py`](../src/xarac/file_transfer.py) | Implements live-verified `<SF:<name>[.VarAC_gzip]\|<size>\|<md5>>`, Base64 `<SFB>` reassembly, bomb-protected gzip decompression, MD5 verification (`<SFOK>`/`<SFFA>`), atomic outbound file persistence in `/data/files/`, safe inline raster image serving (`.jpg/.jpeg/.png/.gif/.webp` inline vs `.svg` forced attachment + `nosniff`), Incoming File Size Gate, browser `<canvas>` JPEG Image Shrinker, and path-sanitized web-managed BBS (`<BLR>` / `<BG:>`, `\r\n` `name\|date\|size` catalogs, web upload/download/delete). |
| **VMail & Path Finder** | [`src/xarac/vmail_engine.py`](../src/xarac/vmail_engine.py), [`src/xarac/vmail_relay_planner.py`](../src/xarac/vmail_relay_planner.py), [`src/xarac/vmail_automator.py`](../src/xarac/vmail_automator.py) | Manages 5-folder VMail storage, single-frame `<SM><TME:...><TO:...><SBJ:...><MSG:...><EG>` framing & two-step `<SMR>`→`<ER>` Email Gateway tracking, persistent active & passive RF Path Finder / PSKReporter `pathfinder_report` storage, two-hop `<S:V>` relay scoring (combining `cqframe` uptime/SNR, PF/PSK proofs, and Grid Buster `POST /api/voacap/api/paths` skip-zone prediction), restart-resilient 4-stage `vmail_delivery_job` hands-off delivery with respectful RF pacing (`60 s` gap, `8/hr` cap, `30 min` PF cooldown), and inbound `<SMP>`/`<SMU>` auto-pickup. |
| **Auto-Band, Scheduler & ALE** | [`src/xarac/scheduler_ale.py`](../src/xarac/scheduler_ale.py) | Scores bands from Grid Buster PSKReporter corridor spots + local RF decodes (15m dampener, 30m anti-camping, 1.2× hysteresis), enforces `auto_band_allowed` whitelist, runs UTC fallback schedule (`<FSO:>`), Multi-Band Dwell Scanner, and Multi-Source ALE candidate ranking (local `cqframe`/`broadcast`/`qso` history with `lookback_days` & `±2h` UTC diurnal matching, live PSKReporter per-callsign spots, Path Finder replies, and corridor fallback). |
| **Analytics, Map & QSL** | [`src/xarac/analytics_qsl.py`](../src/xarac/analytics_qsl.py) | Computes Maidenhead distance/bearing, 5-tab Callsign History Dossier, 24h UTC Path Analyzer matrix, Station Statistics, composite Leaflet Map data (Home QTH + RF + QSO + PSKReporter corridor + `carto_api_key`), and Visual QSL cards (SVG generator with size/gzip metrics, bounded `os.scandir`+`heapq` listing, sandboxed downloads, and browser `<canvas>` `480×300` JPEG rasterization for VarAC v16 inline HF send). |
| **External Integrations** | [`src/xarac/integrations.py`](../src/xarac/integrations.py) | Provides local ADIF 3.1.4 export, optional bidirectional **Grid Buster Multi-Radio TX Interlock** (`GET /api/interlock/can-transmit`, `POST /api/interlock/lease`, `DELETE /api/interlock/lease/:port` with `/api/interlock/status` fallback and Fail-Open warning / Fail-Closed modes), optional Grid Buster `POST /api/qso` Wavelog logging & PSKReporter corridor + per-callsign spot polling, optional SMTP VMail Email Gateway (`smtplib`), optional OpenAI-compatible AI Chat Gateway (`qwen3.5:0.8b`), GPS NMEA `$GPGGA`/`$GPRMC` parser, and text translation hook. |
| **Session Engine** | [`src/xarac/session_engine.py`](../src/xarac/session_engine.py) | Orchestrates responder-first P2P handshakes & `-T` Pings, idle/CF/LBT-guarded periodic unconnected KISS beaconing (`_maybe_transmit_periodic_beacon()`), async Multi-Band ALE hunts (`smart` / `call_direct` / `passive_only` with instant KISS beacon lock-on, optional Path Finder probing, relay pivot, LBT failover, and Auto-Band/Scanner interlocks), 2-stage outgoing queue (`BUFFER 0` flush), `15 s`/TX-idle throttled `&IT&` typing indicators, corrupt/leaked binary RX frame filtering on `:8301`, default-on `auto_accept_qsy` + `away_auto_qsy` + prioritized `<QSYR>` / `14.0 s` early peer-jump follow-through + clear-slot `<AWQ>` & non-`<AWQ>` VMail CF auto-move (`_pick_clear_qsy_slot()`) + live `qsy_state`/`qsy_update` progress tracking, direct `<AWQ>` decahertz QSY (`6 <Q:75>`) with queue-aware `60 s` L1 buffer drain, `6.0 s` / `15.0 s` PTT+RX-event quiet window, `1.0 s` post-retune confirmation deadband, `4 <TL>` probe & `35 s` fallback, operator QSO takeover yielding automated VMail timers, graceful off-CF disconnect VFO hold (`45 s` fallback), async `_should_auto_log_qso()` Wavelog gating, outbound `<SM>` VMail auto-QSY & delivery, Inquire/Peeking, `@tag` alerts, Cluster state, and HamPlay Games. |

---

## 3. 7-Step `rigctld` Startup Radio Inspection & Conditioning Flow

```mermaid
stateDiagram-v2
    [*] --> Step1_PTTSafe: Connect rigctld TCP
    Step1_PTTSafe --> Step2_Snapshot: Query 't' -> Force 'T 0' if TX
    Step2_Snapshot --> Step3_VFOSplit: Save VFO, Freq, Mode, Passband, Split, Power
    Step3_VFOSplit --> Step4_ModePassband: Ensure 'V VFOA' & 'S 0 VFOA' (Split OFF)
    Step4_ModePassband --> Step5_CallingFreq: Set 'M PKTUSB 3000' (or USB 3000 / PKTFM)
    Step5_CallingFreq --> Step6_Levels: Tune 'F CF_HZ'
    Step6_Levels --> Step7_DSP: Set 'L SQL 0' & 'L RFPOWER power'
    Step7_DSP --> Ready: Set 'U NB 0' & 'U NR 0'
    Ready --> DriftDetected: 2s Poll detects Mode/Split drift
    DriftDetected --> Step1_PTTSafe: Pre-TX auto-fix or [Init Radio]
    Ready --> Reconnecting: EOF / Socket Timeout
    Reconnecting --> Ready: 5s Idle Auto-Reconnect (preserves active slot)
```

---

## 4. Verified Direct `<AWQ>` QSY Handover & 35-Second Fallback Flow

```mermaid
sequenceDiagram
    participant Caller as xarac (Caller)
    participant Modem as xara Modem
    participant Rig as rigctld VFO
    participant Peer as Remote Peer (AWQ)

    Peer-->>Modem: 5 <AWQ> (or combined greeting + <AWQ> on CF)
    Note over Caller: Defers 3 <Q> + de<FC:...> (+ waiting <SM> VMail) off CF
    Caller->>Modem: 6 <Q:75> (+750 Hz signed decahertz, no '+' sign)
    Modem->>Peer: RF Frame (6 <Q:75>)
    Modem-->>Caller: BUFFER 0 (queue-aware 60s per-frame L1 budget)
    Note over Caller: Holds CF for 6.0s continuous PTT OFF / RX silence (15.0s cap, ignoring xara connected BUSY ON)
    Note over Peer: Jumps to 14.105750 MHz after c50/c21 ACK and sends 6 <QSYR> on Slot +1
    Caller->>Rig: F 14105750 (preserves active BW500, NO mid-link BW command)
    Note over Caller: 1.0s post-retune confirmation deadband + 1.5s settle + arm 35s fallback timer
    Caller->>Modem: 4 <TL> (Test Link) + deferred 3 <Q> + de<FC:...> (+ waiting <SM>)
    alt Post-QSY 6 <QSYR> / SN / BITRATE / BUFFER 0 / DATA RX arrives
        Peer-->>Modem: 6 <QSYR> + de<FC:...>
        Modem-->>Caller: DATA RX / SN / BUFFER 0
        Note over Caller: Fallback timer cancelled — link confirmed on Slot +1
    else Silence for 35s while CONNECTED
        Caller->>Rig: F 14105000 (after PTT OFF) + emit qsy_fallback
    end
```

> **Interactive (non-`<AWQ>`) Peers & Graceful Disconnect**: Interactive peers exchange prioritized `6 <QSYR>` on CF before both stations run the same `6.0 s` / `15.0 s` quiet window and retune (with `14.0 s` incoming peer-jump follow-through if the caller jumps off CF early). On `[DISC]` while live-connected off CF, `xarac` sends `5 <END>` + `DISCONNECT` and holds the working slot until `xara` finishes `QRT` and emits `DISCONNECTED` (`45 s` safety fallback), then returns to CF (`BW500`).

---

## 5. SQLite / MySQL Schema & Storage Retention (`<data_dir>/xarac.db`, `schema_version 1630`)

All state persists in `xarac.db` (or legacy `VarAC.db`, or prefixed MySQL/MariaDB across 25 canonical tables) with `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000`:

- **Permanent Station Communications (`station_stream`, `vmail`, `vmail_attachment`, `qso`, `qso_snr_report`, `contact`)**: Never TTL-pruned. `station_stream` indexes two-way P2P chats, files/images, compact VMail/Email-GW references (`ref_guid`), and QSO milestones by `partner_callsign` with unread `read_status` tracking.
- **TTL-Retained Operational & RF Telemetry (`datastream`, `cqframe`, `broadcast`, `pathfinder_report`, terminal `vmail_delivery_job`)**: Raw link/QSY/modem events live strictly in `datastream` (`datastream_ttl_days`, default `14` days; viewed via the top-nav **`DataStream`** modal), RF Beacons/CQs (`cqframe`) and active/passive/PSK hearing reports (`pathfinder_report`) use `cqframe_ttl_days` (default `30` days), broadcasts live strictly in `broadcast`, and active `vmail_delivery_job` rows persist across restarts while terminal jobs prune with `datastream_ttl_days`.
- **Supporting Operational & Compatibility Tables**: `parameter`, `vmail_relay_notification`, `alert`, `band_data`, `instance`, `cluster_connected_stations`, `cqframe_type`, `datastream_entry_type`, `vmail_folder`, `alert_source`, `cluster_message_type`, `cluster_message_status`, `cluster_interconnect`, `schema_version`.
