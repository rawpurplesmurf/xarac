# `xarac` Over-the-Air Protocol Reference

`xarac` implements full over-the-air interoperability with Windows **VarAC v16.1.0** across connected VARA P2P streams (`Control :8300` + `Data :8301`) and unconnected AX.25 UI / KISS frames (`KISS :8100`), driving the open-source **`xara`** modem and Hamlib **`rigctld`**.

Every protocol detail below has been **empirically verified on the air on 20 meters (`14.105000 MHz`)** against live Windows VarAC v16.1.0 peers, passive `xara-monitor` Windows-to-Windows captures, and over 2,200 decoded RF beacons.

---

## 1. On-Air Empirical Protocol Discoveries & Live Interoperability Findings

Live RF testing on 20 m (Icom IC-705 + 100 W amplifier + `xara`) uncovered **17 critical wire-level behaviors** that are not obvious from high-level protocol descriptions and are essential for seamless interoperability with Windows VarAC v16.1.0 stations and `xara`:

### 1.1 Signed Decahertz `<Q:N>` QSY Encoding (`10 Hz` Units, No `+` Sign)

- **Observed on Air**: Six independent passive Windows-to-Windows VarAC v16.1.0 captures on `14.105000 MHz` (`K6IXY→K9AHO` `7 <Q:300>`, `N2GWK→KL7QR` `7 <Q:-75>`, `AK6ST→N8CMB` `7 <Q:225>`, `AK6ST→VE2EH` `6 <Q:75>`, `KH7JF→ZL2TNB` `6 <Q:75>`, `N2GWK→W0TRM` `7 <Q:-75>`) proved that `<Q:N>` carries a **signed decahertz offset (`delta_hz // 10`) with no leading `+` sign**:
  - `+750 Hz` (`Slot +1`) → `6 <Q:75>`
  - `-750 Hz` (`Slot -1`) → `7 <Q:-75>`
  - `+1500 Hz` (`Slot +2`) → `7 <Q:150>`
  - `+2250 Hz` (`Slot +3`) → `7 <Q:225>`
  - `+3000 Hz` (`Slot +4`) → `7 <Q:300>`
- **Why Previous Encodings Failed Live**:
  - Sending Hz directly (`8 <Q:+750>`) was interpreted by Windows VarAC (`N9HEL`) as `+7500 Hz` (`+7.5 kHz`), triggering an immediate **`5 <QJO>`** (*Outside allowed QSY range*).
  - Sending raw slot index (`6 <Q:+1>`) was interpreted as **`+10 Hz`**, which stayed inside VARA's `±50 Hz` AFC capture window so the remote peer never actually left the Calling Frequency.
- **`xarac` Implementation** (`src/xarac/protocol_tags.py`, `src/xarac/session_engine.py`):
  - Outbound QSY defaults to `<Q:{delta_hz // 10}>` whenever `delta_hz != 0` and `delta_hz % 10 == 0` (falling back to `<QF:{freq_hz}>` otherwise, with diagnostic overrides `hz`, `slot`, `qf`, `qsyu`, `qsyd`, `qsyi`, `legacy`).
  - Inbound `<Q:N>` decodes as `target_freq_hz = current_freq_hz + (N * 10)`.

### 1.2 `<AWQ>` (*Away + Auto-QSY*) Immediate Off-CF Jump & Direct Caller QSY

- **Observed on Air**: Passive captures (`5/5` Windows-to-Windows sessions) plus live hands-free QSOs with `K9AHO`, `N5YYF`, and `KK6QMS` proved two distinct QSY flows:
  - **Against `<AWQ>` (*Away + Auto-QSY*) Peers**: The `<AWQ>` responder does **not** reply `6 <QSYR>` on the Calling Frequency. As soon as the caller's `<Q:N>` gets Layer-2 `c50`/`c21` ACK (`BUFFER 0`), the `<AWQ>` peer jumps straight to the working slot and transmits **`6 <QSYR>` on the new working slot**.
  - **Direct CF QSY & Deferred Handshake**: Callers connecting to an `<AWQ>` peer on `Slot 0` — whether the peer sends standalone `5 <AWQ>` or a combined greeting such as `29 de KK6QMS <R+02> <S:V>\r\n<AWQ>` — **defer** `3 <Q>` + `de<FC:...> <R±XX> <S:...>` (and any waiting `<SM>` VMail) off the Calling Frequency so `6 <Q:75>` goes out as the very first caller frame on CF. Once retuned to the working slot, `xarac` transmits `4 <TL>` followed immediately by the deferred handshake and waiting VMail.
  - **Automatic VMail Auto-QSY**: When calling an `<AWQ>` peer on CF with waiting Outbox/Parked VMails, `xarac` automatically proposes `6 <Q:75>` (`Slot +1`) instead of transmitting `<SM>` prematurely on CF (verified live with `KK6QMS`).
  - **Pre-`<AWQ>` Race & Outgoing Offer Direction Guard**: Newly connected CF sessions wait briefly (`awaiting_remote_greeting`) before prompting QSY; if QSY is proposed manually before `5 <AWQ>` finishes arriving, the CF fallback handshake is deferred and `5 <AWQ>` arms the `<AWQ>` auto-retune automatically. Outgoing QSY proposals track `pending_qsy_offer_direction="outgoing"` so the UI shows `QSY Pending [Cancel]` and rejects self-accepting `<QSYR>` (`HTTP 400`).
  - **Outgoing `<AWAY>` Suppression**: Active operator-initiated calls pass `is_outgoing=True` to `build_handshake_frame()` so `xarac` never advertises `<AWAY> <AWQ>` on an outbound call.
  - **Interactive (Non-`<AWQ>`) Peers**: Continue standard CF negotiation where the responder sends `6 <QSYR>` on CF before both stations retune.

### 1.3 Post-QSY `4 <TL>` (*Test Link*) Probe — Never `<QSYD>`

- **Observed on Air**: Live Windows-to-Windows captures (`AK6ST→N8CMB`) showed callers transmit **`4 <TL>`** (*Test Link*, `tag_test_link`) on the new working slot after retuning.
- **Why `<QSYD>` Failed**: In VarAC, `<QSYD>` means *QSY Down (-750 Hz)*, **not** *QSY Done*! Sending `<QSYD>` after retuning confused peers into thinking a second QSY was being requested.
- **`xarac` Implementation**: After a `1.5 s` post-retune rig settle delay, the caller transmits `4 <TL>` (followed by any deferred handshake/VMail). Receiving `SN`, `BITRATE`, `BUFFER 0`, `<QSYR>`, `<TL>`, or any data RX on the working slot confirms two-way continuity (`[QSY CONFIRMED]`) and cancels the `35 s` safety fallback timer.

### 1.4 VARA HF `c50`/`c21` Quiet Window (`6.0 s` / `15.0 s`), `1.0 s` Post-Retune Confirmation Deadband & `xara` Connected-Mode `BUSY ON`

- **Observed on Air**:
  - Live captures (`AK6ST→VE2EH`, `AK6ST→N8CMB`) measured Windows VARA HF's Layer-2 `c50` (`IdleSent`) retry interval at **`2.4–3.6 s`** whenever the peer misses an ACK on CF. Subsequent FT-991 captures against `KD6HWZ` (`2026-12-09`/`10`) revealed that after `xara` grants the peer a turn (`c14`), incoming `L6` frames (`4 <VW>` or chat) take **`~4.5 s`** and `L1`/`L2` frames take up to **`5.78 s`** — so a `4.2 s` window expired `~70 ms` before frame completion, retuning the VFO mid-RX while the trailing pre-retune `DATA RX` arrived `+69–73 ms` after `F <target_hz>` and falsely confirmed QSY.
  - Raw `xara` traces on `VP9NM` and `WX5OKE` revealed that **`xara` keeps `BUSY ON` continuously asserted from `CALLING` all the way through `DISCONNECTED`**! Watching `BUSY ON` inside the post-QSY quiet window caused every QSY to stall for the entire timeout cap.
  - Live `18 bps` L1 links (`N5YYF`) required more than `30 s` to drain multi-frame queues ahead of `<Q:N>`.
- **`xarac` Implementation**:
  - `_wait_for_qsy_buffer_empty()` uses a **queue-aware `60.0 s` per-frame `BUFFER 0` budget** (resetting on `_buffer_progress_event`, bounded at 4×).
  - `_wait_for_ptt_quiet_window()` waits for **`6.0 s`** of continuous silence (capped at **`15.0 s`**) driven strictly by **`PTT ON`/`PTT OFF`** and genuine RX events (`SN`, `BITRATE ... RX`, and `:8301` data RX via `_rx_activity_event`) — covering full `L1`/`L2`/`L6` frame intervals while ignoring `xara`'s persistent connected-mode `BUSY ON` and still aborting retune immediately if `5 <QJO>` or `6 <QSYJ>` arrives.
  - `_mark_qsy_activity()` enforces a **`1.0 s` post-retune confirmation deadband (`_qsy_confirm_deadband_sec`)** measured from `rig.set_frequency(target_hz)` so pre-retune `DATA RX` bleed-through cannot falsely cancel the **`35.0 s`** safety fallback timer.

### 1.5 No Mid-Link `BW` Commands & Graceful Off-CF Disconnect VFO Hold (`xara` `WRONG` Traps)

- **Observed on Air**:
  - Sending `BW2300` or `BW500` while `link_state == "CONNECTED"` causes `xara` to reject the command with **`WRONG`** (observed on `K9AHO` and `N5YYF`).
  - Immediately tuning back to Calling Frequency when clicking `[DISC]` on `Slot +1` (`14.105750 MHz`) caused `BW500 -> WRONG` and leaked orphan `tx c49` disconnect retries onto the Calling Frequency (`14.105000 MHz`).
- **`xarac` Implementation**:
  - `XaraModemClient.set_bandwidth()` skips `BW*` commands whenever `link_state == "CONNECTED"`, preserving the active VARA link bandwidth across QSY jumps.
  - On live `disconnect_session()` (`control_connected=True` and `link_state == "CONNECTED"`), `xarac` cancels pending QSY tasks, transmits `5 <END>` + `DISCONNECT`, and **holds the current working slot** until `xara` completes `QRT` and emits `DISCONNECTED` (with a `45 s` safety fallback timer that sends `ABORT` and forces cleanup if `DISCONNECTED` never arrives). Inside `_on_disconnected()`, `xarac` waits a `0.4 s` post-`PTT OFF` settle margin before invoking readback-verified `RigctldClient.set_frequency()` (retrying transient `RPRT` errors and silent Yaesu FT-991 TX→RX tail drops) and arms idle `_pending_cf_return_freq_hz` recovery in `_telemetry_tick_once()` if the rig or `rigctld` momentarily misses the retune.

### 1.6 Connect Listen-Before-Transmit (`1.0 s` Post-`BUSY OFF` Settle) & `WRONG` Recovery

- **Observed on Air**: Live tests on `KD0REX` (`Slot +2`, `2300 Hz`) and `N8CMB` showed that issuing `CONNECT` within `250 ms` of `BUSY OFF` following an `unproto` burst caused `xara` to reject `CONNECT` with **`WRONG`** — previously leaving `link_state` wedged in `"CONNECTING"`.
- **`xarac` Implementation**:
  - `XaraModemClient.wait_for_channel_clear()` enforces up to `12.0 s` wait plus a **continuous `1.0 s` post-`BUSY OFF` quiet settle** (`connect_lbt_settle_sec = 1.0`, tracking `_last_busy_off_monotonic` so any `BUSY ON` flicker resets the 1-second margin).
  - Receiving `WRONG` while `link_state == "CONNECTING"` immediately reverts `link_state` to `"DISCONNECTED"`, clears `outgoing_ping`, logs a DataStream warning, and emits `modem_wrong`.

### 1.7 `<utf16_len> <payload>` (.NET `String.Length`) Framing, Authentic Caller/Responder Handshakes & Multi-Packet Reassembly

- **Observed on Air**:
  - Every `:8301` VarAC v16.1.0 text frame is length-prefixed with its exact **.NET `String.Length` (UTF-16 code-unit count)** followed by a space, while the payload itself is UTF-8 encoded on the wire (e.g., `3 <Q>`, `5 <AWQ>`, `6 <R+01>`, `15 de W0TRM <R+06>`, `25 de WX5OKE <R+06> <S:VEAB>`, `394 [1]\n...`).
  - **Empirical Unicode Proof (`KH7JF` & `KD6HWZ`)**: Live `KH7JF` `<INFO>` contained two `°` degree signs (`U+00B0`, 2 UTF-8 bytes each = `226` UTF-8 bytes) and was sent by Windows VarAC with prefix **`224`** (`224` UTF-16 code units). Conversely, sending a UTF-8 byte prefix (`64`) on an em-dash `—` (`U+2014`, 3 UTF-8 bytes, 1 UTF-16 code unit → `62` UTF-16 units) froze Windows VarAC (`KD6HWZ`) in RX mode waiting forever for 2 nonexistent characters (`62 / 64`). `frame_wire_payload()`, `_unwrap_length_prefixed_frames()`, and `StreamReassembler._buffer_split_wire_frames_text()` all measure exact UTF-16 code units (`len(s.encode("utf-16-le")) // 2`), and the default `away_message` uses plain ASCII `-`.
  - Across 10+ live 20 m Windows VarAC v16.1.0 captures (`W0TRM`, `WX5OKE`, `KK6QMS`, `KW9Q`, `KD6HWZ`, `N9PMI`, `K9AHO`, `VO1CBL`, `N9HEL`, `KH7JF`), plain callsigns always format as **`de <CALL>`** (`de<FC:...>` is reserved for compound callsigns like `K1ABC/P`), outgoing callers send compact **`de <CALL> <R±XX>`** (without `<S:...>`, `<AWAY>`, `<AWQ>`, `<VW>`, or `<VMR>`), and responders advertise **`de <CALL> <R±XX> <S:...>`**. Emitting spurious `<VW> <VMR>` tags prior to `<SM>` caused remote unattended Windows VarAC gateways (`KD6HWZ`, `N9PMI`, `WX5OKE`) to stop replying.
  - On Calling Frequency (`Slot 0`), Windows VarAC peers evaluate `StartsWith("<Q>")` to determine CAT QSY capability, so `xarac` prepends standalone **`3 <Q>`** on CF; once already QSY'd off Calling Frequency (e.g., `Slot +1`), `3 <Q>` is omitted to match live callers (`W0TRM`, `KK6QMS`, `KW9Q`) and save an extra VARA turnaround.
  - Multi-packet responses such as `394`-unit `<LHR>` Last Heard tables (`[1]\n...`), `1135`-unit `<BL:...>` BBS catalogs, and Unicode-containing `<INFO>`/`<SM>` frames decode split UTF-8 byte sequences first (`last_utf8_arr`) and buffer in `StreamReassembler` until the full declared UTF-16 code-unit count arrives.

### 1.8 Responder-First Turn Order (`30 s` + `10 s` Active-RX Grace) & `-T` Ping (`KL7QR-T`)

- **Observed on Air**:
  - On outgoing connects (both normal QSOs and `-T` Pings), transmitting immediately upon `CONNECTED` collides with the called station's opening greeting and triggers VARA `Break` turnaround penalties.
  - On `xara`, TX buffer drain emits **`BUFFER 0`** (rather than only `BUFFEREMPTY`).
- **`xarac` Implementation**:
  - Outgoing normal connects wait quietly up to `30.0 s` plus up to `10.0 s` active-RX grace deferral (`BUSY ON` or recent `SN`/`BITRATE`) before sending a fallback handshake.
  - Outgoing `-T` Pings (`KL7QR-T`) wait up to `30.0 s` for the responder's `<R±XX>`, send one compact reply (without `<Q>`), and auto-disconnect on `BUFFER 0`.
  - Both `BUFFER 0` and `BUFFEREMPTY` advance `in_queue`, signal QSY buffer drain, and finish Ping auto-disconnect.

### 1.9 Single-Frame VarAC v16.1.0 VMail (`<SM><SBJ:...><MSG:...>` → `<SMR>`)

- **Observed on Air**: Live two-way VMail exchange with Clifford (`KK6QMS`) captured real Windows VarAC v16.1.0 VMail framing verbatim:
  - `134 <SM><SBJ:great sig><MSG:Good signal from you here in So Cal.\r\n73 de Clifford>`
  - Delivered in a single `<SM>` frame (NOT legacy multi-frame `<VM:>` / `<VMA>` / `<VMB:>` / `<VME>` / `<VMOK>`), with `\r\n` multiline bodies that may contain literal `>` characters inside `<MSG:...>`, optional `<TO:>`/`<FRM:>`/`<VIA:>` tags for parked relays, and confirmed by **`5 <SMR>`** (`<SMJ>` / `<SMF>` / `<SMFP>` on rejection/failure).
  - **Email Gateway VMail (`<SM><TME:...><TO:...><SBJ:...><MSG:...><EG>` → `5 <SMR>` → `4 <ER>`)**: Captured verbatim on 20m Slot +1 (`W0TRM <-> WX5OKE` & `VO1CBL` on SEEN Saturday):
    - `149 <SM><TME:2026-11-28 17:45:51><TO:TOM@DENVERTOM.COM,SEENSATURDAY@GMAIL.COM><SBJ:SEEN Saturday Check-In><MSG:W0TRM, Tom, Aurora, Arapahoe, CO (HF)><EG>`
    - Crucially, **`<EG>` MUST trail *after* `<MSG:...>`** (placing `<EG>` or `<RE:>` before `<SBJ:>` caused Windows VarAC gateways `KD6HWZ` and `N9PMI` to ignore the frame), `<TME:YYYY-MM-DD HH:MM:SS>` carries the UTC creation timestamp (also verified live in relayed VMail `DL4VCW -> VO1CBL`), `<TO:...>` accepts single or comma-separated recipient email addresses, and `<EGA>` replies with the plain gateway email address (`25 trinitybayradio@gmail.com`, no `<EG:>` wrapper).
    - **Two-Step Gateway Confirmation**: The gateway immediately acknowledges RF receipt with **`5 <SMR>`**, then relays via SMTP and replies **`4 <ER>`** (`tag_email_delivery_succeeded`) or **`4 <EF>`** (`tag_email_delivery_failed`) — or combined as `29 de VO1CBL <R-15>\r\n<SMR>\r\n<ER>`.
- **`xarac` Implementation**: Outbound direct VMails transmit `<SM><SBJ:...><MSG:...>` (confirmed on `<SMR>`), parked VMails transmit `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:...><FRM:...><SBJ:...><MSG:...>`, and Email Gateway VMails transmit `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:<recipient_email>><SBJ:...><MSG:...><EG>[<RA>][<RE:<reply_to>>]` (keeping Outbox pending across `<SMR>` until `<ER>` confirms SMTP delivery, or leaving in Outbox on `<EF>`/`<EJ>`/`<SMJ>`/`<SMF>`/`<SMFP>`). Inbound parser isolates complete length-prefixed frames and closes `<MSG:...>` cleanly before trailing `de <CALL> <R±XX>` / `de<FC:...>` handshakes and single-letter tags (`<U>`, `<Q>`, `<S:...>`, `<R±XX>`) — verified against live combined frames such as `195 <QSYR>\r\n<SM>...<MSG:...>\r\nde KD6HWZ <R+11> <S:VEA>` — while preserving literal `>` inside VMail bodies. Inbound `<SM>` auto-pickup defers its post-VMail idle disconnect timer until `BUFFER 0` confirms `<SMR>` drained on air so back-to-back multi-VMail batches complete cleanly.

### 1.10 Live-Verified `<BL:...>` BBS Catalog & `<SF:...>` / `<SFB>` `.VarAC_gzip` + Base64 + MD5 File Transfers

- **Observed on Air**: Live off-CF BBS downloads from `N5YYF` and `K9AHO` (`26`-file `1135 B` catalog + byte-exact `209 B` `NTXNVIS-INFO.TXT` download) revealed the real v16.1.0 BBS and file wire formats:
  - **BBS Catalog (`<BL:...>`)**: `\r\n`-delimited `filename|YYYY-MM-DD|size` lines (with interior spaces permitted in filenames, e.g. `VarAC Academy Is more than a cert.txt|2026-02-18|3847`), and empty sentinel **`12 <BL:No file>`** (`N9HEL`, parsed as `[]` rather than a bogus row).
  - **File Offer (`<SF:...>`)**: Pipe-delimited `<SF:<filename>[.VarAC_gzip]|<size>|<md5>>` (e.g., `69 <SF:NTXNVIS-INFO.TXT.VarAC_gzip|169|03EC2861A78AF23F0B5B48EDD1714BEA>`), replacing comma-delimited `<SF:name,size,offset>` (which remains accepted on RX).
  - **File Data (`<SFB>`)**: Length-prefixed Base64 chunks (`93 <SFB><88-char base64>`) split across VARA packets, followed by MD5 checksum verification, bomb-protected `.VarAC_gzip` decompression, and `<SFOK>` (or `<SFFA>` on mismatch).

### 1.11 Live-Verified `<INFO>` Station Profile Format (`KH7JF`)

- **Observed on Air**: Querying `<INFO>` against live Windows peer `KH7JF` returned `<NAME:Jeff><QTH:...><LOC:...><EM:...>` (using `<NAME:>`, not `<N:>`) followed by `\r\n`-separated plain-text `RIG:`, `PWR:`, `ANT:`, `AGE:`, `PROFESSION:`, and `HOBBIES:` lines.
- **`xarac` Implementation**: Both TX (`build_station_profile_tags()`) and RX parsing support `<NAME:>` (plus legacy `<N:>`) and plain-text `RIG:`/`PWR:`/`ANT:`/`AGE:`/`PROFESSION:`/`HOBBIES:` detail lines, populating `contact` and `[STATION INFO]`.

### 1.12 Live-Verified `<IE>` (*Idle Time Exceeded*) & `<SQ>` (*Service Inquiry*)

- **Observed on Air**: `KD6HWZ` closed an idle link with `4 <IE>` (*Idle Time Exceeded*), while `N9HEL` (`<S:VEABC>`), `WB8SKP` (`<S:VB>`), and `WJ9H` (`<S:VEAB>`) answered `4 <SQ>` (*Service Inquiry*) immediately. Both are parsed, logged, and handled automatically.

### 1.13 Authentic `0x02` 20-Byte Compact Beacons (`20`/`21` + `'A'..'P'`) & Numeric-Slot CQs

- **Observed on Air**: Analysis of **2,274 live-captured 20 m Windows `0x02` compact beacons** proved the exact 20-byte structure:
  - `2<scan:0|1><flag:A..P><GRID6_UPPER><CALL11>` (e.g., `"20OCN86RXK7NGS      "`, transmitted by `xara` as `tx c47 L2x1 unproto`).
  - Byte `0` = `'2'`; Byte `1` = `'0'` (idle) or `'1'` (scanning); Byte `2` = `chr(0x41 + bitmask)` (`'A'`..`'P'`), where `0x01`=EmComm, `0x02`=VMail Parking, `0x04`=Email/AI Gateway, `0x08`=BBS.
  - Using an old `00^...` header previously caused false `[EmComm]` tags on 100% of decoded normal beacons!
- **Compact Numeric-Slot CQs**: Live captures (`KD0REX` `202DM79OPKD0REX`, `KK1LL` `111EM95MIKK1LL  PLAY`, `KB4D` `101FM05LAKB4D   PLAY`) revealed the 20-byte numeric-slot CQ layout `<bw:1|2|3><slot:01..30|-1..-9><GRID6><CALL7><TAG4>`, now decoded with exact bandwidth, slot, and CQ tag while silently rejecting non-printable RF noise bursts.

### 1.14 KISS Command `0x01` (7-Char AX.25 Long) Required for Path Finder & Unconnected UI Frames

- **Observed on Air**: Windows VarAC v16.1.0 completely ignores standard 6-char AX.25 (`0x00`) Path Finder frames. Switching outbound KISS frames (`^<TARGET>`, broadcasts, `<SMP>`/`<SMU>`, `<EC>`, CQs) to **KISS Command `0x01` (`KISS_AX25_LONG_CMD`, 7-char callsigns)** immediately produced **5 live Windows VarAC replies for `^N3MEL`** (`AD0BF` `~44F0`, `K5CG` `~34F1`, `WB7OND` `~41F1`, `KG7SDB` `~49F1`, plus direct target `N3MEL` `«R-04»`) and **5 live replies for `^KL7QR`** (`K7OSW` `~40F2`, `KD6HWZ` `~50F0`, `WX5OKE` `~54F0`, `KC0TAF` `~39F0`, `N4WXI` `~52F0`)!
- **Reply Formats Decoded**:
  - Relay reply: `~<SNR+50:02d><BAND_CHAR><AGE_HOURS>` (where `A`=`160m` .. `F`=`20m` .. `M`=`70cm`, e.g., `~44F0` = `-6 dB`, `20m`, `<1 h` ago).
  - Direct target reply: `«R±XX»` (e.g., `«R-04»` when the target station itself hears `^<TARGET>`).
  - Urgent relay notify: `<SMU>` (observed live `KI5PEC -> N3MEL`) classified alongside `<SMP>` as `RELAY_NOTIFY`.

### 1.15 Single PTT Ownership (`xara --ptt rigctld:...` vs `RIGCTLD_PTT_ENABLED=false`)

- **Observed on Air**: Running `xara --ptt rigctld:127.0.0.1:<port> --ptt-lead-ms 140` while `xarac` also sent `T 1` / `T 0` on `PTT ON` / `PTT OFF` caused dual-PTT contention and `rigctld` timeouts. Defaulting `RIGCTLD_PTT_ENABLED=false` lets `xara` exclusively control hardware PTT while `xarac` mirrors `PTT ON`/`PTT OFF` telemetry and runs pre-TX mode/passband drift checks cleanly before TX starts.

### 1.16 P2P Typing Indicator (`4 &IT&`) HF TX Flood & Leaked CF `0x21` Binary RX Guard (`K7SPY`)

- **Observed on Air**: Live 20 m QSO forensics against `K7SPY` (`2026-11-28`, `L2` `41 bps` on Calling Frequency) revealed two hazards:
  1. Sending `4 &IT&` (*I'm Typing*) on every browser keystroke queued ~40× redundant typing frames (`240+` wire bytes), completely starving the operator's real chat reply at `41 bps`.
  2. During an `L5 → L2` ARQ retry on Calling Frequency, a third-party 19-byte `0x21` 7-bit-packed KISS Generic beacon frame leaked onto `:8301` (`!d\Iգ.cz4 @` plus dangling UTF-8 lead bytes), polluting `station_stream` with garbled chat and risking corrupting the next legitimate UTF-8 frame.
- **`xarac` Implementation** (`src/xarac/session_engine.py`, `ui/app.js`):
  - Both UI (`notifyTyping()`) and backend (`send_typing_indicator()`) enforce a **`15 s` cooldown** and skip `&IT&` completely whenever `tx_buffer_bytes > 0` or the outgoing queue is occupied.
  - `_is_corrupt_binary_rx_text()` / `_drop_corrupt_binary_rx_if_detected()` drops leaked non-UTF8/control-byte frames on `:8301`, clears stray `last_utf8_arr` continuation bytes, and logs `[MODEM RX DROPPED]` strictly to operational `datastream` without polluting `station_stream` or triggering Away auto-replies.

### 1.17 Interactive Auto-Accept QSY (`N1AMD` `7 <Q:225>`), `<QSYR>` Priority, Early Peer-Jump Follow-Through & Clear-Slot `<AWQ>` Selection

- **Observed on Air**: During live interactive QSOs on CF (`N1AMD` proposing `7 <Q:225>` → `Slot +3`), interactive partners wait on CF for `6 <QSYR>` before retuning (unlike `<AWQ>` responders who jump right after `BUFFER 0` and send `<QSYR>` on the working slot). Live FT-991 captures against `KD6HWZ` and `W7RWH` (`2026-12-09`/`10`) further showed that when `away_auto_qsy` was disabled while `away_enabled` was active, queueing `<QSYR>` behind `3 <Q>` and a welcome message delayed `<QSYR>` by `49–79 s` while Windows VarAC jumped off CF within `~5–10 s` of `<Q:N>` and went silent on CF until its own fallback fired.
- **`xarac` Implementation** (`src/xarac/config.py`, `src/xarac/session_engine.py`, `ui/app.js`):
  - `away_auto_qsy: bool = True` and `auto_accept_qsy: bool = True` are both enabled by default (configurable in Settings Tab 1). On incoming QSY acceptance (`respond_qsy(True, auto_qsy=False)`), `xarac` drops unsent CF `3 <Q>` frames, defers unsent welcome text until after QSY settles/falls back, prioritizes `6 <QSYR>` at the head of `in_queue`, and follows the peer to the working slot immediately (`_qsy_incoming_peer_jump_timeout_sec = 14.0 s`) if zero peer RX arrives while waiting for `BUFFER 0` on CF (instead of stalling for `60 s`), while otherwise running the `6.0 s` / `15.0 s` quiet settle window and preserving `auto_qsy=True` precedence when `<AWQ>` was advertised.
  - When calling an `<AWQ>` station on CF (for normal chat as well as VMails), `_pick_clear_qsy_slot()` queries recent 3-minute `cqframe` rows (checking both `slot` and off-CF `frequency`, offloaded via `asyncio.to_thread`) and automatically proposes the lowest clear working slot (`+1..+N`, then `-1..-N`).
  - Live QSY progress (`session.qsy_state`: `idle` / `invitation` / `proposing` / `waiting_tx` / `settling` / `verifying` + `qsy_update` WebSocket events) drives a zero-flicker cached UI banner and clean inline `station_stream` status cards.

### 1.18 Live-Verified `<AWQ>\r\n<VW>`, Symmetric `<VW>` & 30-Minute `<SMP>` Relay Pacing (20.8 h Passive Study)

- **Observed on Air**: A 20.8-hour passive `xara-monitor` study on 20 m and 40 m across 10 live Windows/macOS VarAC relays (`VO1CBL`, `W0TRM`, `KD0REX`, `K9AHO`, `W4JBB`, `N1ZZZ`, `N9MEC`, `KD6HWZ`, `W0KDE`, `K0RVW`) established exact relay handoff and notification timing:
  - **KISS `<SMP>` & Path Finder (`^TARGET`)**: `21/21` `<SMP>` frames (`23 B`, `KISS cmd 0x01`, `0x60`/`0x61`, `0x03 0xF0`, `<SMP>`) and Path Finder queries (`^CT2GXK`, `^N9GVD`) matched `xarac`'s encoders bit-for-bit.
  - **30-Minute Per-Recipient `<SMP>` Throttle & Polite Reaction Delay**: Across `n = 26` repeat intervals, live relays enforced a strict **30-minute (`1800 s`)** cooldown (`min = 29.58 min`, `median = 30.38 min`), triggered on **both** `BEACON` and native `CQFRAME` frames, and waited **`11.6–21.7 s`** (`35–36 s` when CF busy) before transmitting `<SMP>`.
  - **Combined `11 <AWQ>\r\n<VW>` & Symmetric `<VW>` (*VMail Waiting*)**: Away+Auto-QSY relays holding waiting mail (`VO1CBL`) greeted incoming callers (`KB6CIO`) with **`11 <AWQ>\r\n<VW>`** on CF, prompting immediate off-CF QSY (`7 <Q:-75>`), while callers holding outbound VMails (`KD6HWZ`, `K0RVW`, `N1ZZZ`) sent `4 <VW>`.
- **`xarac` Implementation** (`src/xarac/{vmail_engine,session_engine,vmail_automator}.py`):
  - `_should_defer_awq_handshake()` accepts `"vmail_waiting"` and banner/leftover `"plain_text"` alongside `<AWQ>` (while suppressing CF Away auto-replies), and `_maybe_auto_propose_awq_qsy()` also handles split `5 <AWQ>` → `4 <VW>` or late `<AWQ>` packets on CF so callers always auto-QSY off Calling Frequency via `_pick_clear_qsy_slot()` (also used for outbound waiting VMails instead of hardcoding Slot `+1`).
  - Incoming Away+Auto-QSY connections emit **`11 <AWQ>\r\n<VW>`** when waiting VMails exist for the caller (and `5 <AWQ>` otherwise), deferring `<SM>` delivery until off CF.
  - Incoming `<VW>` logs `[VMAIL WAITING]`, emits `vmail_waiting`, and extends `VMailAutomator`'s pickup wait timer (`90 s`) without prematurely flushing CF deferral. During outgoing VMail pickup/delivery (or `<VW>` with `auto_accept_qsy=True`) against non-`<AWQ>` peers advertising `3 <Q>` on CF, `xarac` schedules a clear-slot QSY proposal after a `10.0 s` grace window (`_schedule_vmail_cf_qsy_proposal()`), cancelling and suppressing it cleanly if the partner initiates QSY or transmits `<SM>` directly on CF.
  - Operator activity during an active automated VMail session (sending chat, typing `&IT&`, reacting, sending files, or proposing manual QSY) triggers `_note_operator_takeover()` → `VMailAutomationController.on_operator_takeover()`, cancelling automated disconnect timers so the live QSO continues uninterrupted without marking VMail delivery jobs failed.
  - `check_and_build_relay_notification()` defaults to **`1800 s` (30 min)**, triggers on both KISS `BEACON`/`CQ` and native VARA `CQFRAME`, and dispatches via a non-blocking polite `5.0 s` + LBT (`wait_for_channel_clear`) idle/CF-guarded task with automatic throttle rollback on pre-TX abort.

---

## 2. Verified `<AWQ>` Direct QSY & `4 <TL>` Sequence Diagram

```mermaid
sequenceDiagram
    participant Caller as xarac (Caller)
    participant Modem as xara Modem
    participant Rig as rigctld VFO
    participant Peer as Remote Peer (AWQ)

    Note over Caller,Peer: Connect on Calling Frequency (14.105000 MHz, BW500) after 1.0s post-BUSY OFF LBT settle
    Caller->>Modem: CONNECT K7NGS K9AHO
    Modem-->>Caller: CONNECTED K7NGS K9AHO NARROW
    Note over Caller: Responder-first wait (30s + 10s active-RX grace)
    Peer-->>Modem: 5 <AWQ> (or 29 de KK6QMS <R+02> <S:V> + <AWQ>)
    Modem-->>Caller: DATA RX: 5 <AWQ>
    Note over Caller: Defer handshake (+ waiting <SM> VMail) off CF!
    Caller->>Modem: 6 <Q:75> (+750 Hz signed decahertz, no '+' sign)
    Modem->>Peer: RF Frame (6 <Q:75>)
    Modem-->>Caller: BUFFER 0 (queue-aware 60s L1 budget)
    Note over Caller: Hold CF for 6.0s continuous PTT OFF / RX silence (15.0s cap) so c50/c21 ACK & L1-L6 RX frames complete
    Note over Peer: Jumps to 14.105750 MHz immediately after c50/c21 ACK
    Caller->>Rig: F 14105750 (preserve active BW500, NO mid-link BW command)
    Note over Caller: 1.0s post-retune confirmation deadband + 1.5s rig settle + arm 35s safety fallback timer
    Caller->>Modem: 4 <TL> (Test Link) + deferred 15 de K7NGS <R+02> (+ waiting <SM>)
    Peer-->>Modem: 6 <QSYR> + 24 de K9AHO <R-04> <S:VEAB>
    Modem-->>Caller: DATA RX: 6 <QSYR>
    Note over Caller: [QSY CONFIRMED] — cancel 35s fallback timer, chat / BBS / VMail / files proceed off CF
    Note over Caller,Peer: On [DISC]: send 5 <END> + DISCONNECT, hold 14.105750 MHz until xara emits DISCONNECTED (45s fallback), then return to CF
```

---

## 3. `xara` Modem TCP Control Protocol (`:8300`)

### 3.1 Commands Sent (`xarac` → `xara`)

- `MYCALL <CALLSIGN> <CALLSIGN>-T` — Registers primary callsign and automated Ping (`-T`) tactical SSID.
- `PUBLIC ON` — Enables public broadcast/beacon reception.
- `CWID ON` — Enables station CW identification where supported.
- `COMPRESSION TEXT` — Configures VARA text compression mode.
- `LISTEN ON` — Enables incoming P2P connection listening.
- `CHAT ON` — Keeps conversational ARQ link open on empty TX buffer.
- `IGNOREKISSDCD ON` — Optional command sent when `ignore_dcd` is enabled.
- `BW500` / `BW2300` / `BW2750` — Sets VARA channel bandwidth **only when `link_state != "CONNECTED"`** (`XaraModemClient.set_bandwidth()` blocks invalid mid-link `BW` changes).
- `CONNECT <MYCALL> <DESTCALL> [VIA <DIGI>]` — Initiates a P2P ARQ link (`<DEST>-T` for Ping) after Listen-Before-Transmit `wait_for_channel_clear()` (`12.0 s` wait + continuous `1.0 s` post-`BUSY OFF` settle when `control_connected` and `not ignore_dcd`).
- `DISCONNECT` — Gracefully closes the active P2P link. While live-connected, `disconnect_session()` cancels pending QSY tasks, sends `5 <END>` + `DISCONNECT`, and holds the working slot until `xara` emits `DISCONNECTED` (`45 s` safety fallback).
- `ABORT` — Immediately aborts the active link and flushes pending TX state.
- `CLEANTXBUFFER` — Flushes the outgoing `xara` transmit buffer (used by `[CLR (MAB)]`).

### 3.2 Asynchronous Events Parsed (`xara` → `xarac`)

- `PTT ON` / `PTT OFF` — Updates TX/RX telemetry LEDs, pauses background `rigctld` polling during TX, and drives QSY turnaround detection (`_ptt_on_event` / `_ptt_off_event`). Hardware PTT (`T 1` / `T 0`) is left to `xara` (`--ptt rigctld:...`) by default (`rigctld_ptt_enabled: false`).
- `CONNECTED <SRC> <DEST> [VIA <DIGI>] [BW|NARROW|WIDE]` — Establishes the P2P link (`NARROW` = `500 Hz`, `WIDE` = `2300 Hz`), creates a QSO record in SQLite, and applies responder-first turn order.
- `DISCONNECTED` — Finalizes the QSO in SQLite, runs `_should_auto_log_qso()` (auto-logging to Wavelog only if `grid_buster_auto_log_on_disconnect=True`, live modem, non-Ping, non-Away, and two-way interactive chat), cancels active QSY/handshake/disconnect timers, resets `pending_qsy_offer_hz` / `pending_qsy_offer_direction`, and returns to Calling Frequency (`BW500`) if `auto_return_cf_on_disconnect` is enabled.
- `BUFFER <BYTES>` / `BUFFER 0` / `BUFFEREMPTY` / `CLEANTXBUFFER BUFFEREMPTY` — Tracks TX buffer drain; `BUFFER 0` and `BUFFEREMPTY` advance `in_queue`, reset/complete queue-aware QSY buffer waits, confirm post-QSY RF activity, and auto-disconnect completed Ping (`-T`) sessions.
- `SN <SNR_DB>` — Records floating-point RX SNR samples (`qso_snr_report`), triggers `_rx_activity_event`, and confirms post-QSY RF activity.
- `BITRATE (<LEVEL>) <BPS> BPS [RX|TX]` — Updates VARA speed level (`L1`–`L13`), bps gauge, triggers `_rx_activity_event` on `RX`, and confirms post-QSY RF activity.
- `CQFRAME <CALLSIGN> <BW>` — Logs incoming VARA native CQ frames to `cqframe` and DataStream.
- `BUSY ON` / `BUSY OFF` — Updates channel busy indicator for Connect LBT (`1.0 s` post-`BUSY OFF` settle), active-RX handshake deferral, Slot Sniffer, and Scanner hold.
- `WRONG` — Logged as a warning, emits `modem_wrong`, and if `link_state == "CONNECTING"` immediately reverts to `"DISCONNECTED"` and clears `outgoing_ping`.
- `IAMALIVE` — Keepalive heartbeat.

---

## 4. Connected P2P Data Stream Framing & Wire Tags (`:8301`)

### 4.1 `<utf16_len> <payload>` (.NET `String.Length`) Wire Framing & Reassembly

- Outbound text control and chat payloads are framed via `frame_wire_payload()` (`src/xarac/protocol_tags.py`) as `<utf16_len> <payload>` using .NET UTF-16 code-unit length (`len(payload.encode("utf-16-le")) // 2`, matching Windows VarAC v16.1.0 on both ASCII and Unicode strings such as `224 <NAME:Jeff>...21°...158°...` and `62 ...—...`).
- Live `:8301` writes are guarded against `link_state != "CONNECTED"` (`HTTP 400` across connected-only REST endpoints) so disconnected commands never leak stale frames into future sessions.
- Inbound chunks pass through `StreamReassembler` (`src/xarac/stream_reassembler.py`), which preserves incomplete trailing multi-byte UTF-8 sequences (`last_utf8_arr`) prior to buffering split `<utf16_len> <payload>` tag/table frames (including `[1]\n...` `<LHR>` tables, `<BL:...>` catalogs, and Unicode `<INFO>`/`<SM>` frames), and demultiplexes both VarAC v16.1.0 length-prefixed Base64 `<SFB>` chunks (`93 <SFB><base64>`) and legacy raw binary `<SFB><bytes>` chunks.

### 4.2 Handshake, Turn Order & Ping (`-T`)

| Wire Tag / Sequence | Meaning & Behavior |
| :--- | :--- |
| `[3 <Q>]` + `de <CALL> <R±XX> [<S:ABCEV>]` | **VarAC v16.1.0 Handshake**: Outgoing callers send compact `de <CALL> <R±XX>` (`de<FC:...>` reserved for compound callsigns; standalone `3 <Q>` prepended on Calling Frequency and omitted once already off CF, with no `<S:...>`, `<AWAY>`, `<AWQ>`, `<VW>`, or `<VMR>`). Responders advertise `de <CALL> <R±XX> <S:...>` (`A`=AI, `B`=BBS, `C`=Cluster, `E`=Email GW, `V`=VMail Parking). |
| **Responder-First Turn Order & Direct `<AWQ>` CF QSY** | Outgoing connects wait quietly for the called station's greeting (`30 s` fallback + up to `10 s` active-RX grace deferral). Against `<AWQ>` peers on CF (standalone `5 <AWQ>` or combined `...<S:V>\r\n<AWQ>`), `xarac` defers its handshake (and any waiting `<SM>` VMail) off CF, auto-proposes `6 <Q:75>` (`Slot +1`) when VMails are waiting, and flushes `4 <TL>` + `de <CALL> <R±XX>` + waiting `<SM>` on the working slot. Non-`<AWQ>` greetings on CF reply immediately with `3 <Q>` + `de <CALL> <R±XX>` before queuing `<SM>`. Incoming connections reply immediately (`5 <AWQ>` when Away + Auto-QSY is enabled, otherwise `de <CALL> <R±XX> <S:...>` + `3 <Q>`). |
| **Ping (`<CALL>-T`)** | Connects to `<DEST>-T`, waits (`30 s` timeout) for remote `<R±XX>`, sends one compact handshake reply (without `<Q>`), and auto-disconnects on `BUFFER 0`. Incoming `-T` Ping sends `<R±XX>` immediately and disconnects on `BUFFER 0`. |
| `<AWAY>` / `<AWQ>` | **Away / Away + Auto-QSY**: Advertises unattended mode (`5 <AWQ>` indicates automatic QSY acceptance off the Calling Frequency). |
| `<VER:V16.1.0;VARA HF v4.8.9>` / `<VER>` | **Version Report / Request**. |
| `<END>` / `<IE>` | **Session Close Markers**: `<END>` signals graceful end-of-session prior to `DISCONNECT`; `<IE>` (*Idle Time Exceeded*) logs a peer-initiated idle timeout cleanly in DataStream. |

### 4.3 Chat, 2-Stage Queue, Reactions & SNR

| Wire Tag | Meaning & Format |
| :--- | :--- |
| `<utf8_byte_len> <text>` | **Regular P2P Chat Message (Live-Verified Windows VarAC v16.1.0)**: Transmits macro-expanded plain UTF-8 text without a `<C:...>` wrapper (verified verbatim on 20 m against `KD6HWZ` and `CO2DC`, e.g., `111 Good morning Dan...`, `7 Hi Jose`). Inbound RX continues to parse both plain text and `<C:...>` tags. |
| `<C:id=<id>,re=<parent>\|<text>>` | **Threaded Reply Chat (`tag_reply_chat`)**: Used strictly when replying to a specific `chat_id` (`reply_on_chat_id` set). |
| `&IT&` | **Throttled Typing Indicator**: Signals remote operator is actively typing in the composer, rate-limited to at most once per `15 s` and skipped whenever `tx_buffer_bytes > 0` or the outgoing queue is busy so rapid keystrokes never starve real HF messages. |
| `&L<chat_id>:<reaction>` | **Emoji / Gesture Reaction**: Attaches reaction emoji or Unicode hex ID to a chat message. |
| `<MAB>` | **Message Aborted**: Sent after `CLEANTXBUFFER` when aborting `CURRENTLY SENDING`. |
| `<CWM>` | **Clear Watermark**: Clears partner's visual unread divider. |
| `<SR>` / `<SQ>` / `<VSI>` / `<VSIR>` / `<VSIJ>` / `<VSS>` | **Signal Report, Service Inquiry & Verbose SNR**: Request SNR (`<SR>`), query advertised services (`<SQ>` → `<S:...>`), invite (`<VSI>`), accept (`<VSIR>`), reject (`<VSIJ>`), or stop (`<VSS>`) 1-minute verbose SNR reports. |

### 4.4 QSY & Slot Negotiation

| Wire Tag | Meaning & Format |
| :--- | :--- |
| `<Q:N>` / `<Q:-N>` | **Signed Decahertz QSY Request (`10 Hz` units, no `+` sign)**: Default outbound format whenever `delta_hz != 0` and divisible by 10 (`+750 Hz` → `6 <Q:75>`, `-750 Hz` → `7 <Q:-75>`, `+1500 Hz` → `7 <Q:150>`, `+2250 Hz` → `7 <Q:225>`, `+3000 Hz` → `7 <Q:300>`). Inbound `<Q:N>` decodes as `current_freq_hz + (N * 10)`. Diagnostic overrides (`hz`, `slot`, `qf`, `qsyu`, `qsyd`, `qsyi`, `legacy`) remain available. |
| `<QSYU>` / `<QSYD>` | **Step QSY Up / QSY Down (±750 Hz)**: Directional single-slot QSY invitations (`direction="qsyu"` / `"qsyd"`). |
| `<QF:{freq}>` / `<QSYI:{freq}>` / `<QSYF>{freq}</QSYF>` | **Explicit Frequency QSY Request**: Fallback for non-10 Hz-aligned targets, or explicit `direction="qf"` / `"qsyi"` / `"legacy"`. |
| `<QSYR>` / `<QSYR:{freq}>` & **`<AWQ>` Auto-Retune** | **QSY Ready / Accepted & Immediate `<AWQ>` Handover**: `<AWQ>` peers retune immediately after `BUFFER 0` (`c50`/`c21`) and send `6 <QSYR>` on the new working slot; caller holds CF for `BUFFER 0` (`60 s` queue-aware L1 budget) + `6.0 s` continuous `PTT OFF`/RX silence (`15.0 s` cap) before retuning, with a `1.0 s` post-retune confirmation deadband. Non-`<AWQ>` interactive peers exchange prioritized `<QSYR>` on CF prior to retuning (with `14.0 s` early peer-jump follow-through if the peer goes silent after `<Q:N>`). |
| `<QSYJ>` / `<QJO>` | **QSY Rejected / Out-of-Range**: Declines the QSY proposal (`<QJO>` beyond `allowed_qsy_range_hz`) and cancels any pending `<AWQ>` retune task immediately. |
| `<TL>` | **Test Link Continuity Probe (`4 <TL>`)**: Sent by caller on the new working slot after `1.5 s` rig settle; confirms continuity and cancels the `35 s` safety fallback timer. |

### 4.5 File Transfer (`<SF:>`/`<SFB>`) & Sandboxed BBS (`<BLR>`/`<BG:>`)

| Wire Tag | Meaning & Format |
| :--- | :--- |
| `<SFI>` | **Selecting File Indicator**: Notifies partner that the file chooser is open. |
| `<SF:<name>[.VarAC_gzip]\|<size>\|<md5>>` | **File & Visual QSL Card Offer Header (VarAC v16.1.0)**: Blocked on Calling Frequency (`Slot 0`). Verified live against `N5YYF` and `K9AHO`. Compact browser-`<canvas>` JPEG QSL cards (`480×300`, ~5–8 KB, `is_inline_image=True`) transfer uncompressed as `.jpg` so Windows VarAC v16 renders them **inline** in chat; SVG QSL cards (`is_inline_image=False`) transfer as `.svg.VarAC_gzip` (~550 B). Legacy comma-delimited `<SF:<name>,<size>,<offset>>` remains accepted on RX. Triggers Incoming File Size Gate if `size > incoming_file_size_limit`. |
| `<SFRD>` / `<len> <SFB><base64>` / `<SFOK>` / `<SFFA>` / `<SFAB>` | **File Transfer Handshake, Base64 Data & Integrity**: Receiver ready (`<SFRD>`, emits `file_tx_streaming`), length-prefixed Base64 chunks (`93 <SFB><base64>` — or legacy raw binary `<SFB><bytes>`), MD5 verification + bomb-protected `.VarAC_gzip` decompression (`<SFOK>` emits `file_tx_complete` / `file_rx_complete`; `<SFFA>` or `<SFAB>` emits `file_tx_failed`). Outbound copies persist atomically under `/data/files/` for inline chat preview. |
| `<BLR>` / `<BL:f1\|YYYY-MM-DD\|sz\r\n...>` / `<BLJ>` | **BBS Catalog Request / Response / Reject**: Lists files strictly inside `/data/bbs` using `\r\n`-delimited `filename\|YYYY-MM-DD\|size` format (also accepts legacy `;`-delimited rows and treats `<BL:No file>` as `[]`). |
| `<BG:<filename>>` / `<BGJ>` | **BBS Download Request / Reject**: Sanitizes paths against traversal (`..`, `/`, `\`) while preserving safe interior spaces and initiates `<SF:...>` transfer. |

### 4.6 Store-and-Forward VMail & Remote Inquire / Peeking

| Wire Tag | Meaning & Format |
| :--- | :--- |
| `<VW>` / `<VMR>` | **Legacy VMail Waiting / Ready Tags** (accepted safely on RX for backward compatibility; omitted from outbound handshakes to match live Windows VarAC v16.1.0 stations). |
| `<SM>[<TME:...><TO:...>]<SBJ:<subject>><MSG:<body\r\n...>>[<EG>]` | **VarAC v16.1.0 Single-Frame VMail**: Supports multiline `\r\n` bodies, embedded `>` characters, optional `<TME:YYYY-MM-DD HH:MM:SS>`, `<TO:<call>>`, `<FRM:<call>>`, `<VIA:<call>>` (parked/relayed VMails), `<U>` (urgent), `<SMP>` / `<SMU>` headers, and Email Gateway framing `<SM><TME:YYYY-MM-DD HH:MM:SS><TO:<UPPER_EMAILS>><SBJ:...><MSG:...><EG>[<RA>][<RE:<reply_to>>]`. Legacy multi-frame `<VM:...>` / `<VMP:...>` + `<VMA>` + `<VMB:...><VME>` + `<VMOK>` remains accepted on RX. |
| `<SMR>` / `<SMJ>` / `<SMF>` / `<SMFP>` / `<ER>` / `<EF>` / `<EJ>` | **VMail & Email Gateway Delivery Confirmation / Reject**: Receiver replies `<SMR>` for station-to-station/parked VMails (`<SMJ>` / `<SMF>` / `<SMFP>` on reject/fail/parking disallowed). Email Gateways (`<S:E>`) reply **`<ER>`** (*Email delivery succeeded*) on SMTP success, **`<EF>`** (*Email delivery failed*) on SMTP error, or **`<EJ>`** if Email Gateway is disabled/rejected. |
| `<INFO>` / `<INFOJ>` | **Station Profile Inquiry**: Returns `<NAME:...><QTH:...><LOC:...><EM:...>` followed by `\r\n`-separated optional `<GPS:...>`, `RIG:`, `PWR:`, `ANT:`, `AGE:`, `PROFESSION:`, and `HOBBIES:` lines. |
| `<LOCR>` / `<GPSR>` / `<GPS:...>` | **Grid Locator & GPS Coordinates** inquiry/response. |
| `<LHR>` / `<LHC:CALL>` / `<LHE:...>` / `<LHCE:...>` / `<LHJ>` | **Last Heard Peeking**: All recent stations or specific callsign (including multi-packet `[1]\n...` Windows VarAC tables). |
| `<FSR>` / `<FSO:...>` / `<FSJ>` | **Frequency Schedule Peeking**. |
| `<VRP>` / `<VRP:...>` / `<VRPJ>` | **Parked VMail Delivery Status Peeking** (also handles plain `NO VMAILS`). |
| `<LCR>` / `<LC:...>` / `<LCJ>` / `<EGA>` / `<EG:...>` / `<CCR>` / `<CC:...>` | **EmComm Connections, Email Gateway Address & Cluster Status** peeking. |

### 4.7 HamPlay Interactive Mini-Games

| Wire Tag | Meaning & Format |
| :--- | :--- |
| `<P:TTT>` / `<P:C4>` | Invites peer to play **Tic-Tac-Toe** (`3×3`) or **Connect-4** (`7×6`) (blocked on Calling Frequency). |
| `<PR>` / `<PJ>` | Accepts or rejects the game invitation. |
| `<PM:<idx>>` | Synchronizes a deterministic board move (`0..8` for TTT, `0..41` for C4). |
| `<PE>` / `<PA>` | Requests rematch (`<PE>`) or aborts the game (`<PA>`). |

---

## 5. Unconnected AX.25 UI / KISS Protocol (`:8100`)

`src/xarac/kiss_engine.py` encodes and decodes all three VARA / `xara` KISS command frames:

1. **KISS Command `0x02` (`KISS_GENERIC_CMD`) — 20-Byte Compact Beacons & Numeric-Slot CQs**:
   - **Compact Beacons**: `2<scan:0|1><flag:A..P><GRID6_UPPER><CALL11>` (e.g., `"20OCN86RXK7NGS      "`), where `<flag> = chr(0x41 + bitmask)` (`'A'` = `0x41` base: `0x01`=EmComm, `0x02`=VMail Parking, `0x04`=Email/AI Gateway, `0x08`=BBS).
   - **Compact CQs**: Decodes both letter-slot CQs (`2B...` = Slot `+2`) and 20-byte numeric-slot CQs (`<bw:1|2|3><slot:01..30|-1..-9><GRID6><CALL7><TAG4>`, e.g., `111EM95MIKK1LL  PLAY` = 500 Hz CQ `PLAY` Slot `+11`, `202DM79OPKD0REX` = 2300 Hz Slot `+2`), discarding non-printable RF noise bursts.
2. **KISS Command `0x01` (`KISS_AX25_LONG_CMD`) — 7-Char Callsign AX.25 UI Frames (`0x03`, PID `0xF0`)**:
   - Used for **all** outbound and inbound VarAC v16.1.0 AX.25 UI frames:
     - **Path Finder Query**: `^<TARGET>` (`FROM -> ALL`).
     - **Path Finder Relay Reply**: `~<SNR+50:02d><BAND_CHAR><AGE_HOURS>` (`RELAY -> REQUESTER`, e.g., `~44F0` = `-6 dB`, `20m`, `<1 h`).
     - **Path Finder Direct Target Reply**: `«R±XX»` (`TARGET -> REQUESTER`, e.g., `«R-04»`).
     - **Broadcast**: Raw UTF-8 payload (`FROM -> TO [VIA DIGI]`).
     - **VMail Relay Notification**: `<SMP>` (parked) / `<SMU>` (urgent) payload (`FROM -> DEST`, 20-minute throttle per callsign).
     - **EmComm Check-In**: `<EC>` payload (`FROM -> ALL`).
     - **Slot-Encoded & Structured CQs**: Decodes `CQF1`..`CQFU` (`+1..+30`) and `CQ1`..`CQU` (`-1..-30`) plus structured `CQ|<CALL>|...` frames.
3. **KISS Command `0x00` (`KISS_DATA_CMD`) — Standard 6-Char AX.25 UI Compatibility**:
   - Supported on decode (`decode_ax25_ui_kiss()`) and via `encode_ax25_ui_kiss(..., long_call=False)` for legacy AX.25/APRS interoperability.
