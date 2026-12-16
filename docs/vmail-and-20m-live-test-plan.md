# `xarac` — 20m Live Over-the-Air & VMail Operator Test Plan (`IC-705` + 100W Amplifier)

This document provides a practical, step-by-step operator test plan for testing **`xarac`** on the air on **20 meters (`14.105000 MHz`)** using an HF transceiver (e.g., an **Icom IC-705** driving an external 100W HF amplifier).

It is written specifically for an operator who is new to **`xarac`** and VARA P2P messaging, starting with **zero-connection RF checks**, progressing into **Store-and-Forward VMail (Direct Delivery, Relay Parking, Path Finder, and Peeking)**, and finishing with **Slot QSY, Conversational Chat, BBS browsing, and File Transfers**.

---

## 1. How `xarac` & VMail Work on the Air (5-Minute Operator Primer)

If you have used **JS8Call** and **Winlink**, `xarac` combines both concepts onto a single shared Calling Frequency per band:

1. **The Calling Frequency (`CF = Slot 0`, `14.105000 MHz` on 20m)**:
   - Every idle station on 20m parks on **`14.105000 MHz` (`PKTUSB 3000 Hz`)** listening in **`500 Hz` (`BW500`)** narrowband mode.
   - Periodically (typically every 15 minutes), stations transmit a short 4-second unconnected **Beacon** or **CQ** frame over KISS (`:8362`).
   - Each Beacon/CQ announces the station's callsign, 6-character Maidenhead grid locator, SNR (`dB`), and capability badges:
     - **`VMail`**: Accepts **Parked / Relayed VMail** (`<S:V>`) for third-party stations.
     - **`BBS`**: Hosts an off-grid **Bulletin Board File Server** (`<S:B>`) you can browse and download from.
     - **`Email`**: Runs an **Internet Email Gateway** (`<S:E>`).
     - **`EmComm`**: Operates in Emergency Communications mode.
     - **`AI`**: Runs an AI Chat responder (`<S:A>`).
2. **24/7 Unattended Stations Make Testing Easy**:
   - Most stations you see beaconing on `14.105 MHz` with the **`VMail`** and **`BBS`** badges leave their radios running 24/7 in **Away / Unattended Mode** as automated VMail relay and BBS nodes.
   - **You do not need a human sitting at the other keyboard to test `xarac`!** You can Ping (`-T`) them, deliver or park VMail, query Path Finder (`<PF>`), Peek their Last Heard database (`<LHR>`), and browse their BBS (`<BLR>`) completely automatically.
3. **Calling Frequency vs. Working Slots (`Slot -5` to `Slot +10`)**:
   - The Calling Frequency (`14.105000 MHz`, `Slot 0`) is reserved for **Beacons**, **CQs**, **Pings (`-T`)**, **short VMail handshakes**, and **establishing connections** in `500 Hz` mode.
   - Once two stations connect on `Slot 0`, if they want to move off the Calling Frequency for a longer chat, BBS browsing, HamPlay games, or file transfers, one station clicks **`[QSY +]`** (sending signed decahertz `6 <Q:75>` = `+750 Hz`). Against `<AWQ>` (*Away + Auto-QSY*) peers, `xarac` defers the `3 <Q>` + `de<FC:...>` handshake off CF so `6 <Q:75>` goes out directly as the very first caller frame (matching 5/5 passive captures), waits for `BUFFER 0` (`60 s` queue-aware per-frame budget) + `c21` `PTT OFF` + a **`4.2 s`** continuous `PTT OFF`/RX-event quiet window (capped at `10.0 s`, covering remote VARA HF's `2.4–3.6 s` `c50` retry cadence and catching any immediate `5 <QJO>`/`6 <QSYJ>` rejection without stalling on `xara`'s connected-mode `BUSY ON`), then retunes your IC-705 via `rigctld` to **`Slot +1` (`14.105750 MHz`, $+750\text{ Hz}$)** while preserving active link bandwidth (`500 Hz`), sends the `4 <TL>` (*Test Link*) continuity probe followed by the deferred handshake, receives the peer's `6 <QSYR>` confirmation on the working slot, and arms a 35-second safety fallback in case no activity arrives on the new slot. (Interactive non-`<AWQ>` peers still exchange `6 <QSYR>` on CF prior to retuning.)
   - When the session ends (`DISCONNECTED`), `xarac` automatically tunes your IC-705 back to `14.105000 MHz` (`Slot 0`, `BW500`).

---

## 2. Pre-Flight Hardware & Amplifier Checklist

Before transmitting for the first time, verify your station state in **`xarac`** (`http://<host>:8080`):

| Check Item | Expected Value | How to Verify / Adjust |
| :--- | :--- | :--- |
| **`xarac` Web Console** | Online at `http://<host>:8080` | `xarac` running via `python -m xarac`, Docker, `systemd`, or PM2. |
| **`rigctld` Pill** | `rigctld: READY (127.0.0.1:4532) \| S: -XXdB` | Top telemetry bar in `xarac`. If `DRIFT` or `SIMULATED`, click **`[Init Radio]`** or **`[↻ Reconnect]`**. |
| **`xara` Pill** | `xara: ONLINE (8300/8301/8100)` | Top telemetry bar in `xarac`. Ensure `xara` is configured for **`HF 2300 Hz`** (not `FM Narrow`). |
| **VFO & Mode** | `14.105000 MHz` \| `PKTUSB 3000Hz` \| `ON CALLING FREQ (CF)` | VFO bar in `xarac`. |
| **Transceiver RF Drive** | `0.50` (adjust to match transceiver/amp input spec) | Open **`⚙ Settings -> 2. Radio Control (rigctld) -> Target RF Power Drive`**. On an IC-705 (`10 W` max), `0.25` = `2.5 W`, `0.50` = `5 W`, `1.00` = `10 W`. |
| **Audio Drive / ALC** | Transceiver ALC meter $\le 30\text{--}50\%$ of red zone | Watch transceiver **ALC** and **SWR** meters during Step 1 TX. Adjust OS/PipeWire playback drive level so ALC stays clean and distortion-free. |
| **Live RX Decodes** | `[RF BEACON]` / `[RF CQ]` rows in Center Table & Right Sidebar | Confirm 20m US beacons are appearing with SNR reports (`-18 dB` to `+10 dB`). |

---

## 3. Phase-by-Phase Live 20m Test Plan (Starting with VMail)

```mermaid
flowchart LR
    P1["Phase 1\nUnconnected Beacon\n& Path Finder (&lt;PF&gt;)"] --> P2["Phase 2\n1-Click VARA Ping (-T)\nReciprocal SNR Check"]
    P2 --> P3["Phase 3\nDirect VMail Delivery\n(Outbox -> Sent)"]
    P3 --> P4["Phase 4\nVMail Relay Parking (&lt;VMP:&gt;)\n& Delivery Peeking (&lt;VRP&gt;)"]
    P4 --> P5["Phase 5\nPassive VMail Notification\n(Inbound Pickup)"]
    P5 --> P6["Phase 6\nSlot QSY (+750 Hz),\nBBS (&lt;BLR&gt;) & File Transfer"]
```

---

### Phase 1: Unconnected Beacon & VMail Path Finder (`<PF>`) — *No Connection Required*

**Goal**: Key the IC-705 + 100W amplifier with a short 4-second unconnected burst, verify clean SWR/ALC, and confirm remote US 20m stations decode your signal and reply automatically.

1. **Transmit a Station Beacon**:
   - In the Right Sidebar (`UNCONNECTED / KISS (:8100)`), click **`[Send Beacon]`**.
   - **Verify**:
     - The **`PTT: TX`** LED in `xarac` turns red for ~4 seconds while `xara` transmits your `N0CALL FN31pr` beacon on `14.105000 MHz`.
     - Check the IC-705 / amplifier SWR and ALC meters.
     - **`PTT: RX`** returns to green immediately after the burst finishes.
2. **Broadcast a VMail Path Finder Query (`<PF>`)**:
   - Look at the **Right Sidebar (`HEARD BEACONS & CQs`)** and note a station that beaconed recently on 20m (for example, `KL7QR`, `WJ9H`, `KD0REX`, `KI5IXX`, or `WO5ABN`).
   - Click **`[VMail]`** in the top navigation bar.
   - At the bottom of the VMail window, enter that callsign into **`Path Finder Target Call`** and click **`[Broadcast Path Finder (<PF>)]`**.
   - **What Happens Over the Air**:
     - Your station transmits a short 4-second `^<TARGETCALL>` AX.25 UI frame asking every listening VarAC station on 20m: *"Have you heard `<TARGETCALL>` in the last 24 hours, and at what SNR?"*
   - **Verify**:
     - Within 10–30 seconds, remote US stations that hear your 100W transmission will automatically transmit Path Finder replies (`~...` / `<PFR>`).
     - Watch the center DataStream table for **`[RF PATHFINDER REPLY -> N0CALL]`** entries and check the **`Path Finder Reports Heard`** table at the bottom of the **`[VMail]`** modal.
     - **Pass Criteria**: At least one remote station replies to your Path Finder query, proving two-way 20m RF propagation from your antenna.

---

### Phase 2: 1-Click VARA Ping (`-T`) — *10-Second Automated Handshake*

**Goal**: Establish a brief, automated connected ARQ handshake with a strong US station to measure your true outbound SNR at their receiver without starting a full chat session.

1. In the **Right Sidebar (`HEARD BEACONS & CQs`)**, find a recently heard station with a good SNR (ideally **`-10 dB` or better**, e.g., `KL7QR` at `+7 dB`, `WJ9H` at `0 dB`, or `KD0REX` at `-4 dB`).
2. Click the **`[Ping]`** button on their Heard card (or enter their callsign in the Left Sidebar and click **`[PING (-T)]`**).
3. **What Happens Over the Air**:
   - `xarac` sends `CONNECT N0CALL <TARGET>-T` to `xara`.
   - The `-T` suffix tells the remote VarAC client that this is an automated Ping test.
   - As soon as VARA links (`STATE: CONNECTED`), `xarac` follows VarAC v16.1.0 responder-first turn order: waits for the called station's length-framed SNR report (`6 <R±XX>`), replies once with its compact handshake (`<utf8_byte_len> de<FC:...><R±XX>`), and automatically disconnects on `BUFFER 0`.
4. **Verify**:
   - In the top telemetry bar, **`My SNR: +XX dB`** updates with the exact SNR report the remote station measured on your 100W signal, and **`His SNR: +XX dB`** shows what you measured on theirs.
   - The center DataStream logs `CONNECTED TO <CALL>` followed by `DISCONNECTED`.
   - Click **`[Log / Spot]`** (or **`[History]`**) to confirm the Ping QSO and SNR report were recorded in SQLite (`xarac.db`).

---

### Phase 3: Direct VMail Delivery (`Outbox` $\rightarrow$ `Sent`)

**Goal**: Compose a VMail addressed directly to a live 20m station, queue it in your **`Outbox`**, connect via the under-callsign **`Connect`** button, and verify automatic `<AWQ>` QSY + single-frame `<SM><SBJ:...><MSG:...>` $\rightarrow$ `<SMR>` delivery.

1. **Compose & Queue the VMail**:
   - Click **`[VMail]`** in the top navigation bar.
   - Under **`COMPOSE NEW VMAIL / RADIOGRAM`**:
     - **To Callsign**: Enter the callsign of the strong station you just pinged in Phase 2 (e.g., `KK6QMS` or `KL7QR`).
     - **Via Relay Station**: Leave **blank** (this tests direct point-to-point delivery).
     - **Load Template**: Optionally select **`Quick Check-In`** or **`ARRL Radiogram`**, or type:
       - **Subject**: `20m Linux XarAC VMail Test de N0CALL`
       - **Message Body**: `Hi de N0CALL in FN31pr. Testing XarAC on Linux on 20m. 73!`
   - Click **`[Queue in Outbox]`** (or **`[Save to Drafts]`**, where you can **`Edit`** and click **`Move to Outbox`** later).
   - Click the **`Outbox`** tab and confirm your message appears with a compact **`Connect`** button right underneath the recipient callsign.
2. **Connect & Deliver**:
   - Click **`Connect`** underneath the callsign in **`Outbox`** (or click **`[Connect]`** in the Right Sidebar).
   - **What Happens Automatically on Connect**:
     1. `xarac` connects on `14.105000 MHz` (`500 Hz`) and waits for the peer's opening greeting (`awaiting_remote_greeting`).
     2. If the peer greets with `<AWQ>` (standalone `5 <AWQ>` or combined `...<S:V>\r\n<AWQ>`), `xarac` automatically proposes **`6 <Q:75>` (`Slot +1`, `14.105750 MHz`)**, moves off CF cleanly, sends `4 <TL>` + `3 <Q>` + compact identity handshake (`<VW> <VMR>`), and transmits `<SM><SBJ:...><MSG:...>` on the working slot! (Against non-`<AWQ>` peers, `xarac` sends the handshake followed by `<SM>` immediately.)
     3. When the remote station replies **`5 <SMR>`** (or legacy `<VMOK>`), `xarac` logs `[VMAIL DELIVERED]`, pops a live toast notification, and moves the message from **`Outbox`** → **`Sent`**!
3. **Verify Delivery**:
   - Open **`[VMail]`**:
     - **`Outbox`** is now empty; **`Sent`** contains the message with its delivery timestamp.
4. Click **`[DISC]`** in the Left Sidebar to disconnect cleanly (holding the working slot until `xara` finishes `QRT` and emits `DISCONNECTED`, then auto-returning to CF).

---

### Phase 4: Store-and-Forward VMail Relay Parking (`<SM><TO:...><FRM:...>`) & Remote Peeking (`<VRP>` / `<LHR>`)

**Goal**: Test `xarac`'s store-and-forward mesh capability — parking a VMail on a strong 20m relay node (`Via Relay Station`) so that the relay station stores it and forwards it to a third station, then "Peeking" the relay station's database.

1. **Pick a Destination and a Relay Station**:
   - Look at your **`HEARD BEACONS & CQs`** list:
     - Pick a **Strong Relay Station** (`-8 dB` or better) that displays the blue **`VMail`** badge (meaning `vmail_parking_allowed = 1`, e.g., `KL7QR` or `WJ9H`).
     - Pick a **Destination Station** (either a weaker station you heard earlier or another ham friend's callsign).
2. **Compose a Relayed VMail**:
   - Open **`[VMail]`**:
     - **To Callsign**: Enter the **Destination Station**.
     - **Via Relay Station**: Enter the **Strong Relay Station** (e.g., `KL7QR`).
     - **Subject**: `20m Relay Parking Test de N0CALL`
     - **Message Body**: `Testing VMail store-and-forward relay parking via 20m gateway de N0CALL (FN31pr). 73!`
   - Click **`[Queue in Outbox]`**.
3. **Connect to the Relay Station to Park the VMail**:
   - Click **`Connect`** underneath the relay callsign in **`Outbox`**.
   - **What Happens Over the Air**:
     - During the handshake, the relay station advertises `<S:...V...>` confirming VMail Parking is enabled.
     - `xarac` transmits `<SM><TO:DEST><FRM:N0CALL><SBJ:...><MSG:...>` and waits for **`5 <SMR>`** confirmation.
     - The center DataStream logs `[VMAIL PARKED]` and moves your local copy from **`Outbox`** to **`Sent`**, while the relay station holds the message in its **`Parking`** folder until it hears `<DEST>` on the air.
4. **Test Remote Peeking While Connected (`Inquire / Peek`)**:
   - Before disconnecting from the relay station, click **`[Inquire / Peek]`** under **`QSO TOOLS (CONNECTED)`** in the Left Sidebar:
     - Click **`[Peek Parked VMail Status (<VRP>)]`** — queries the relay station for delivery status (`PARKED` vs `DELIVERED` or `NO VMAILS`).
     - Click **`[Peek All Last Heard (<LHR>)]`** — asks the relay station to send you the last 15 stations *their* receiver heard on 20m.
     - Click **`[Request SNR Report (<SR>)]`** — requests an immediate updated SNR report.
5. Click **`[DISC]`** to close the session.

---

### Phase 5: Passive VMail Relay Notification (`<SMP>`) & Inbound VMail Pickup

**Goal**: Verify that `xarac` automatically notifies heard stations when you have mail waiting for them, and verify receiving an incoming VMail into your **`Inbox`** (with unread badge indicator).

1. **Test Outbound Relay Notification Trigger**:
   - Open **`[VMail]`** and queue a message in **`Outbox`** addressed to a station that is actively beaconing on 20m every 15 minutes, **without** connecting to them.
   - Wait for their next periodic Beacon/CQ on `14.105000 MHz`.
   - **Verify**: As soon as `xarac` decodes their Beacon, `XaracSessionEngine.handle_modem_kiss_frame()` triggers a 20-minute throttled `0x01` **`<SMP>`** KISS VMail Relay Notification frame advising them mail is waiting.
2. **Test Receiving an Inbound or Parked VMail**:
   - Make sure **`⚙ Settings → Tab 5 → Allow VMail Relay Parking`** is checked (so your `0x02` beacons advertise **`VMail`** / `<S:V>`).
   - Whenever a remote station sends `<SM><SBJ:...><MSG:...>` (or legacy `<VM:...>`/`<VMP:...>`), `xarac` persists the message to **`Inbox`** (or **`Parking`**), replies **`5 <SMR>`**, lights up the amber **`VMail`** unread badge (`#vmail-unread-badge`) + `(N)` browser tab title + **`NEW`** row pill, and pops a live WebSocket toast. Expanding `<details>` or clicking **`Reply`** automatically marks the message read.

---

### Phase 6: Slot QSY (`+750 Hz`), Conversational Chat, BBS Browsing (`<BLR>`) & File Transfer

**Goal**: After verifying VMail, test moving a connected session off the Calling Frequency (`14.105000 MHz`) onto a working slot (`Slot +1 = 14.105750 MHz`, preserving the active `500 Hz` link bandwidth) to test chat, remote BBS downloads, and file/image transfers.

1. **Connect & Negotiate a Slot QSY**:
   - Connect to a station in the Heard list that advertises the **`BBS`** badge (e.g., `KD0REX`, `WO5ABN`, or `VP9NM`) or a station calling **`CQ (Slot +X)`**.
   - If you connected on the Calling Frequency (`Slot 0`), you will see the yellow banner:
     `[!] You're on a Calling Freq. PSE QSY OR LINK WILL BE CLOSED IN ...`
   - Click **`[QSY +]`** in the VFO bar.
   - **Verify**:
     - Against `<AWQ>` peers, `xarac` defers `3 <Q>` + `de<FC:...>` off CF and sends `6 <Q:75>` (VarAC v16.1.0 signed decahertz offset = `+750 Hz`, no `+` sign) directly as the very first caller frame.
     - Once `6 <Q:75>` drains (`BUFFER 0`) and `c21` finishes (`4.2 s` continuous `PTT OFF`/RX-event quiet window, capped at `10.0 s`, catching any `5 <QJO>`/`6 <QSYJ>` rejection), `xarac` retunes your IC-705 to **`14.105750 MHz` (`Slot +1`)** while keeping the active link bandwidth (`500 Hz`), sends `4 <TL>` (*Test Link*) followed by the deferred handshake, confirms the peer's `6 <QSYR>` on the working slot, and clears the Calling Frequency warning banner. (Interactive non-`<AWQ>` peers exchange `6 <QSYR>` on CF first.) If no post-QSY RF activity arrives within 35 seconds, `xarac` automatically restores `14.105000 MHz`.
2. **Browse & Download from the Remote Station's BBS (`modal-bbs`)**:
   - Once on a working slot (`Slot +1` or higher), click **`[BBS Files]`** in the Left Sidebar.
   - Click **`[Query Remote BBS (<BLR>)]`**.
   - **Verify**:
     - The remote station replies with `<BL:file1.txt|size|date;...>` and populates the **Remote Station BBS Catalog** table.
     - Click **`[Download (<BG:>)]`** next to a small text or image file to test an over-the-air `<SF:...>` / `<SFB>` binary file transfer into `<data_dir>/files/` (viewable under **`[Send File] -> Received Files Gallery`**).
3. **Two-Stage Chat Queue (`Currently sending` vs `In queue`) & Canned Macros**:
   - While connected to an operator in a live QSO:
     - Select **`F1: Station Info`** or **`F2: Signal Report`** from the `Insert Canned Message` dropdown above the chat box and click **`[SEND]`**.
     - Type a second line while the first is still transmitting to verify it enters **`IN QUEUE (Waiting)`**, where you can click **`[EDIT]`** to pull it back into the composer or **`[CLR]`** to cancel it before it goes over RF.
     - Click an emoji reaction (`👍`, `❤️`, `🔥`) on a chat line in the center table to test `&L<chat_id>:<emoji>` reactions.
4. **Disconnect & Automatic Return to Calling Frequency**:
   - Click **`[DISC]`** (or send Canned Message **`F5: 73 & Disconnect`** which includes `<DISC>`).
   - **Verify**:
     - `xarac` sends `<END>`, closes the VARA link, logs the QSO in SQLite, and automatically retunes the IC-705 back to **`14.105000 MHz` (`Slot 0`, `BW500`)** ready to monitor for new 20m Beacons, CQs, and VMail notifications.

---

## 4. Quick Troubleshooting Reference During 20m Testing

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| **Remote stations don't reply to Path Finder or Ping** | 1. 20m propagation / noise floor at remote station.<br>2. Amp in standby or IC-705 drive too low.<br>3. Station beaconed 15+ mins ago and QSY'd. | 1. Pick a station heard within the **last 2–3 minutes** with **SNR $\ge -10\text{ dB}$**.<br>2. Verify 100W amp is in `OPERATE` and outputting 50–100W on `PTT: TX`. |
| **`PTT is currently disabled (RX-only mode)`** | Top bar **`PTT Disabled: ON`** was clicked. | Click **`[PTT Disabled: ON]`** in the top bar so it reads **`PTT Disabled: OFF`**. |
| **`Sending files is not permitted on the Calling Frequency`** | VFO is still on `14.105000 MHz` (`Slot 0`). | Click **`[QSY +]`** (or select **`Slot +1`**) to move off the Calling Frequency before starting a File or Shrunk Image transfer. (Note: **VMail** *is* allowed on `Slot 0`!). |
| **`rigctld: DRIFT (...)` in top bar** | IC-705 front-panel dial or mode was changed manually. | Click **`[Init Radio]`** in the VFO bar to re-apply `PKTUSB 3000 Hz`, `VFOA`, `Split OFF`, and `14.105000 MHz`. |

---

## 5. Verified Live 20 m RF Bench Results (2026-11-26 – 2026-11-28)

| Test Area | Live Peer(s) / Endpoint | Result | Notes |
| :--- | :--- | :--- | :--- |
| **Compact `0x02` Beacon TX & End-to-End `0x01` Path Finder (`^TARGET` → `~NNBH` / `«R±XX»`)** | `14.105000 MHz` (`^N3MEL` & `POST /api/vmail/pathfinder` `^KL7QR`) | **PASSED** | Clean 6.7 s `0x02` beacon burst advertising `[VMail/BBS/EmailGW/AI]` (`<S:ABEV>` on connect); `0x01` Path Finder elicited **5 live Windows VarAC replies for `N3MEL`** (`AD0BF`, `K5CG`, `WB7OND`, `KG7SDB`, plus direct `N3MEL` `«R-04»`) and **5 live replies via `POST /api/vmail/pathfinder` for `KL7QR`** (`K7OSW`, `KD6HWZ`, `WX5OKE`, `KC0TAF`, `N4WXI`) decoded cleanly into `GET /api/vmail/pathfinder` and DataStream. |
| **Compact 20-Byte `0x02` Numeric-Slot CQ Decoding & Binary Noise Filtering** | `KD0REX` (`Slot +2`, `2300 Hz`), `KK1LL` (`Slot +11`, `500 Hz`), `KB4D` (`Slot +1`, `500 Hz`) | **PASSED** | Decodes live Windows VarAC v16.1.0 20-byte CQs (`202DM79OPKD0REX`, `111EM95MIKK1LL  PLAY`, `101FM05LAKB4D   PLAY`) with exact grid, bandwidth, and working slot; rejects non-printable RF noise bursts cleanly without `UNKNOWN` DB entries. |
| **Automated VARA Ping (`-T`)** | `KL7QR-T` (`DM33UQ`) | **PASSED** | `6 <R+01>` (`My SNR: +01 dB`, `His SNR: +09 dB`), `de<FC:...> <R+05> <S:BV>`, auto-disconnect on `BUFFER 0`. |
| **Connect LBT (`BUSY OFF` + `1.0 s` Settle), `WRONG` Recovery & Full Two-Frame Handshake** | `K7DPD`, `KH7JF`, `N9HEL`, `KE4ZV`, `WB8SKP`, `WJ9H`, `N8CMB` | **PASSED** | Always transmits `3 <Q>` + `de<FC:...> <R±XX> <S:...>` on `5 <AWQ>` peers (restoring `6 <QSYR>` on `WB8SKP` and `WJ9H`); raised continuous post-`BUSY OFF` LBT settle from `0.25 s` to `1.0 s` after live `xara` post-`unproto` `WRONG` diagnostics on `KD0REX` (`Slot +2`) and `N8CMB`. |
| **Standalone `3 <Q>` Handshake, `4 <SQ>` Service Inquiry & `<IE>`** | `K7DPD`, `N9HEL`, `KD6HWZ`, `WB8SKP`, `WJ9H` | **PASSED** | Symmetric `3 <Q>` exchange with `K7DPD`; `N9HEL` (`<S:VEABC>`), `WB8SKP` (`<S:VB>`), and `WJ9H` (`<S:VEAB>`) answered `4 <SQ>`; `KD6HWZ` idle close `4 <IE>` parsed cleanly. |
| **Remote Peeking (`<INFO>`, `<LHR>`, `<VRP>`) & Remote BBS (`<BLR>`)** | `KH7JF`, `N9HEL`, `KE4ZV` | **PASSED** | `KH7JF` returned `<NAME:Jeff>...`, `<LHR>`, and `NO VMAILS`; `N9HEL` returned `12 <BL:No file>`; `KE4ZV` returned `5 <BLJ>` + 10-row `<LHR>` table at `177 bps`. |
| **100% Hands-Free Direct `<AWQ>` Off-CF QSY (`6 <Q:75>` → `14.105750 MHz`), 26-File BBS Catalog & Live `.VarAC_gzip`/MD5/Base64 File Download** | `K9AHO` (`EM12TQ`, `+9 dB` beacon, `270 bps` L6) | **PASSED** | Connected on `14.105000 MHz`; received `5 <AWQ>` and cleanly deferred CF handshake so `6 <Q:75>` went out as the very first caller frame (`BUFFER 0` → `4.2 s` quiet window → automatic hands-free IC-705 retune to **`14.105750 MHz` `Slot +1`**); sent `4 <TL>` → received `6 <QSYR>` + `24 de K9AHO <R-04> <S:VEAB>` with **zero fallback**; sent `5 <BLR>` and reassembled/parsed `K9AHO`'s `1135 B` **26-file `<BL:...>` BBS catalog**; requested `21 <BG:NTXNVIS-INFO.TXT>`, received `69 <SF:NTXNVIS-INFO.TXT.VarAC_gzip\|169\|03EC2861A78AF23F0B5B48EDD1714BEA>`, sent `6 <SFRD>`, reassembled Base64 `<SFB>`, decompressed `.VarAC_gzip`, verified MD5, sent `6 <SFOK>`, and saved `NTXNVIS-INFO.TXT` (`209 B`, byte-exact) to `<data_dir>/files/`. |
| **Live Two-Way Off-CF Slot QSY (`6 <Q:75>` → `14.105750 MHz`) & Windows `<BL:>` / `<SF:>` / `<SFB>` Capture** | `N5YYF` (`DM65PD`, `+2 dB`, `270 bps`) | **PASSED** | Transmitted `6 <Q:75>` (`+750 Hz`) on CF; `N5YYF` moved to **`14.105750 MHz` (`Slot +1`)**, ACKed `5 <BLR>`, returned `6 <QSYR>` and `113 de N5YYF <R-07> <S:VEAB>\r\n<BL:VarAC Academy Is more than a cert.txt\|2026-02-18\|3847\r\nWelcome.txt\|2026-02-14\|44\r\n>`, and answered `16 <BG:Welcome.txt>` with `63 <SF:Welcome.txt.VarAC_gzip\|64\|65989C940CBD1A1AD4A3440B6DA3CB5D>` → `6 <SFRD>` → `93 <SFB><88-char base64>`. Used live wire captures to add queue-aware `BUFFER 0` QSY drain, `\r\n` `name\|date\|size` `<BL:>` parsing, and `.VarAC_gzip`/MD5/Base64 `<SFB>` file transfer support. |
| **Passive `xara-monitor` 20 m Windows-to-Windows QSY Protocol Capture** | `K6IXY→K9AHO`, `N2GWK→KL7QR`, `AK6ST→N8CMB`, `AK6ST→VE2EH`, `KH7JF→ZL2TNB`, `N2GWK→W0TRM` | **PROVED / FIXED** | Six independent Windows-to-Windows VarAC v16.1.0 QSY sessions captured verbatim on `14.105000 MHz` (`2026-11-27 16:37–17:27 UTC`) solved the QSY wire format completely: (1) `<Q:N>` uses **signed decahertz (`delta_hz // 10`, no `+` sign)** (`6 <Q:75>` = `+750 Hz`, `7 <Q:-75>` = `-750 Hz`, `7 <Q:225>` = `+2250 Hz`, `7 <Q:300>` = `+3000 Hz`) — explaining why `8 <Q:+750>` (`+7500 Hz`) triggered `5 <QJO>` and `6 <Q:+1>` (`+10 Hz`) stayed inside VARA's `±50 Hz` AFC passband; (2) `<AWQ>` peers jump off CF immediately on `BUFFER 0` (`c50`/`c21`) without sending `<QSYR>` on CF (`<QSYR>` arrives on the new working slot); and (3) callers transmit **`4 <TL>`** (*Test Link*) to confirm post-QSY continuity. Implemented in `src/xarac/protocol_tags.py` & `src/xarac/session_engine.py` for live off-CF verification. |
| **Live Two-Way `<SM><SBJ:...><MSG:...>` VMail Exchange, Combined `<S:V>\r\n<AWQ>` Handling & Unread Badge** | `KK6QMS` (`DM03sx`, `+2 dB` SoCal) | **PASSED** | Received `134 <SM><SBJ:great sig><MSG:...>` into `Inbox`, replied `5 <SMR>`, and transmitted outbound `<SM>` reply back to `KK6QMS` (`5 <SMR>` confirmed, `Outbox` → `Sent`). Live capture (`29 de KK6QMS <R+02> <S:V>\r\n<AWQ>`) verified combined `<S:V>` + `<AWQ>` auto-QSY handling, outgoing `<AWAY>` suppression, unread `#vmail-unread-badge` / `<details>` mark-read flow, and default **`Auto-Log: OFF`** protection so VMail sessions do not pollute Wavelog. |
| **Local BBS Web Upload/Download/Delete, Authenticated CARTO Leaflet Map & PSKReporter Auto-Band** | Local Web UI (`:8080`) | **PASSED** | Uploaded/downloaded/deleted `qa_roundtrip_test.txt` (`31 B`, `0.7 s` est. TX); Map served `43` stations + `45` live `VARAC` PSKReporter spots (`20m` score `251214.8`) with `CARTO_API_KEY` eliminating tile watermarks. |
| **SMTP Relay & OpenAI-Compatible AI Gateway** | SMTP `:25` & LLM API | **PASSED** | Verified `test-smtp` (`250 OK`), `test-ai` sanitized HF reply, and live `0x02` beacon + `<S:ABEV>` advertising both gateways on 20 m. |
| **Live 20 m Email Gateway Captures (`<SM><TME:...><TO:...><SBJ:...><MSG:...><EG>` → `<SMR>` → `<ER>`) & Authentic Caller Handshake** | `W0TRM`, `WX5OKE`, `VO1CBL`, `DL4VCW`, `KD6HWZ`, `N9PMI` (`2026-11-28`) | **PASSED / FIXED** | Verified verbatim Windows VarAC v16.1.0 Email Gateway tag ordering (trailing `<EG>` after `<MSG:...>`, uppercase `<TO:...>`, two-step `<SMR>` → `<ER>` / `<EF>` confirmation), compact `de <CALL> <R±XX>` caller greetings (omitting `<VW>`/`<VMR>` and off-CF `3 <Q>`), callsign-free Email GW composition, and `wait_for_fresh_snr()` KISS SNR correlation. |
| **Live Plain UTF-8 P2P Chat, `station_stream` Workspace, 2-Min Auto-Away & Local HTTPS** | `KD6HWZ`, `CO2DC` (`2026-11-28`) | **PASSED** | Verified plain `<len> <text>` P2P chat TX, permanent `station_stream` (`schema_version 1620`) separation from TTL-pruned `datastream`, 2-minute Auto-Away with click-to-wake, Web Audio + Desktop Notifications under Local HTTPS/TLS (`server.crt`/`server.key`), and consolidated Path Finder inside `Path Analyzer`. |
| **Hardware-Safe Multi-Band ALE (`Smart Scan → Call` / `Call Direct` / `Passive Watch`)** | Local HTTPS UI (`2026-11-28`) | **PASSED** | Deployed multi-source candidate ranking (local `cqframe`/`broadcast`/`qso` + `±2 h` UTC diurnal + PSKReporter per-callsign spots + Path Finder) strictly gated by `auto_band_allowed`, with live `#ale-banner` progress and 1-click launch from VMail Outbox & P2P Chat. |
| **Live `K7SPY` QSO Forensics (`4 &IT&` Flood & Leaked CF `0x21` Binary Frame)** | `K7SPY` (`2026-11-28 22:45 UTC`, `L2 41 bps`) | **PROVED / FIXED** | Proved ~40× keystroke `4 &IT&` frames starved real chat TX and a third-party `0x21` KISS beacon leaked onto `:8301` mid-ARQ retry (`!d\Iգ.cz4 @`). Fixed with `15 s` + TX-idle `&IT&` throttle and `_is_corrupt_binary_rx_text()` drop guard (`[MODEM RX DROPPED]`). |
| **Live `N1AMD` QSO Auto-Accept QSY, Zero-Flicker Banners & Visual QSL HF Transfer** | `N1AMD` (`2026-11-28 23:40 UTC`, `7 <Q:225>`) | **PASSED** | Added default-on `auto_accept_qsy` + clear-slot `<AWQ>` auto-move (`_pick_clear_qsy_slot()`), `qsy_state` progress banner + inline chat QSY cards, `dataset.renderKey` zero-flicker banner caching, and end-to-end Visual QSL Card HF transfer (`480×300` browser `<canvas>` JPEG for VarAC v16 inline display + ~550 B gzipped SVG) with inline chat thumbnails. |
