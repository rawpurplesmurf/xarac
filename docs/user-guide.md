# `xarac` Operator & User Guide

This guide explains how to use every feature in **`xarac`** through its browser-based Dark-Theme Amateur Radio Web UI (`http://<host>:8080` or `https://<host>:8080`).

For initial installation and `rigctld` + `xara` setup, see the **[Setup, Deployment & Operations Guide](deployment-and-operations.md)**. For the empirically verified over-the-air wire protocol details, see the **[Protocol Reference](protocol-reference.md)**.

---

## 1. Cockpit Layout & UI Modes

`xarac` uses a persistent multi-zone operator cockpit paired with 20 interactive tool modals, native hover tooltips, inline `?` toggletips, and a searchable **`? Help`** manual:

1. **Top Station & Navigation Bar**:
   - **Station Identity**: Displays your **Callsign** (`Call: ...`) and **Maidenhead Grid** (`Grid: ...`) — click either to open **⚙ Settings**.
   - **UI Mode Switcher (`Simple` | `Advanced` | `EmComm`)**:
     - **`Simple`**: Streamlined daily QSO cockpit hiding advanced modals (`Path Analyzer`, `Auto-Band / Scan`, `ALE`, `Canned/Gestures`), `Via Digipeater`, `ABORT`, `Hold Slot Sniffer`, `BBS Files`, `Inquire / Peek`, `HamPlay Game`, `Clear WM`, `<EC>`, and collapsing an empty `IN QUEUE` box.
     - **`Advanced`**: Full operator cockpit exposing every tool, telemetry gauge, Slot Sniffer, and both outgoing queue stages.
     - **`EmComm`**: Activates a high-visibility amber **`EMCOMM TACTICAL MODE ACTIVE`** banner, sets the `<EmComm>` flag on outbound Beacons/CQs, auto-responds to incoming `<EC>` roll-calls, promotes **`CHECK-IN REQ. (<EC>)`**, adds an **`EmComm Only`** Heard filter and **`Insert EmComm SITREP`** composer helper, and hides non-tactical `HamPlay`/`QSL` buttons.
   - **Safety, Alerts & Automatic Idle Away Toggles**:
     - **`[Away: OFF / ON (Auto)]`**: Advertises unattended mode (`<AWAY>` / `5 <AWQ>`). By default (**Auto-Away**, configurable in Settings), XarAC automatically enables `Away: ON (Auto)` after **2 minutes (`120 s`)** without UI interaction (even if the browser tab is closed) and immediately flips back to `Away: OFF` on any click or keypress in the UI. While Away, if a human peer QSYs off CF and sends P2P chat, XarAC replies once with your configured Away message while keeping VMail/BBS/Email-GW sessions quiet.
     - **`[🔊 Sound: ON/OFF]`** & **`[🔔 Notify: ON/OFF]`**: Controls offline Web Audio synthesized chimes and opt-in native browser Desktop Notifications for incoming connections, P2P chats, and VMails.
     - **`[PTT Disabled: ON/OFF]`**: Receive-only safety lockout (blocks connects, beacons, CQs, and broadcasts).
     - **`[Auto-Log: OFF/ON]`**: Instant one-click toggle for automatic Wavelog QSO logging on disconnect (**OFF by default** so VMail exchanges, Away sessions, and BBS downloads never pollute your logbook).
   - **Top Navigation Buttons**:
     - **`DataStream`** (opens the on-demand Raw Operational DataStream modal with search and TTL pruning controls), **`VMail`** (with an amber **unread badge** `#vmail-unread-badge` and `(N)` browser tab title prefix whenever unread Inbox VMails or P2P chats are waiting), **`Alerts`**, **`History`**, **`Path Analyzer`**, **`Map`**, **`Stats`**, **`Auto-Band / Scan`**, **`ALE`**, **`Canned/Gestures`**, **`? Help`**, and **`⚙ Settings`**.
2. **VFO, Band, Auto-Band, Slot & Telemetry Bar**:
   - Clickable **VFO Frequency (`MHz`)** for direct entry, **Band Selector (`160m`–`2m`)**, cyan **`Auto Band`** checkbox (defaults **OFF** for hardware/amplifier safety), **Slot Selector (`Slot -5` to `Slot +10`, `CF = Slot 0`)**, Mode/Passband badge (`PKTUSB 3000Hz`), Calling Frequency / Working Slot badge, and action buttons: **`[Init Radio]`**, **`[Return CF]`**, **`[Hold Slot Sniffer]`**, **`[QSY -]`**, and **`[QSY +]`**.
   - **Telemetry Strip**: `PTT: RX/TX`, `BUSY: NO/YES`, `STATE: DISCONNECTED/CONNECTING/CONNECTED`, `My SNR`, `His SNR`, `Speed: L1 (180 bps)`, `Auto-Band: OFF/ON`, `xara` socket pill, `rigctld` status + S-meter pill, and **`[↻ Reconnect]`**.
   - **Dynamic Status & Action Banners**:
     - **Awaiting Remote Greeting**: Calm notice (`waiting for partner's opening greeting...`) right after connecting on CF while waiting for `<AWQ>` / greeting frames.
     - **Calling Frequency Warning**: Countdown warning with **`[QSY +1 Now]`** once established on CF (automatically suppressed while any QSY move is pending, transmitting, settling, or verifying).
     - **Live QSY Progress Banner**: Calm teal progress bar showing exact live QSY stages (`Auto-QSY` / `QSY Pending` → transmitting `<QSYR>`/`<Q:N>` → settling → retuned & verifying link) with **`[Cancel]`** whenever abortable, mirrored as clean inline status cards in the P2P chat feed.
     - **Manual Incoming QSY Invitation**: When **Auto-Accept Incoming QSY & Auto-Move on `<AWQ>`** is disabled in **⚙ Settings → Tab 1**, displays **`[Accept QSY (<QSYR>)]`** and **`[Decline (<QSYJ>)]`** buttons with immediate click feedback and zero poll-flicker.
     - **CQ Slot Wait Countdown**: Shows remaining wait seconds on the CQ working slot with **`[Return CF Now]`**.
3. **Left Sidebar — Session Control & Connected QSO Tools**:
   - Target Callsign, optional Via Digipeater, **`[CONNECT]`**, **`[DISC]`**, **`[ABORT]`**, **`[PING (-T)]`**, and Bandwidth (`500 Hz`, `2300 Hz`, `2750 Hz`).
   - QSO Tools: **`[Send File]`**, **`[Image Shrinker]`**, **`[BBS Files]`**, **`[Inquire / Peek]`**, **`[HamPlay Game]`**, **`[QSL Card]`**, **`[Clear WM]`**, and **`[Log QSO]`**.
4. **Center Console — Dedicated Station P2P Chat & Communications Workspace**:
   - **Live QSO Banner**: Pins a high-visibility emerald status bar above the chat whenever connected (`LIVE QSO WITH <CALL>` + frequency/slot/SNR + `QSY +1`, `I'm Here (Away OFF)`, `DISC`).
   - **Partner Strip**: Displays active/selected partner Callsign, Name, QTH, Grid, Distance & Bearing, typing indicator, **`Mark Read`** shortcut, and **`[Classic View]`** toggle.
   - **Conversations List + TX/RX Chat Feed**: Dedicated permanent `station_stream` workspace showing per-station threads (with green live dots, amber unread counts, date+time UTC indicators, and per-thread **`✕`** / header **`Delete Thread`** controls backed by a confirmation dialog that removes only the conversation thread while keeping logged QSOs, Contacts, and VMails intact) plus an **`All`** view, sticky UTC date separator dividers across multi-day conversations, full `YYYY-MM-DD HH:MM:SS UTC` timestamps on every chat bubble, QSO/QSY session divider, VMail/Email-GW card, and File/Image card, styled right-aligned TX vs. left-aligned RX chat bubbles, clickable raster image thumbnails, threaded Reply (`↩`), and Emoji Reactions (`👍`, `❤️`, `🔥`). Raw RF link/QSY/modem diagnostics live cleanly in the top-bar **`DataStream`** modal with configurable TTL.
   - **Two-Stage Outgoing Queue & Smart Composer**: Collapses compactly when idle; while connected highlights live partner status and supports IME-safe **`Enter`** to send (**`Shift+Enter`** for newline), `F1`–`F5` Canned macros, and `AI:` gateway prompts.
5. **Right Sidebar (`440px`) — Unconnected KISS, Heard Stations & Broadcasts**:
   - Quick buttons: **`[Call CQ (Slot)]`**, **`[Send Beacon]`**, **`[Broadcast]`**, and **`[Check-In (<EC>)]`**.
   - **Heard Beacons & CQs**: Timestamped UTC cards with SNR (`dB`), band/grid, capability pills (**`VMail`**, **`BBS`**, **`EmComm`**, **`Email`**, **`AI`**), and 1-click **`[Ping]`** and **`[Connect]`** buttons (automatically stripping `-9`/`-13` SSIDs).
   - **Live Broadcasts**: Real-time broadcast log with one-click **`Reply`** buttons that open `modal-broadcast` pre-addressed to the sender.

---

## 2. Automatic `rigctld` Radio Conditioning & VFO Control

Because shack transceivers are often shared across SSB, CW, FT8, JS8Call, or Winlink, `xarac` runs a **7-Step `rigctld` Conditioning Sequence** on startup, band change, and whenever you click **`[Init Radio]`**:

1. **PTT Safety (`t` → `T 0`)**: Confirms the transmitter is unkeyed before touching VFO or mode.
2. **Pre-Session Snapshot**: Saves your previous VFO, frequency, mode, passband, split state, and RF power (restorable via `POST /api/rig/restore`).
3. **VFO & Split Cleanup (`V VFOA`, `S 0 VFOA`)**: Clears any stray split offset.
4. **Digital Mode & Wide Filter (`M PKTUSB 3000`)**: Enforces USB-Data (`PKTUSB 3000`, falling back to `USB 3000` on rigs like TS-2000, or `PKTFM` on 2 m) so narrow CW/voice filters never clip VARA OFDM subcarriers.
5. **Calling Frequency (`F <CF_HZ>`)**: Tunes to the selected band's Calling Frequency (e.g., `14.105000 MHz` on 20 m).
6. **Squelch & Drive (`L SQL 0`, `L RFPOWER <p>`)**: Opens squelch and sets linear RF drive (`0.50` default).
7. **DSP Blanker Disable (`U NB 0`, `U NR 0`)**: Disables noise blanker / noise reduction that distort OFDM phases.

- **Single PTT Ownership**: `rigctld_ptt_enabled` defaults to **`false`** so `xara` (`--ptt rigctld:...`) exclusively keys the radio with no dual-PTT contention.
- **Drift & Auto-Reconnect**: Background polling detects external dial/mode changes (`rigctld: DRIFT (...)`) and automatically reconnects every 5 s if `rigctld` restarts without pulling an active working slot back to CF.

---

## 3. Making Contacts: Beacons, CQs, Pings, P2P Chat & Safe QSY

### 3.1 Unconnected Beacons, CQs & Broadcasts (KISS `:8100`)

- **Send Beacon**: Click **`[Send Beacon]`** to transmit a 20-byte `0x02` compact beacon advertising your callsign, 6-char grid, and enabled service flags (`VMail`, `BBS`, `Email`, `EmComm`, `AI`). Periodic beacons run automatically at `beacon_interval_min` (15 min default) whenever idle.
- **Call CQ with Auto-Slot QSY**: Click **`[Call CQ (Slot)]`**, pick CQ Type (`Standard CQ`, `CQ EMCOMM`, `CQ CONTEST`, `CQ PLAY`), Bandwidth (`500 Hz` / `2300 Hz`), and target Slot (e.g., `Slot +1`), then transmit. `xarac` sends the CQ on the Calling Frequency (`Slot 0`), automatically retunes to your chosen working slot, and starts the 90-second CQ Wait Countdown banner.
- **Send & Reply to Broadcasts**: Click **`[Broadcast]`** (or click **`↩ Bcast` / `Reply`** on any received broadcast in the DataStream or Right Sidebar) to send an unconnected `0x01` AX.25 UI message to `ALL` or a specific callsign.

### 3.2 Automated VARA Pings (`-T`)

- Click **`[Ping]`** on any station card in **Heard Beacons & CQs** (or enter a callsign in the Left Sidebar and click **`[PING (-T)]`**).
- `xarac` waits for a clear channel (Listen-Before-Transmit: `BUSY OFF` + `1.0 s` continuous settle), connects to `<CALL>-T`, waits for the remote station's `<R±XX>` SNR report (responder-first turn order), sends one reciprocal SNR reply, and disconnects automatically on `BUFFER 0`. Both **`My SNR`** and **`His SNR`** appear in the telemetry bar and DataStream.

### 3.3 P2P Sessions, 2-Stage Chat Queue & Canned Macros

- Click **`[Connect]`** on a Heard station card or enter a callsign and click **`[CONNECT]`**.
- **2-Stage Outgoing Queue**:
  - **`CURRENTLY SENDING`**: Shows the frame currently inside `xara`'s `:8301` buffer. Click **`[CLR (MAB)]`** to flush the modem buffer (`CLEANTXBUFFER`) and notify your partner (`<MAB>`).
  - **`IN QUEUE (Waiting)`**: Messages typed while the previous message is still transmitting wait here. Click **`[EDIT]`** to pull the queued text back into the composer before it hits RF, or **`[CLR]`** to discard it.
- **Threaded Replies, Reactions, Typing Throttle & Binary RX Protection**:
  - Click **`↩`** on any received chat line to quote-reply; click **`👍`**, **`❤️`**, or **`🔥`** to send a live `&L` reaction; typing sends `&IT&` throttled to at most once every `15 s` and only while the TX buffer is idle so rapid keystrokes never starve real HF messages. Leaked non-UTF8/binary frames on `:8301` are dropped automatically into `DataStream` (`[MODEM RX DROPPED]`) without polluting your P2P chat feed.
  - Use the **`Insert Canned Message`** dropdown (`F1`–`F5`, customizable in **`Canned/Gestures`**) to expand any of the 20 dynamic macros (`<CALL>`, `<NAME>`, `<QTH>`, `<LOC>`, `<RIG>`, `<PWR>`, `<ANT>`, `<HCALL>`, `<HNAME>`, `<HQTH>`, `<HLOC>`, `<SNR>`, `<ICE>`, `<MYDT>`, `<UTCDT>`, `<UTCD>`, `<UTCT>`, `<FS>`, `<SND>`, `<DISC>`).
  - Connected-only actions (`Send Chat`, `React`, `QSY`, `Inquire`, `BBS`, `Send File`, `Games`) are guarded when `xara` is live and disconnected, returning a clear toast while keeping your typed text intact.
- **Graceful Disconnect**: Click **`[DISC]`** (or send Canned `F5` with `<DISC>`). On a live working slot, `xarac` sends `5 <END>` + `DISCONNECT`, holds your current frequency until `xara` completes `QRT` and reports `DISCONNECTED` (`45 s` safety fallback), and then automatically returns to Calling Frequency (`Slot 0`, `BW500`).

### 3.4 Working Slots (`±750 Hz`), QSY & Slot Sniffer

- **HF Slot Math**: Working slots (`Slot -30` .. `Slot +30`) step by `750 Hz` on HF (`2550 Hz` on satellite): `Freq(Slot n) = CF + n × 750 Hz` (e.g., 20 m `Slot +1` = `14.105750 MHz`).
- **Auto-Accept Incoming QSY & Clear-Slot `<AWQ>` Move (Enabled by Default)**:
  - Enabled via **`Auto-Accept Incoming QSY & Auto-Move on <AWQ>`** in **⚙ Settings → Tab 1** (`auto_accept_qsy = True`).
  - When a connected partner proposes a working slot (`<Q:N>` / `<QF:...>` / `<QSYF>`), `xarac` prioritizes `6 <QSYR>` on CF (deferring unsent welcome text until QSY completes/falls back), shows live progress in the cockpit banner (`waiting_tx` → `settling` → `verifying`), logs an inline `Auto-QSY` / `QSY Complete` card in the chat stream, and retunes automatically once the `6.0 s` quiet settle window completes (or follows the peer after `14.0 s` of CF silence if the peer already jumped).
  - When you connect to an **`<AWQ>` (*Away + Auto-QSY*)** station on CF, `xarac` automatically selects the lowest working slot free of recent 3-minute RF traffic (`Slot +1..+N`, then `-1..-N`), transmits `<Q:N>` directly, and moves you off CF without manual clicking. During automated VMail pickup/delivery against non-`<AWQ>` `<Q>` peers that stay on CF, `xarac` likewise proposes a clear slot after `10 s` if no QSY or `<SM>` begins, and yields immediately if you start typing, chatting, or sending files.
- **Initiating QSY Manually (`[QSY +]` / `[QSY -]` / `[QSY +1 Now]`)**:
  - `xarac` transmits signed decahertz offsets (`6 <Q:75>` = `+750 Hz`, `7 <Q:-75>` = `-750 Hz`).
  - Against **`<AWQ>` (*Away + Auto-QSY*) peers**, `xarac` sends `6 <Q:75>` directly on CF (deferring the handshake off CF), waits for `BUFFER 0` (`60 s` queue-aware L1 budget) + `6.0 s` continuous `PTT OFF`/RX-event silence (`15.0 s` cap), retunes via `rigctld` while preserving active VARA link bandwidth, sends `4 <TL>` (*Test Link*) + any deferred handshake/VMail, and confirms the peer's `6 <QSYR>` on the working slot (with a `1.0 s` post-retune confirmation deadband).
  - Against **interactive (non-`<AWQ>`) peers**, `xarac` displays `QSY Pending [Cancel]` until the partner sends `6 <QSYR>` on CF, then retunes after the `6.0 s` quiet window and sends `4 <TL>`.
  - A **`35 s` safety fallback** automatically restores the pre-QSY VFO frequency if no RF activity arrives on the new slot.
- **Slot Sniffer (`[Hold Slot Sniffer]`)**: Press and hold to listen briefly on the next slot with PTT blocked; release to snap back immediately.

---

## 4. VMail Mailbox, Relay Parking & Path Finder (`modal-vmail`)

Click **`VMail`** in the top bar to manage store-and-forward VMail:

- **Unread Indicator, Dedicated Message Reader & Shared Multi-Radio Mailbox**:
  - Incoming VMails display an amber counter badge on the **`VMail`** nav button (`#vmail-unread-badge`), prepend `(N)` to your browser tab title, highlight unread rows with a **`NEW`** pill, and pop a live WebSocket toast.
  - Click any message row, Subject, Preview, or the **`Read`** button (or **`Open VMail`** on a Station Chat card) to open the message in the full-width **Message Reader Pane** (`#vmail-reader-panel`) below the folder table — works identically for both unread and previously read VMails. Opening an unread Inbox VMail marks it read automatically, and you can toggle **`Mark Unread`** / **`Mark Read`**, step through messages with **`◀ Prev` / `Next ▶`**, inspect both receipt and original compose timestamps on delayed VMails, or click **`Reply`** directly from the reader.
  - On multi-radio MySQL/MariaDB deployments with **Share VMail Mailbox Across All Radios** enabled (`XARAC_MYSQL_SHARED_VMAIL=true`, configurable in **⚙ Settings → Tab 6**), all radios for your callsign share one unified `Inbox`/`Sent`/`Outbox`/`Parking`/`Drafts` mailbox while keeping radio-specific logs (`qso`, `parameter`, `station_stream`, `datastream`) isolated per radio.
- **5 Folders**: `Inbox`, `Outbox`, `Sent`, `Parking` (messages parked on your station for third parties), and `Drafts`.
- **Composing, Editing & Replying**:
  - Load an ICS/ARRL/IARU template or write a subject/body, set `To Callsign` (optional when sending to an Email Gateway), optional `Via Relay / Email Gateway` (with an autocomplete dropdown of recently heard `<S:V>`/`<S:E>` stations), or `Recipient Email` (for Email Gateway delivery — no destination callsign required), and click **`[Queue in Outbox]`** or **`[Save to Drafts]`**.
  - Click **`Reply`** on any Inbox message to pre-fill `To` and `Re: <subject>` and jump straight to the body field.
  - Click **`Edit`** on any `Outbox` or `Drafts` row to modify it in place, or **`Move to Outbox`** on a Draft to arm it for delivery.
- **One-Click Delivery, Email Gateway Routing & Automatic `<AWQ>` QSY**:
  - Every `Outbox` and `Parking` row includes a compact **`Connect`** button directly underneath the target/relay callsign (or **`Connect <TopEmailGW> (<SNR>)`** for callsign-free Email Gateway messages, prioritizing recent same-band gateways by latest beacon SNR, and switching to **`Push Now`** when already connected to a matching station or `<S:E>` Email Gateway).
  - When connecting to an `<AWQ>` peer on CF with waiting Outbox VMails (including callsign-free Email Gateway messages when connecting to a `<S:E>` Email Gateway), `xarac` automatically proposes `QSY Slot +1` (`6 <Q:75>`), moves off CF cleanly, sends `<SM><SBJ:...><MSG:...>` (or `<SM><EG><TO:email>[<RE:reply_to>][<RA>]<SBJ:...><MSG:...>` for Email Gateways) right after `4 <TL>`, waits for `5 <SMR>` / `4 <ER>`, and moves the message from `Outbox` → `Sent` (or removes delivered `Parking` copies) with a live toast notification.
- **Hands-Off Two-Way VMail Automation (`#vmail-auto-banner` & Settings → Tab 5)**:
  - **Outbound 4-Stage Auto-Delivery (`Auto-Deliver: ON`)**: Queuing an Outbox VMail without a pinned `Via Relay` automatically (1) tries a direct `CONNECT` on the best **Allowed Band**, (2) on failure gathers & persists RF Path Finder (`^<TARGET>`) and Grid Buster PSKReporter hearing reports, (3) parks on the best Allowed Band for `2 hours` (configurable, optionally following fresh PSKReporter spots across Allowed Bands) and immediately delivers if `<TARGET>` beacons/CQs on RF, and (4) after the watch expires scores every `<S:V>` station across both hops (your RX SNR & 24h beacon uptime + RF Path Finder + PSKReporter + Grid Buster VOACAP skywave/skip-zone prediction) and automatically parks on relay #1 (falling back to #2/#3 on failure or `<SMJ>`/`<SMFP>`). Explicitly setting `Via Relay` skips straight to parking on that relay, and callsign-free Email Gateway VMails auto-deliver via the strongest recent `<S:E>` gateway.
  - **Inbound Auto-Pickup (`Auto-Pickup (<SMP>): ON`)**: Whenever a relay sends an `<SMP>` or `<SMU>` notification addressed to your callsign, `xarac` automatically connects when idle, auto-QSYs off CF if `<AWQ>`, collects all waiting VMail(s) into `Inbox` (`5 <SMR>`), and disconnects cleanly back to Calling Frequency.
  - **Respectful RF Etiquette & Best Relays Inspector**: Enforces a minimum `60 s` gap between unattended TX attempts, an `8/hr` rolling hourly automated TX cap, a `30 min` per-target Path Finder cooldown, progressive direct-retry backoff (`5 m` → `15 m`), per-relay pickup backoff (`15 min`), LBT quiet checks, `auto_band_allowed` whitelisting, and active-QSO yielding. Click **`Best Relays`** on any Outbox row to inspect two-hop scores or **`Park Now`** / **`Stop Auto`** at any time.
- **Relay Notifications (`<SMP>` / `<SMU>`)**: Whenever you decode a beacon from a callsign that has waiting Outbox/Parked mail on your station (unless `xarac` is immediately connecting directly to deliver it), `xarac` automatically sends a 20-minute throttled `<SMP>` KISS notification telling them mail is waiting, and displays incoming over-the-air `<VM>` relay notifications at the bottom of `modal-vmail`.

---

## 5. File Transfers, Image Shrinker & Sandboxed BBS

- **Send File (`modal-files`)**: Move off the Calling Frequency (`Slot != 0`), pick a file, and click **`[Start File Transfer]`**. Files transfer using pipe-delimited `<SF:<name>.VarAC_gzip|<size>|<md5>>` + Base64 `<SFB>` chunks + MD5 verification (`<SFOK>`/`<SFFA>`), with live toast notifications for `<SFRD>` accept, `<SFOK>` delivery, and `<SFAB>`/`<SFFA>` aborts. Incoming files above `incoming_file_size_limit` (`50 KB` default) trigger the **Incoming File Size Gate** popup. Both sent and received raster images (`.jpg`, `.png`, `.gif`, `.webp`) render as clickable inline thumbnails right in your P2P chat thread with direct Download links.
- **Image Shrinker (`modal-shrinker`)**: Pick any image, adjust max width/height and JPEG quality, click **`[Preview Size & TX Duration]`** to genuinely resize and compress via browser `<canvas>` with a live preview, byte savings, and estimated HF TX time at your current VARA speed, then send inline off-CF.
- **Sandboxed BBS (`modal-bbs`)**:
  - **Local BBS Hosting (`/data/bbs/`)**: Drag-and-drop or upload files (up to 5 MB each), inspect estimated HF TX time at `365 bps`, download or delete local files, and toggle **`BBS: ENABLED / DISABLED`**.
  - **Remote BBS Browsing**: While connected (off-CF recommended), click **`[Query Remote BBS (<BLR>)]`** to fetch the partner's catalog and click **`[Download (<BG:>)]`** next to any file to pull it directly over RF.

---

## 6. Remote Inquire / Peeking, Alerts, History, Analytics & QSL Cards

- **Remote Inquire / Peeking (`modal-inquire`)**: While connected, run any of the 12 remote inquiry queries in one click: SNR Report (`<SR>`), Services (`<SQ>`), Verbose SNR 1-min Exchange (`<VSI>`/`<VSS>`), Station Info (`<INFO>`), Grid Locator (`<LOCR>`), GPS (`<GPSR>`), Version (`<VER>`), Last Heard All (`<LHR>`), Last Heard Callsign (`<LHC:CALL>`), Frequency Schedule (`<FSR>`), Parked VMail Delivery Status (`<VRP>`), EmComm Last Connections (`<LCR>`), and Email Gateway Format (`<EGA>`).
- **Alert Center (`modal-alerts`)**: Monitors incoming Beacons, CQs, Broadcasts, and Chat against your watched `@tags` / callsigns (`@EMCOMM`, `@ARES`, `@NET`, etc.) with `Incoming` and `Archived` views.
- **5-Tab Callsign History Dossier & Contact Editor (`modal-history`)**: Click any callsign anywhere in the UI (or search in `History`) to view its `Contact Record` (editable Name, QTH, Grid, Rig, Callsign Tag, Notes, Favorite, Block), `QSOs`, `Beacons`, `CQs`, `Broadcasts`, and `Chat Transcript`.
- **Propagation Path Analyzer & Live RF Path Finder (`modal-path`)**: Broadcast `0x01` `^<TARGET>` Path Finder queries and view live relay replies (`~NNBH`) / direct replies (`«R±XX»`) in **Path Finder Reports Heard**, or filter by Callsign, Band, or Grid Prefix to view an hourly `00:00`–`23:00` UTC SNR & station-count heatmap.
- **Statistics (`modal-stats`) & Visual QSL Cards (`modal-qsl`)**: View band/mode/QSO/beacon KPIs, generate custom QSL cards pre-filled with your current/selected QSO partner and SNR, download locally (`.jpg` or `.svg`), or transmit directly over HF off Calling Frequency via VarAC v16 `<SF:>` as either a **Compact `480×300` JPEG** (~5–8 KB, rendered inline in Windows VarAC v16) with an adjustable quality slider or an **Ultra-Small Gzipped SVG** (~550 B).

---

## 7. Interactive Map, Auto-Band, Scheduler, Scanner, ALE & Gateways

- **Interactive Station & Propagation Map (`modal-map`)**:
  - Powered by offline-vendored **Leaflet 1.9.4** with 3 CARTO basemaps (*Dark + Labels*, *Clean Dark*, *Light Map*), Maidenhead Grid Field/Square overlay, live UTC Solar Greyline Terminator, pulsing Home QTH beacon, and antimeridian-safe spherical great-circle paths.
  - Configure your own CARTO raster basemap API key in **⚙ Settings → Tab 5 → Interactive Map (CARTO Basemaps)** (with a show/hide toggle and database persistence — automatically shared across all prefixed MySQL radios via `station_parameter`, with automatic backfill from existing radio tables and fallback to `CARTO_API_KEY` env/mounted secret files); if unset, the Map modal shows a 1-click **`[Configure CARTO Key]`** shortcut right above the map to jump directly to the field.
  - Toggleable layers for locally heard **RF Beacons & CQs**, **Logged QSOs**, and optional **PSKReporter Corridor Spots**, with click-to-Connect / Ping / Tune / History popups and a collapsible **Station Directory Table**.
- **Auto-Band, UTC Scheduler & Multi-Band Scanner (`chk-autoband` & `modal-scheduler`)**:
  - **`Auto Band`** defaults **OFF** for antenna/amplifier safety. When enabled, `xarac` scores bands using PSKReporter corridor spots + local RF decodes (or your UTC schedule fallback), strictly restricted to your checked **Allowed Bands** chips (default `20m`, `15m`, `10m`) and never switching while connected, transmitting, busy, or inside the `120 s` cooldown.
  - **Multi-Band Scanner** dwells across checked frequencies and extends dwell time automatically whenever `BUSY ON` or a decode occurs.
- **Multi-Band ALE (`modal-ale` & `#ale-banner`)**: Combines local RF history (`lookback_days` + `±2 h` UTC diurnal matching), live Grid Buster **PSKReporter** per-callsign spots & corridor scores, and **Path Finder** replies to rank your **Allowed Bands** (locked bands are displayed greyed-out and never tuned). Choose **`Smart Scan → Call`** (`20 s`/band passive beacon scan with instant lock-on before calling), **`Call Ranked Bands Directly`**, or **`Passive Beacon Watch (RX Only)`** (`60 s`/band zero-TX watch that works even with `PTT Disabled: ON`). Monitor live scan/call progress in the cockpit **`#ale-banner`** with 1-click **`Skip Band`** and **`Stop ALE`**, or launch directly from VMail Outbox rows and disconnected P2P Chat headers.
- **Logging QSOs & Wavelog Integration (`modal-logqso`)**:
  - **Auto-Log on Disconnect is OFF by default** (`Auto-Log: OFF` in the top bar, interactive checkbox in `Log QSO`, and separate Manual vs Auto-Log checkboxes in **Settings → Tab 5**).
  - Even if you turn **Auto-Log ON**, `xarac` **never** auto-logs Pings, Away sessions (local or remote), VMail-only transfers, BBS downloads, or sessions without two-way interactive chat (`tx_chats > 0` and `rx_chats > 0`).
  - To log any QSO manually, click **`[Log QSO]`**, review the pre-filled fields, and click **`[Save & Log QSO]`** (saves to SQLite and pushes ADIF 3.1.4 `DYNAMIC` / `VARA HF` to Grid Buster → Wavelog when enabled). Click **`[Download ADIF (.adi)]`** anytime to export your local logbook.
- **Optional Gateways, Local HTTPS & HamPlay (`Settings → Tab 5`, `modal-games`)**:
  - **Local HTTPS / TLS Certificate**: Configure your local PEM certificate path (`tls_certfile`), optional private key path (`tls_keyfile`, auto-detects sibling `.key` when blank), click **`Verify Certificate`**, enable **Local HTTPS / TLS on Server Startup**, and restart `xarac` (`python -m xarac`) so browsers treat your LAN host as a Secure Context and allow native Desktop Notifications.
  - **VMail Email Gateway**: Relays `<SM><EG><TO:user@domain>` (and legacy `<RE:user@domain>`) RF VMails over SMTP, replying `<ER>` on delivery success or `<EF>` on error; verify safely with **`Test Postfix SMTP`** (`EHLO` + `NOOP`).
  - **AI Chat Gateway**: Answers connected stations typing `AI: <question>` via any OpenAI-compatible LLM endpoint (e.g., Ollama / `ai-gateway`), stripping `<think>` blocks and capping replies for HF; verify with **`Test AI Gateway`**.
  - **HamPlay Mini-Games**: Play off-CF turn-based **Tic-Tac-Toe** or **Connect-4** over RF (`<P:TTT>` / `<P:C4>`).

---

## 8. 6-Tab Settings Editor, Keyboard Shortcuts & Built-In `? Help`

Click **`⚙ Settings`** to configure every runtime parameter (saved to the active database's `parameter` table):

1. **1. Station & Profile**: Callsign, Complex Callsign, Grid Locator, Name, QTH, Email, Rig, Power, Antenna, Icebreaker (Age/Profession/Hobbies), UI Mode, DataStream View, Slashed Zero (`Ø`), **Auto-Accept Incoming QSY & Auto-Move on `<AWQ>`** (ON by default), **Auto-Away** (`120 s` default), Previous Chats Preload count, `DataStream` / `Beacons & CQs` TTL retention days, Welcome Message, and Away Mode message.
2. **2. Radio Control (`rigctld`)**: Host/Port, Target VFO, Mode (`PKTUSB`/`USB`/`PKTFM`/`FM`), IF Passband (`3000 Hz`), Calling Frequency, Target RF Power (`0.05`–`1.00`), 7-step conditioning switches, and **`Send PTT (T 1 / T 0) via rigctld`** (leave unchecked when `xara` owns PTT).
3. **3. Modem (`xara` TCP)**: Host and Control/Data/KISS/Monitor ports, plus `Disable PTT` and `Ignore DCD`.
4. **4. Slots, QSY & Beacons**: HF/Sat slot steps (`750 Hz` / `2550 Hz`), CQ Slot Wait, CF QSO Warning, Allowed QSY Range, Auto-Return CF, and Beacon interval.
5. **5. Files, BBS, Privacy & Gateways**: File Size Gate, GZip compression, Station BBS, VMail Parking, Multi-Rig Cluster Mode, **VMail Email Gateway (SMTP)**, **AI Chat Gateway**, Peeking privacy flags (`<INFO>`, `<LHR>`, `<FSR>`, `<VRP>`, `<LCR>`), **Grid Buster Multi-Radio TX Interlock** (editable `Enable TX Interlock`, `Fail-Closed` vs `Fail-Open + Warning Banner`, `Lease TTL (15–300 s)`, and **`Test TX Interlock`** button, mirrored in the live `#interlock-status-pill` and `#interlock-warning-banner`), **Wavelog / Grid Buster Logging** (separate Manual vs Auto-Log checkboxes), **Interactive Map (`CARTO Basemap API Key`)**, and **Local HTTPS / TLS Certificate** (`tls_enabled`, `tls_certfile`, `tls_keyfile`, **`Verify Certificate`**).
6. **6. Database Storage**: Live active backend status card (SQLite vs MySQL/MariaDB, schema version, and per-table row counts), MySQL connection form (Hostname, Port, Database Name, optional **Table Prefix** with **`Use Radio Name`** quick-fill & live table preview such as `ic_705_qso`, Username, masked Password with Show/Hide toggle, optional TLS/SSL), **`Test MySQL Connection`** privilege & existing-table check, and verified bidirectional **`Migrate: SQLite → MySQL`** / **`Migrate: MySQL → Local SQLite`** cutover (supporting both **Migrate & Copy All Data** and **Attach Without Overwriting** modes with automatic pre-migration backups).

- Click **`[Save Settings]`** to persist immediately, or **`[Save & Reconnect xara / rigctld]`** to apply new host/port endpoints on the fly.
- **Keyboard Shortcuts**: `Enter` (IME-safe Send Chat), `Shift+Enter` (Insert Newline), `Esc` (Close active modal), `F1`–`F5` (Insert Canned Message). Click **`? Help`** in the top bar anytime for a built-in searchable reference.
