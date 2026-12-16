/* XarAC Frontend Controller — Real-time WebSocket, Accessible Tooltips, Leaflet Map & Interactive Modals */

let appState = {};
let replyOnChatId = null;
let activeModalId = null;
let activeVmailFolderId = 1;
let activeVmailReadGuid = null;
let editingVmailGuid = null;
let vmailTemplatesCache = [];
let vmailFolderCache = new Map();
let vmailFolderListCache = [];
let shrunkPreviewCache = null;
let emcommFilterOnly = false;
let lastHeardCache = null;
let selectedChatPartner = null; // null = auto-select connected/latest, "" = All Station, "CALL" = specific partner
let chatClassicMode = false;
let stationConversationsCache = [];
let stationMessagesCache = [];
let lastDatastreamSearch = "";
let soundEnabled = true;
let desktopNotifyEnabled = false;
let audioCtx = null;
let wsConn = null;
let wsReconnectTimer = null;
let wsReconnectDelayMs = 1000;
let wsHasConnectedOnce = false;
let lastActivityPingMs = 0;
let manualAwaySuppressUntilMs = 0;
let lastTypingNotifyMs = 0;
const TYPING_NOTIFY_COOLDOWN_MS = 15000;
let lastFocusedBeforeModal = null;
let chatUserScrolledUp = false;
const BASE_DOC_TITLE = "XarAC v1.0 — Linux Amateur Radio Digital Console";

try {
  soundEnabled = localStorage.getItem("xarac_sound_enabled") !== "false";
  desktopNotifyEnabled = localStorage.getItem("xarac_desktop_notify") === "true";
} catch (_e) {
  // Ignore storage restrictions
}

// Accessible popover="hint" toggletip wiring & Safari beforetoggle fallback (per modern-web-guidance)
const _ownedHintTriggers = new WeakSet();

function initPopoverHintFallbacks() {
  try {
    const probe = document.createElement("div");
    probe.popover = "hint";
    if (probe.popover !== "hint") {
      document.addEventListener(
        "beforetoggle",
        (ev) => {
          const target = ev.target;
          if (!target || !target.id) return;
          const isToggletip =
            target.getAttribute("popover") === "hint" &&
            document.querySelector(`[popovertarget="${CSS.escape(target.id)}"]`);
          if (ev.newState === "open" && isToggletip) {
            target.popover = "auto";
          }
        },
        true
      );
    }
  } catch (_e) {
    // Older browsers without Popover API
  }

  document.addEventListener(
    "toggle",
    (ev) => {
      const pop = ev.target;
      if (!pop || !pop.id) return;
      const isOpen = ev.newState === "open";
      document.querySelectorAll(`[interestfor="${CSS.escape(pop.id)}"]`).forEach((trigger) => {
        if (_ownedHintTriggers.has(trigger)) {
          trigger.setAttribute("aria-expanded", String(isOpen));
        }
      });
    },
    true
  );
}

function wireAccessibleHints(root = document) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll("[interestfor]").forEach((trigger) => {
    const targetId = trigger.getAttribute("interestfor");
    if (!targetId) return;
    const hint = document.getElementById(targetId);
    if (!hint || hint.getAttribute("popover") !== "hint") return;
    if (!hint.hasAttribute("role")) {
      hint.setAttribute("role", "tooltip");
    }
    const isToggletip =
      trigger.getAttribute("popovertarget") === targetId ||
      trigger.getAttribute("commandfor") === targetId;
    if (isToggletip) {
      if (!trigger.hasAttribute("aria-expanded")) {
        trigger.setAttribute("aria-expanded", "false");
        _ownedHintTriggers.add(trigger);
      }
    } else if (!trigger.hasAttribute("aria-describedby")) {
      trigger.setAttribute("aria-describedby", targetId);
    }
  });
}

function announceSr(text) {
  const clean = String(text ?? "").trim();
  if (!clean) return;
  if (typeof document.ariaNotify === "function") {
    try {
      document.ariaNotify(clean);
      return;
    } catch {
      // Fallback to live region below
    }
  }
  const region = document.getElementById("sr-announcer");
  if (region) {
    region.textContent = "";
    setTimeout(() => {
      region.textContent = clean;
    }, 30);
  }
}

function showToast(msg, kind = "ok") {
  const c = document.getElementById("toast-container");
  if (!c) return;
  const text = String(msg ?? "");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  const span = document.createElement("span");
  span.textContent = text;
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close";
  closeBtn.setAttribute("aria-label", "Dismiss notification");
  closeBtn.textContent = "✕";
  el.appendChild(span);
  el.appendChild(closeBtn);
  c.appendChild(el);
  announceSr(text);

  let timer = null;
  const dismiss = () => {
    if (timer) clearTimeout(timer);
    const prevActive = document.activeElement;
    const nextToast = el.nextElementSibling || el.previousElementSibling;
    el.remove();
    if (prevActive === closeBtn && nextToast) {
      nextToast.querySelector(".toast-close")?.focus();
    }
  };
  closeBtn.addEventListener("click", dismiss);
  const scheduleDismiss = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      if (el.contains(document.activeElement)) return;
      dismiss();
    }, 4000);
  };
  el.addEventListener("focusin", () => {
    if (timer) clearTimeout(timer);
  });
  el.addEventListener("focusout", scheduleDismiss);
  scheduleDismiss();
}

function ensureAudioContext() {
  if (!soundEnabled) return null;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) return null;
  // Reuse cached module-level AudioContext across chimes to respect browser context limits
  if (!audioCtx || audioCtx.state === "closed") {
    try {
      audioCtx = new AudioCtx();
    } catch {
      return null;
    }
  }
  if (audioCtx.state === "suspended") {
    audioCtx.resume().catch(() => {});
  }
  return audioCtx;
}

function playAlertChime(kind = "chat") {
  if (!soundEnabled) return;
  const ctx = ensureAudioContext();
  if (!ctx) return;
  try {
    const now = ctx.currentTime;
    const playTone = (freq, startOffset, duration, peakGain = 0.09) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + startOffset);
      gain.gain.setValueAtTime(0.0001, now + startOffset);
      gain.gain.exponentialRampToValueAtTime(peakGain, now + startOffset + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + startOffset + duration);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + startOffset);
      osc.stop(now + startOffset + duration + 0.02);
    };
    if (kind === "connect") {
      playTone(659.25, 0.0, 0.13, 0.11);
      playTone(880.0, 0.14, 0.2, 0.11);
    } else if (kind === "vmail") {
      playTone(587.33, 0.0, 0.11, 0.08);
      playTone(783.99, 0.13, 0.15, 0.08);
    } else {
      playTone(783.99, 0.0, 0.1, 0.08);
    }
  } catch {
    // Audio playback blocked before first user gesture
  }
}

function isBrowserNotifySecureContext() {
  if (typeof window.isSecureContext === "boolean") {
    return window.isSecureContext;
  }
  return (
    location.protocol === "https:" ||
    location.hostname === "localhost" ||
    location.hostname === "127.0.0.1"
  );
}

function syncAlertToggleButtons() {
  const sBtn = document.getElementById("btn-sound-toggle");
  if (sBtn) {
    sBtn.textContent = soundEnabled ? "🔊 Sound: ON" : "🔇 Sound: OFF";
    sBtn.setAttribute("aria-pressed", String(soundEnabled));
  }
  const nBtn = document.getElementById("btn-notify-toggle");
  if (nBtn) {
    if (!isBrowserNotifySecureContext()) {
      nBtn.textContent = "🔔 Notify: HTTPS Req";
      nBtn.setAttribute("aria-pressed", "false");
      nBtn.title = "Desktop notifications require HTTPS — configure a Local TLS Certificate in ⚙ Settings → Tab 5";
      return;
    }
    const perm = "Notification" in window ? Notification.permission : "unsupported";
    const active = desktopNotifyEnabled && perm === "granted";
    nBtn.textContent = active ? "🔔 Notify: ON" : perm === "denied" ? "🔔 Notify: BLOCKED" : "🔔 Notify: OFF";
    nBtn.setAttribute("aria-pressed", String(active));
    nBtn.title = "Toggle native browser desktop notifications when XarAC is in a background tab";
  }
}

function toggleSoundAlerts() {
  soundEnabled = !soundEnabled;
  try {
    localStorage.setItem("xarac_sound_enabled", String(soundEnabled));
  } catch {
    // Ignore
  }
  syncAlertToggleButtons();
  if (soundEnabled) {
    playAlertChime("chat");
    showToast("Audio chimes ENABLED");
  } else {
    showToast("Audio chimes MUTED");
  }
}

async function toggleDesktopNotifications() {
  if (!("Notification" in window)) {
    showToast("Browser Desktop Notifications are not supported here", "err");
    return;
  }
  if (!isBrowserNotifySecureContext()) {
    syncAlertToggleButtons();
    showToast(
      "Desktop notifications require HTTPS — configure your local TLS cert in ⚙ Settings → Tab 5 and open XarAC over https://",
      "err"
    );
    return;
  }
  if (desktopNotifyEnabled && Notification.permission === "granted") {
    desktopNotifyEnabled = false;
    try { localStorage.setItem("xarac_desktop_notify", "false"); } catch { /* ignore */ }
    syncAlertToggleButtons();
    showToast("Desktop notifications DISABLED");
    return;
  }
  let perm = Notification.permission;
  if (perm === "default") {
    perm = await Notification.requestPermission();
  }
  if (perm === "granted") {
    desktopNotifyEnabled = true;
    try { localStorage.setItem("xarac_desktop_notify", "true"); } catch { /* ignore */ }
    syncAlertToggleButtons();
    showToast("Desktop notifications ENABLED — sent test notification");
    try {
      const testNotif = new Notification("XarAC Notifications Enabled", {
        body: "You will be alerted here when stations connect, send P2P chat, or deliver VMail.",
        tag: "xarac-test-notify",
      });
      testNotif.onclick = () => {
        window.focus();
        testNotif.close();
      };
    } catch {
      // Ignore if OS suppresses test notification
    }
  } else {
    desktopNotifyEnabled = false;
    syncAlertToggleButtons();
    showToast("Browser blocked notification permission — allow notifications in site settings", "err");
  }
}

function sendDesktopNotification(title, body, partnerCall = "") {
  if (!desktopNotifyEnabled || !("Notification" in window) || Notification.permission !== "granted") {
    return;
  }
  if (!document.hidden && document.hasFocus()) {
    return;
  }
  try {
    const notif = new Notification(title, {
      body: String(body || "").slice(0, 180),
      tag: partnerCall ? `xarac-${partnerCall}` : "xarac-event",
    });
    notif.onclick = () => {
      window.focus();
      if (activeModalId) closeAllModals();
      if (partnerCall) selectChatPartner(partnerCall);
      notif.close();
    };
  } catch {
    // Ignore browser notification errors
  }
}

function notifyUiActivity(forceImmediate = false, source = "ui") {
  const now = Date.now();
  if (!forceImmediate && now < manualAwaySuppressUntilMs) return;
  const isAwayAuto = Boolean(appState.station?.away_enabled && appState.station?.auto_away_enabled);
  if (!forceImmediate && !isAwayAuto && now - lastActivityPingMs < 20000) {
    return;
  }
  lastActivityPingMs = now;
  if (!isAwayAuto && wsConn && wsConn.readyState === WebSocket.OPEN) {
    try {
      wsConn.send(JSON.stringify({ action: "ui_activity", source }));
      return;
    } catch {
      // Fall back to HTTP below
    }
  }
  apiCall("/api/station/activity", "POST", { source })
    .then((res) => {
      if (res && res.woke_from_away) {
        showToast("Operator active — Away mode disabled automatically");
        refreshAll();
      }
    })
    .catch(() => {});
}

function initAutoAwayTracker() {
  const onUserAction = (ev) => {
    if (soundEnabled && audioCtx && audioCtx.state === "suspended") {
      audioCtx.resume().catch(() => {});
    }
    const target = ev.target;
    if (target && typeof target.closest === "function" && target.closest("#btn-away")) {
      return;
    }
    if (Date.now() < manualAwaySuppressUntilMs) {
      return;
    }
    const waking = Boolean(appState.station?.away_enabled && appState.station?.auto_away_enabled);
    notifyUiActivity(waking, ev.type || "ui");
  };
  document.addEventListener("pointerdown", onUserAction, { passive: true, capture: true });
  document.addEventListener("keydown", onUserAction, { passive: true, capture: true });
  document.addEventListener("touchstart", onUserAction, { passive: true, capture: true });
}

function escHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function escapeSelector(str) {
  const text = String(str ?? "");
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
    return CSS.escape(text);
  }
  return text.replace(/([^\w-])/g, "\\$1");
}

async function apiCall(path, method = "GET", body = null) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== null) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const apiErr = new Error(err.detail || "API error");
    apiErr.status = res.status;
    throw apiErr;
  }
  return res.json();
}

const SAFE_INLINE_IMAGE_RE = /\.(jpe?g|png|gif|webp)$/i;
let qslCardCache = null;
let qslQualityDebounceTimer = null;

function formatSnrInput(rawVal, fallback = "+00") {
  const s = String(rawVal ?? "").trim();
  if (!s) return fallback;
  const n = Number(s);
  if (Number.isFinite(n)) {
    const rounded = Math.round(n);
    const sign = rounded < 0 ? "-" : "+";
    return `${sign}${String(Math.abs(rounded)).padStart(2, "0")}`;
  }
  return s;
}

const UTC_WEEKDAY_FMT =
  typeof Intl !== "undefined" && typeof Intl.DateTimeFormat === "function"
    ? new Intl.DateTimeFormat("en-US", { weekday: "short", timeZone: "UTC" })
    : null;

function parseUtcTimestampParts(rawVal) {
  let raw = String(rawVal ?? "").trim();
  if (!raw) {
    return { date: "", time: "", hhmm: "", datetimeAttr: "", full: "" };
  }
  // Normalize explicit non-zero timezone offsets to UTC without drifting UTC strings into local time
  if (/[+-]\d{2}:?\d{2}$/.test(raw) && !/[+-]00:?00$/.test(raw)) {
    const parsedMs = Date.parse(raw);
    if (Number.isFinite(parsedMs)) {
      raw = new Date(parsedMs).toISOString();
    }
  }
  const match = raw.match(/^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::(\d{2}))?)?/);
  if (match) {
    const date = match[1];
    const hhmm = match[2] || "";
    const sec = match[3] || (hhmm ? "00" : "");
    const time = hhmm ? `${hhmm}:${sec}` : "";
    const full = time ? `${date} ${time}` : date;
    const datetimeAttr = time ? `${date}T${time}Z` : date;
    return { date, time, hhmm, datetimeAttr, full };
  }
  const clean = raw.replace("T", " ").replace(/Z$/i, "");
  return {
    date: clean.slice(0, 10),
    time: clean.slice(11, 19),
    hhmm: clean.slice(11, 16),
    datetimeAttr: raw,
    full: clean.slice(0, 19),
  };
}

function formatUtcDayDividerLabel(dateStr, nowDate = new Date()) {
  if (!dateStr) return "";
  const parts = dateStr.split("-").map(Number);
  if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) {
    return `${dateStr} UTC`;
  }
  const [year, month, day] = parts;
  const targetMs = Date.UTC(year, month - 1, day);
  const weekday = UTC_WEEKDAY_FMT ? UTC_WEEKDAY_FMT.format(new Date(targetMs)) : "";
  const todayUtcMs = Date.UTC(nowDate.getUTCFullYear(), nowDate.getUTCMonth(), nowDate.getUTCDate());
  const dayDiff = Math.round((todayUtcMs - targetMs) / 86400000);
  const relTag = dayDiff === 0 ? " · Today" : dayDiff === 1 ? " · Yesterday" : "";
  return `${weekday ? `${weekday} · ` : ""}${dateStr} UTC${relTag}`;
}

function formatUtcDateTime(rawVal, { includeSeconds = true, suffixUtc = false, emptyFallback = "" } = {}) {
  const p = parseUtcTimestampParts(rawVal);
  if (!p.date && !p.time) return emptyFallback;
  const base = includeSeconds
    ? p.full
    : p.date && p.hhmm
    ? `${p.date} ${p.hhmm}`
    : p.date || p.hhmm;
  return suffixUtc && base ? `${base} UTC` : base;
}

function formatUtcThreadTime(rawVal, nowDate = new Date()) {
  const p = parseUtcTimestampParts(rawVal);
  if (!p.date) return "";
  const curYear = String(nowDate.getUTCFullYear());
  if (p.date.slice(0, 4) === curYear && p.hhmm) {
    return `${p.date.slice(5)} ${p.hhmm}`;
  }
  return p.date;
}

function renderUtcTimeEl(
  rawVal,
  { includeSeconds = true, suffixUtc = false, compact = false, emptyFallback = "", className = "" } = {}
) {
  const p = parseUtcTimestampParts(rawVal);
  const text = compact
    ? formatUtcThreadTime(rawVal)
    : formatUtcDateTime(rawVal, { includeSeconds, suffixUtc, emptyFallback });
  if (!text) return emptyFallback ? escHtml(emptyFallback) : "";
  const fullTitle = p.full ? `${p.full} UTC` : text;
  const dtAttr = p.datetimeAttr ? ` datetime="${escHtml(p.datetimeAttr)}"` : "";
  const clsAttr = className ? ` class="${escHtml(className)}"` : "";
  return `<time${clsAttr}${dtAttr} title="${escHtml(fullTitle)}">${escHtml(text)}</time>`;
}

function formatDurationCompact(seconds) {
  const sec = Math.max(1, Math.round(Number(seconds) || 1));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const rem = sec % 60;
  return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
}

function estimateHfTxSeconds(bytes, bitrateBps) {
  const bps = Math.max(41, Number(bitrateBps) || 365);
  // Include ~33% Base64 wire framing overhead on top of payload bytes
  return Math.max(1, Math.round((Number(bytes || 0) * 1.35 * 8) / bps));
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const str = String(reader.result || "");
      const idx = str.indexOf(",");
      resolve(idx >= 0 ? str.slice(idx + 1) : str);
    };
    reader.onerror = () => reject(new Error("Failed encoding blob to Base64"));
    reader.readAsDataURL(blob);
  });
}

async function rasterizeSvgToJpeg(svgText, width = 480, height = 300, quality = 0.6) {
  const svgUrl = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svgText)}`;
  const img = await new Promise((resolve, reject) => {
    const el = new Image();
    const timer = setTimeout(() => reject(new Error("SVG rasterization timed out")), 5000);
    el.onload = () => {
      clearTimeout(timer);
      resolve(el);
    };
    el.onerror = () => {
      clearTimeout(timer);
      reject(new Error("Browser failed to rasterize SVG QSL card"));
    };
    el.src = svgUrl;
  });
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("Canvas 2D context unavailable");
  ctx.fillStyle = "#0d1522";
  ctx.fillRect(0, 0, width, height);
  ctx.drawImage(img, 0, 0, width, height);
  const q = Math.max(0.25, Math.min(0.95, Number(quality) || 0.6));
  const blob = await new Promise((resolve) => {
    if (typeof canvas.toBlob === "function") {
      canvas.toBlob((b) => resolve(b), "image/jpeg", q);
    } else {
      resolve(null);
    }
  });
  let base64 = "";
  let sizeBytes = 0;
  if (blob) {
    base64 = await blobToBase64(blob);
    sizeBytes = blob.size;
  } else {
    const dataUrl = canvas.toDataURL("image/jpeg", q);
    const idx = dataUrl.indexOf(",");
    base64 = idx >= 0 ? dataUrl.slice(idx + 1) : dataUrl;
    sizeBytes = Math.floor((base64.length * 3) / 4);
  }
  return { blob, base64, sizeBytes, width, height, quality: q };
}

async function resizeImageFileToJpeg(file, maxWidth = 320, maxHeight = 240, quality = 0.45) {
  const objUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Could not decode image in browser"));
      el.src = objUrl;
    });
    const natW = Math.max(1, img.naturalWidth || img.width || maxWidth);
    const natH = Math.max(1, img.naturalHeight || img.height || maxHeight);
    const scale = Math.min(1, maxWidth / natW, maxHeight / natH);
    const outW = Math.max(16, Math.round(natW * scale));
    const outH = Math.max(16, Math.round(natH * scale));
    const canvas = document.createElement("canvas");
    canvas.width = outW;
    canvas.height = outH;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas 2D context unavailable");
    ctx.fillStyle = "#0d1522";
    ctx.fillRect(0, 0, outW, outH);
    ctx.drawImage(img, 0, 0, outW, outH);
    const q = Math.max(0.1, Math.min(0.95, Number(quality) || 0.45));
    const dataUrl = canvas.toDataURL("image/jpeg", q);
    const idx = dataUrl.indexOf(",");
    const base64 = idx >= 0 ? dataUrl.slice(idx + 1) : dataUrl;
    const sizeBytes = Math.floor((base64.length * 3) / 4);
    const stem = String(file.name || "image").replace(/\.[^.]+$/, "");
    return {
      filename: `${stem}_hf.jpg`,
      base64,
      dataUrl,
      sizeBytes,
      width: outW,
      height: outH,
    };
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const str = String(reader.result || "");
      const idx = str.indexOf(",");
      resolve(idx >= 0 ? str.slice(idx + 1) : str);
    };
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

async function refreshAll() {
  try {
    const [st, convs, heard] = await Promise.all([
      apiCall("/api/status"),
      apiCall("/api/station/conversations"),
      apiCall("/api/kiss/heard?limit=50"),
    ]);
    appState = st;
    stationConversationsCache = Array.isArray(convs) ? convs : [];
    const connectedPartner =
      st.modem?.link_state === "CONNECTED"
        ? String(st.session?.partner?.callsign || st.modem?.connected_callsign || "").toUpperCase()
        : "";
    if (selectedChatPartner === null) {
      if (connectedPartner) {
        selectedChatPartner = connectedPartner;
      } else {
        const unreadThread = stationConversationsCache.find((c) => Number(c.unread_count || 0) > 0);
        selectedChatPartner = unreadThread
          ? unreadThread.partner_callsign
          : stationConversationsCache[0]?.partner_callsign || "";
      }
    }
    renderStatus(appState);
    renderStationConversations(stationConversationsCache);
    await refreshStationMessages(false);
    renderHeard(heard);
    if (activeModalId === "modal-datastream") {
      await refreshDatastreamModalTable();
    } else if (activeModalId === "modal-qsl" && qslCardCache) {
      updateQslSendControls();
    }
  } catch (e) {
    console.error("Refresh failed:", e);
  }
}

async function refreshStationMessages(forceScroll = false) {
  const partnerParam = selectedChatPartner || "";
  const q = new URLSearchParams({ limit: "150" });
  if (partnerParam) q.set("partner", partnerParam);
  try {
    const rows = await apiCall(`/api/station/messages?${q.toString()}`);
    stationMessagesCache = Array.isArray(rows) ? rows : [];
    renderStationMessages(stationMessagesCache, forceScroll);
  } catch (e) {
    console.error("Failed loading station messages:", e);
  }
}

function renderStatus(st) {
  if (!st || !st.station) return;
  document.getElementById("hdr-callsign").textContent = `Call: ${st.station.full_callsign || st.station.callsign}`;
  document.getElementById("hdr-locator").textContent = `Grid: ${st.station.locator}`;
  const awayBtn = document.getElementById("btn-away");
  if (awayBtn) {
    const awayOn = Boolean(st.station.away_enabled);
    const awaySrc = st.station.away_mode_source === "auto" ? " (Auto)" : "";
    const autoTimeout = Number(st.station.auto_away_timeout_sec || 120);
    awayBtn.textContent = awayOn ? `Away: ON${awaySrc}` : "Away: OFF";
    awayBtn.classList.toggle("away-active", awayOn);
    awayBtn.setAttribute("aria-pressed", String(awayOn));
    awayBtn.title = st.station.auto_away_enabled
      ? `Away Mode (${awayOn ? "ON" : "OFF"}). Auto-enables after ${autoTimeout}s idle; click anywhere in the UI to wake.`
      : "Toggle Away / Unattended Mode (<AWAY>)";
  }
  syncAlertToggleButtons();
  document.getElementById("btn-ptt-disable").textContent = `PTT Disabled: ${st.station.ptt_disabled ? "ON" : "OFF"}`;
  const autoLogBtn = document.getElementById("btn-autolog");
  if (autoLogBtn) {
    const autoLogOn = Boolean(st.station.grid_buster_auto_log_on_disconnect);
    autoLogBtn.textContent = `Auto-Log: ${autoLogOn ? "ON" : "OFF"}`;
    autoLogBtn.classList.toggle("btn-warn", autoLogOn);
  }

  // Apply UI mode to document body so Simple / Advanced / EmComm layouts visibly switch
  const uiMode = st.station.ui_mode || "Advanced";
  document.body.dataset.uiMode = uiMode;
  document.querySelectorAll("[data-uimode]").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-uimode") === uiMode);
  });

  if (typeof st.station.carto_api_key === "string" && window.XaracMap && typeof window.XaracMap.setCartoApiKey === "function") {
    window.XaracMap.setCartoApiKey(st.station.carto_api_key);
  }

  // Update VMail & Station P2P Chat unread badges + dynamic SPA document title
  const unreadInbox = Math.max(0, Number(st.vmail_counts?.unread_inbox || 0));
  const unreadChats = Math.max(0, Number(st.chat_counts?.unread || 0));
  const totalUnread = unreadInbox + unreadChats;
  const vmailNavBtn = document.getElementById("btn-nav-vmail");
  const vmailBadge = document.getElementById("vmail-unread-badge");
  if (vmailBadge) {
    if (unreadInbox > 0) {
      vmailBadge.textContent = String(unreadInbox);
      vmailBadge.classList.remove("hidden");
    } else {
      vmailBadge.textContent = "";
      vmailBadge.classList.add("hidden");
    }
  }
  if (vmailNavBtn) {
    vmailNavBtn.classList.toggle("has-unread", unreadInbox > 0);
    if (unreadInbox > 0) {
      vmailNavBtn.setAttribute("aria-label", `VMail (${unreadInbox} unread)`);
    } else {
      vmailNavBtn.removeAttribute("aria-label");
    }
  }
  const chatBadge = document.getElementById("chat-unread-badge");
  if (chatBadge) {
    if (unreadChats > 0) {
      chatBadge.textContent = String(unreadChats);
      chatBadge.classList.remove("hidden");
    } else {
      chatBadge.textContent = "";
      chatBadge.classList.add("hidden");
    }
  }
  const markAllBtn = document.getElementById("btn-chat-mark-all-read");
  if (markAllBtn) {
    markAllBtn.classList.toggle("hidden", unreadChats <= 0);
    markAllBtn.textContent = unreadChats > 0 ? `Mark ${unreadChats} Read` : "Mark All Read";
  }
  const liveConnected = st.modem?.link_state === "CONNECTED";
  const liveCall = String(st.session?.partner?.callsign || st.modem?.connected_callsign || "").toUpperCase();
  const titleParts = [];
  if (totalUnread > 0) titleParts.push(`(${totalUnread})`);
  if (liveConnected && liveCall) titleParts.push(`[LIVE: ${liveCall}]`);
  titleParts.push(BASE_DOC_TITLE);
  document.title = titleParts.join(" ");

  // Sync Auto-Band checkbox & telemetry pill
  const sch = st.scheduler || {};
  const abEnabled = Boolean(sch.auto_band_enabled);
  const abAllowed = Array.isArray(sch.auto_band_allowed) ? sch.auto_band_allowed : [];
  const abChk = document.getElementById("chk-autoband");
  if (abChk) abChk.checked = abEnabled;
  const abPill = document.getElementById("autoband-pill");
  if (abPill) {
    abPill.classList.toggle("active", abEnabled);
    abPill.title = `Auto-Band is ${abEnabled ? "ON" : "OFF"} | Allowed bands: ${abAllowed.join(", ") || "none"} | PSK spots: ${sch.psk_spots_count || 0}`;
  }
  const abStatusPill = document.getElementById("autoband-status-pill");
  if (abStatusPill) {
    const decision = sch.last_autoband_decision || {};
    const spotsTxt = sch.psk_spots_count ? ` · ${sch.psk_spots_count} PSK` : "";
    abStatusPill.textContent = abEnabled
      ? `Auto-Band: ON (${abAllowed.join(",") || "none"}${spotsTxt})`
      : `Auto-Band: OFF${spotsTxt}`;
    abStatusPill.title = decision.reason
      ? `Last decision: ${decision.reason} — click to configure Allowed Bands & PSK scores`
      : "Click to configure Allowed Bands & inspect Grid Buster PSKReporter scores";
  }

  // Populate canned messages dropdown
  const cannedSel = document.getElementById("canned-quick-select");
  if (cannedSel && Array.isArray(st.station.canned_messages)) {
    const curVal = cannedSel.value;
    cannedSel.innerHTML = `<option value="">Insert Canned Message (F1-F5)...</option>` +
      st.station.canned_messages
        .map((m, i) => `<option value="${i}">${escHtml(m.key)}: ${escHtml(m.title)}</option>`)
        .join("");
    cannedSel.value = curVal;
  }

  const rig = st.rig || {};
  const freqMhz = ((rig.frequency_hz || 14105000) / 1e6).toFixed(6);
  document.getElementById("vfo-freq").textContent = `${freqMhz} MHz`;
  document.getElementById("vfo-mode-badge").textContent = `${rig.mode || "PKTUSB"} ${rig.passband_hz || 3000}Hz`;
  document.getElementById("vfo-cf-badge").textContent = rig.on_calling_freq
    ? "ON CALLING FREQ (CF)"
    : `WORKING FREQ (Slot ${rig.slot || 0})`;
  document.getElementById("vfo-cf-badge").className = rig.on_calling_freq ? "badge badge-warn" : "badge badge-ok";
  document.getElementById("vfo-slot-badge").textContent = `Slot: ${rig.slot || 0}`;

  const bandSel = document.getElementById("band-select");
  if (bandSel && rig.band) bandSel.value = rig.band;
  const slotSel = document.getElementById("slot-select");
  if (slotSel && typeof rig.slot === "number") slotSel.value = String(rig.slot);

  const rigPill = document.getElementById("rig-status-pill");
  const rigEp = rig.host && rig.port ? `${rig.host}:${rig.port}` : "4532";
  if (rig.drift_detected) {
    rigPill.textContent = `rigctld: DRIFT (${rig.drift_reason})`;
  } else if (rig.connected) {
    const sMeterTxt = typeof rig.s_meter_db === "number" ? ` | S: ${rig.s_meter_db}dB` : "";
    rigPill.textContent = `rigctld: ${rig.initialized ? `READY (${rigEp})` : `CONNECTED (${rigEp})`}${sMeterTxt}`;
  } else {
    rigPill.textContent = `rigctld: SIMULATED (offline)`;
  }

  const modem = st.modem || {};
  renderInterlockTelemetry(st.interlock || null);
  const xaraPill = document.getElementById("xara-status-pill");
  if (xaraPill) {
    const okCount = [modem.control_connected, modem.data_connected, modem.kiss_connected].filter(Boolean).length;
    const portsTxt = modem.control_port ? `${modem.control_port}/${modem.data_port}/${modem.kiss_port}` : "8300/8301/8100";
    xaraPill.textContent = okCount === 3
      ? `xara: ONLINE (${portsTxt})`
      : okCount > 0
      ? `xara: PARTIAL (${okCount}/3 on ${portsTxt})`
      : "xara: SIMULATED (offline)";
  }

  const pttEl = document.getElementById("led-ptt");
  pttEl.textContent = modem.ptt ? "PTT: TX" : "PTT: RX";
  pttEl.className = modem.ptt ? "led led-tx" : "led";
  document.getElementById("led-busy").textContent = `BUSY: ${modem.busy ? "YES" : "NO"}`;
  document.getElementById("led-link").textContent = `STATE: ${modem.link_state || "DISCONNECTED"} ${modem.connected_callsign || ""}`;
  document.getElementById("snr-my").textContent = `My SNR: ${st.session?.my_snr_report || "+00"} dB`;
  document.getElementById("snr-his").textContent = `His SNR: ${modem.his_snr_last || 0} dB`;
  document.getElementById("modem-bitrate").textContent = `Speed: L${modem.speed_level || 1} (${modem.bitrate_bps || 180} bps)`;

  const p = st.session?.partner || {};
  const isConnected = modem.link_state === "CONNECTED";
  const activePartnerCall = String(p.full_callsign || p.callsign || modem.connected_callsign || "").toUpperCase();
  const selectedConv = selectedChatPartner
    ? stationConversationsCache.find((c) => c.partner_callsign === selectedChatPartner)
    : null;
  document.getElementById("p-call").textContent = isConnected
    ? activePartnerCall || "---"
    : selectedChatPartner || "All Station";
  document.getElementById("p-name").textContent = isConnected ? p.name || "---" : selectedConv?.name || "---";
  document.getElementById("p-qth").textContent = isConnected ? p.qth || "---" : selectedConv?.qth || "---";
  document.getElementById("p-loc").textContent = isConnected ? p.locator || "---" : selectedConv?.locator || "---";
  document.getElementById("p-dist").textContent = isConnected && p.distance_km ? `(${p.distance_km} km, ${p.bearing_deg}°)` : "";
  document.getElementById("p-typing").classList.toggle("hidden", !st.session?.partner_is_typing);

  // Live Connected QSO Banner pinned above chat workspace
  const liveBanner = document.getElementById("live-qso-banner");
  if (liveBanner) {
    if (isConnected && activePartnerCall) {
      const slotStr = rig.on_calling_freq ? "CF (Slot 0)" : `Slot ${rig.slot > 0 ? `+${rig.slot}` : rig.slot || 0}`;
      const awayWakeBtn = st.station.away_enabled
        ? `<button type="button" class="btn-xs btn-warn" onclick="notifyUiActivity(true, 'banner')">I'm Here (Away OFF)</button>`
        : "";
      liveBanner.innerHTML = `
        <div class="live-qso-banner-main">
          <span class="live-pulse-dot" aria-hidden="true"></span>
          <strong>LIVE QSO WITH ${escHtml(activePartnerCall)}</strong>
          <span>${escHtml(freqMhz)} MHz · ${escHtml(slotStr)} · ${escHtml(modem.bandwidth_hz || 500)} Hz · His SNR: ${modem.his_snr_last || 0} dB</span>
        </div>
        <div class="live-qso-banner-actions">
          ${rig.on_calling_freq ? `<button type="button" class="btn-xs btn-primary" onclick="requestQsy('up')">QSY +1</button>` : ""}
          ${awayWakeBtn}
          <button type="button" class="btn-xs btn-danger" onclick="disconnectStation()">DISC</button>
        </div>`;
      liveBanner.classList.remove("hidden");
    } else {
      liveBanner.classList.add("hidden");
      liveBanner.innerHTML = "";
    }
  }

  renderAleBanner(sch.ale || null);
  renderVmailAutoBanner(st.vmail_auto || null);

  const q = st.queue || {};
  document.getElementById("q-buf-bytes").textContent = q.tx_buffer_bytes || 0;
  document.getElementById("q-currently-sending").textContent = q.currently_sending || "(Idle)";
  const hasPending = Boolean(q.in_queue && q.in_queue.length);
  document.getElementById("q-in-queue").textContent = hasPending ? q.in_queue.join(" | ") : "(Empty)";
  const pendingBox = document.querySelector(".queue-box-pending");
  if (pendingBox) pendingBox.classList.toggle("is-empty", !hasPending);
  const queuePanel = document.getElementById("queue-panel");
  if (queuePanel) {
    queuePanel.classList.toggle("is-idle", !isConnected && !q.currently_sending && !hasPending && !(q.tx_buffer_bytes > 0));
  }

  // Composer live vs. disconnected state bar
  const chatForm = document.getElementById("chat-form");
  const statusTxt = document.getElementById("composer-status-text");
  const quickAct = document.getElementById("composer-quick-actions");
  if (chatForm && statusTxt && quickAct) {
    chatForm.classList.toggle("is-connected", isConnected);
    chatForm.classList.toggle("is-disconnected", !isConnected);
    if (isConnected && activePartnerCall) {
      const slotStr = rig.on_calling_freq ? "CF (Slot 0)" : `Slot ${rig.slot > 0 ? `+${rig.slot}` : rig.slot || 0}`;
      statusTxt.className = "composer-status-live";
      statusTxt.innerHTML = `<span class="live-pulse-dot" aria-hidden="true"></span> Chatting live with <strong>${escHtml(activePartnerCall)}</strong> &middot; ${escHtml(slotStr)} (${escHtml(freqMhz)} MHz)`;
      quickAct.innerHTML = `<span class="muted">Enter to send · Shift+Enter for newline</span>`;
    } else {
      statusTxt.className = "muted";
      statusTxt.textContent = selectedChatPartner
        ? `Disconnected — viewing station history with ${selectedChatPartner}`
        : "Disconnected — select a station or click Connect to start live P2P chat";
      const connBtn = selectedChatPartner && selectedChatPartner !== "EMAIL-GW" && !selectedChatPartner.includes("@")
        ? `<button type="button" class="btn-xs btn-primary" data-connect-call="${escHtml(selectedChatPartner)}" onclick="quickConnect(this.dataset.connectCall, 0)">Connect ${escHtml(selectedChatPartner)}</button>
           <button type="button" class="btn-xs btn-accent" data-ale-call="${escHtml(selectedChatPartner)}" onclick="openAleForCall(this.dataset.aleCall)" title="Launch Multi-Band ALE hunt for ${escHtml(selectedChatPartner)}">ALE</button>`
        : "";
      quickAct.innerHTML = `${connBtn}
        <button type="button" class="btn-xs" onclick="openModal('modal-vmail')">Compose VMail</button>
        <button type="button" class="btn-xs" onclick="openModal('modal-broadcast')">Broadcast (:8100)</button>`;
    }
  }

  renderQsyAndCountdownBanners(st);
}

function renderQsyAndCountdownBanners(st) {
  if (!st) return;
  const rig = st.rig || {};
  const modem = st.modem || {};
  const session = st.session || {};
  const banner = document.getElementById("countdown-banner");
  const qsyBanner = document.getElementById("qsy-invite-banner");
  if (!banner || !qsyBanner) return;

  const qsyOfferHz = session.pending_qsy_offer_hz;
  const hasQsyOffer = qsyOfferHz != null && Number.isFinite(Number(qsyOfferHz)) && Number(qsyOfferHz) > 0;
  const qsyOfferDir = session.pending_qsy_offer_direction || "";
  const qsyState = session.qsy_state || {};
  const qsyActive = Boolean(qsyState.active || hasQsyOffer);

  // Never flash Calling-Freq / Slot-Wait prompts while any QSY move or invitation is active
  if (qsyActive) {
    banner.classList.add("hidden");
    banner.dataset.renderKey = "";
  } else if (session.awaiting_remote_greeting && rig.on_calling_freq) {
    const pCall = String(session.partner?.callsign || modem.connected_callsign || "partner").toUpperCase();
    const key = `awaiting:${pCall}`;
    if (banner.dataset.renderKey !== key) {
      banner.dataset.renderKey = key;
      banner.innerHTML = `<span id="countdown-banner-text">Connected to <strong>${escHtml(pCall)}</strong> on Calling Freq &mdash; waiting for partner's opening greeting...</span>`;
    }
    banner.classList.remove("hidden");
  } else if (session.cf_qso_warning_remaining_sec > 0) {
    const msg = `[!] You're on a Calling Freq. PSE QSY OR LINK WILL BE CLOSED IN ${session.cf_qso_warning_remaining_sec}s`;
    if (banner.dataset.renderKey !== "cf_warn") {
      banner.dataset.renderKey = "cf_warn";
      banner.innerHTML = `<span id="countdown-banner-text"></span>
        <button type="button" class="btn-xs btn-primary" onclick="requestQsy('up', this)">QSY +1 Now</button>`;
    }
    const txt = banner.querySelector("#countdown-banner-text");
    if (txt) txt.textContent = msg;
    banner.classList.remove("hidden");
  } else if (session.cq_slot_wait_remaining_sec > 0) {
    const msg = `Waiting on Slot #${rig.slot} for reply — Returning to Calling Freq in ${session.cq_slot_wait_remaining_sec}s`;
    if (banner.dataset.renderKey !== "cq_wait") {
      banner.dataset.renderKey = "cq_wait";
      banner.innerHTML = `<span id="countdown-banner-text"></span>
        <button type="button" class="btn-xs" onclick="returnToCf()">Return CF Now</button>`;
    }
    const txt = banner.querySelector("#countdown-banner-text");
    if (txt) txt.textContent = msg;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
    banner.dataset.renderKey = "";
  }

  if (!qsyActive) {
    qsyBanner.classList.add("hidden");
    qsyBanner.classList.remove("qsy-progress-banner");
    qsyBanner.dataset.renderKey = "";
    qsyBanner.innerHTML = "";
    return;
  }

  const hzNum = Number(qsyState.target_freq_hz || qsyOfferHz || 0);
  const mhz = (hzNum / 1e6).toFixed(6);
  const phase = String(qsyState.phase || (qsyOfferDir === "incoming" ? "invitation" : "proposing"));
  const isManualInvite = phase === "invitation" || (!qsyState.active && hasQsyOffer && qsyOfferDir === "incoming");

  if (isManualInvite) {
    const key = `invite:${hzNum}`;
    qsyBanner.classList.remove("qsy-progress-banner");
    if (qsyBanner.dataset.renderKey !== key) {
      qsyBanner.dataset.renderKey = key;
      const inviteMsg = qsyState.message || `Incoming QSY Invitation: Target Frequency ${mhz} MHz (${hzNum} Hz)`;
      qsyBanner.innerHTML = `<span id="qsy-banner-msg">${escHtml(inviteMsg)}</span>
        <div>
          <button type="button" class="btn-xs btn-primary" onclick="respondQsyOffer(true, this)">Accept QSY (&lt;QSYR&gt;)</button>
          <button type="button" class="btn-xs btn-danger" onclick="respondQsyOffer(false, this)">Decline (&lt;QSYJ&gt;)</button>
        </div>`;
    }
    qsyBanner.classList.remove("hidden");
    return;
  }

  const canCancel = Boolean(qsyState.active ? qsyState.can_cancel : true);
  const key = `prog:${hzNum}:${canCancel ? "1" : "0"}`;
  qsyBanner.classList.add("qsy-progress-banner");
  const defaultMsg = `QSY Pending: Proposed ${mhz} MHz (${hzNum} Hz) — waiting for partner / auto-retune...`;
  const liveMsg = String(qsyState.message || defaultMsg);
  if (qsyBanner.dataset.renderKey !== key) {
    qsyBanner.dataset.renderKey = key;
    qsyBanner.innerHTML = `<div class="qsy-banner-main">
        <progress class="ale-progress" aria-label="QSY retune in progress"></progress>
        <span id="qsy-banner-msg"></span>
      </div>
      ${canCancel ? `<div><button type="button" class="btn-xs" onclick="respondQsyOffer(false, this)">Cancel</button></div>` : ""}`;
  }
  const msgEl = qsyBanner.querySelector("#qsy-banner-msg");
  if (msgEl) msgEl.textContent = liveMsg;
  qsyBanner.classList.remove("hidden");
}

let pendingDeleteThreadPartner = "";

function updateDeleteThreadHeaderButton() {
  const delBtn = document.getElementById("btn-chat-delete-thread");
  if (!delBtn) return;
  const activeConv = selectedChatPartner
    ? stationConversationsCache.find((c) => String(c.partner_callsign || "").toUpperCase() === selectedChatPartner)
    : null;
  const canDelete = Boolean(activeConv && Number(activeConv.message_count || 0) > 0);
  delBtn.classList.toggle("hidden", !canDelete);
  if (canDelete) {
    delBtn.setAttribute("aria-label", `Delete conversation with ${selectedChatPartner}`);
  }
}

function renderStationConversations(conversations) {
  const list = document.getElementById("chat-thread-list");
  if (!list) return;
  const allBtn = document.getElementById("btn-thread-all");
  if (allBtn) {
    allBtn.classList.toggle("active", selectedChatPartner === "");
    allBtn.setAttribute("aria-pressed", String(selectedChatPartner === ""));
  }
  const items = Array.isArray(conversations) ? conversations : [];
  if (!items.length) {
    list.innerHTML = `<div class="muted" style="padding:8px;">No station conversations yet. Connect to a station or send/receive a VMail to start.</div>`;
    updateDeleteThreadHeaderButton();
    return;
  }
  const frag = document.createDocumentFragment();
  items.forEach((c) => {
    const partner = String(c.partner_callsign || "").toUpperCase();
    const unread = Math.max(0, Number(c.unread_count || 0));
    const msgCount = Math.max(0, Number(c.message_count || 0));
    const isActive = selectedChatPartner === partner;
    const timeHtml = renderUtcTimeEl(c.last_time, { compact: true, className: "chat-thread-time" });
    const catPrefix =
      c.last_category === "email_gw"
        ? "✉ "
        : c.last_category === "vmail"
        ? "📬 "
        : c.last_category === "file" || c.last_category === "image"
        ? "📎 "
        : "";
    const preview = c.last_subject && c.last_category !== "chat" ? `${catPrefix}${c.last_subject}` : `${catPrefix}${c.last_body || ""}`;

    const row = document.createElement("div");
    row.className = `chat-thread-row${isActive ? " is-active" : ""}`;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `chat-thread-item${isActive ? " active" : ""}${unread > 0 ? " has-unread" : ""}`;
    btn.dataset.partner = partner;
    btn.setAttribute("aria-pressed", String(isActive));
    btn.setAttribute(
      "aria-label",
      `${partner}${c.is_connected ? ", connected live" : ""}${unread > 0 ? `, ${unread} unread` : ""}`
    );
    btn.innerHTML = `
      <div class="chat-thread-top">
        <span class="chat-thread-call">
          ${c.is_connected ? `<span class="live-pulse-dot" aria-hidden="true"></span>` : ""}
          <span class="chat-thread-call-text">${escHtml(partner)}</span>
          ${unread > 0 ? `<span class="nav-unread-badge">${unread}</span>` : ""}
        </span>
        ${timeHtml || `<span class="chat-thread-time"></span>`}
      </div>
      <div class="chat-thread-preview">${escHtml(preview || "Ready for P2P chat")}</div>
    `;
    btn.addEventListener("click", () => selectChatPartner(partner));
    row.appendChild(btn);

    if (msgCount > 0) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "chat-thread-delete";
      delBtn.dataset.deletePartner = partner;
      delBtn.setAttribute("aria-label", `Delete conversation with ${partner}`);
      delBtn.title = `Delete conversation thread with ${partner}`;
      delBtn.textContent = "✕";
      delBtn.addEventListener("click", () => promptDeleteConversation(partner));
      row.appendChild(delBtn);
    }

    frag.appendChild(row);
  });
  list.replaceChildren(frag);
  updateDeleteThreadHeaderButton();
}

function promptDeleteSelectedThread() {
  if (!selectedChatPartner) return;
  promptDeleteConversation(selectedChatPartner);
}

function promptDeleteConversation(partnerCall) {
  const clean = String(partnerCall || "").trim().toUpperCase();
  if (!clean) return;
  const dialog = document.getElementById("confirm-delete-thread-dialog");
  const titleEl = document.getElementById("confirm-delete-thread-title");
  const descEl = document.getElementById("confirm-delete-thread-desc");
  const conv = stationConversationsCache.find((c) => String(c.partner_callsign || "").toUpperCase() === clean);
  const count = Math.max(0, Number(conv?.message_count || 0));
  const liveNote = conv?.is_connected ? " You are currently connected to this station, so new messages will start a fresh thread." : "";
  if (!dialog || typeof dialog.showModal !== "function") {
    deleteStationConversation(clean);
    return;
  }
  pendingDeleteThreadPartner = clean;
  if (titleEl) titleEl.textContent = `Delete conversation with ${clean}?`;
  if (descEl) {
    const entryWord = count === 1 ? "entry" : "entries";
    descEl.textContent = `This will permanently remove ${count || "all"} ${entryWord} from your Conversations list. Logged QSOs, Contacts, and VMails are preserved.${liveNote}`;
  }
  dialog.returnValue = "";
  dialog.showModal();
}

function initConfirmDeleteThreadDialog() {
  const dialog = document.getElementById("confirm-delete-thread-dialog");
  if (!dialog) return;
  dialog.addEventListener("close", () => {
    const choice = dialog.returnValue;
    dialog.returnValue = "";
    const target = pendingDeleteThreadPartner;
    pendingDeleteThreadPartner = "";
    if (choice === "delete" && target) {
      deleteStationConversation(target);
    }
  });
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outside = (e) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => {
      pressedOutside = outside(e);
    });
    dialog.addEventListener("pointerup", (e) => {
      if (pressedOutside && outside(e)) dialog.close();
    });
  }
}

async function deleteStationConversation(clean) {
  if (!clean) return;
  const encodedPath = clean
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  try {
    const res = await apiCall(`/api/station/conversations/${encodedPath}`, "DELETE");
    stationConversationsCache = stationConversationsCache.filter(
      (c) => String(c.partner_callsign || "").toUpperCase() !== clean
    );
    if (res?.chat_counts) {
      appState.chat_counts = res.chat_counts;
    }
    if (selectedChatPartner === clean) {
      selectedChatPartner = stationConversationsCache[0]?.partner_callsign || "";
    }
    renderStatus(appState);
    renderStationConversations(stationConversationsCache);
    await refreshStationMessages(true);
    const n = Number(res?.deleted || 0);
    showToast(`Deleted conversation with ${clean} (${n} ${n === 1 ? "entry" : "entries"} removed)`);
  } catch (err) {
    const status = err?.status;
    if (status === 404) {
      showToast(`Conversation with ${clean} was already deleted.`, "err");
      await refreshAll();
    } else if (status >= 500) {
      showToast(`Server error (${status}) deleting conversation with ${clean} — please retry.`, "err");
    } else if (!status) {
      showToast(`Network error deleting conversation with ${clean} — check connection and retry.`, "err");
    } else {
      showToast(`Failed to delete conversation with ${clean}: ${err.message || `HTTP ${status}`}`, "err");
    }
  }
}

async function selectChatPartner(partnerCall) {
  selectedChatPartner = String(partnerCall || "").trim().toUpperCase();
  chatUserScrolledUp = false;
  if (selectedChatPartner) {
    const conv = stationConversationsCache.find((c) => c.partner_callsign === selectedChatPartner);
    if (conv && Number(conv.unread_count || 0) > 0) {
      try {
        const res = await apiCall(`/api/station/conversations/${encodeURIComponent(selectedChatPartner)}/read`, "POST");
        conv.unread_count = 0;
        if (res?.chat_counts) {
          appState.chat_counts = res.chat_counts;
        }
      } catch {
        // Ignore non-fatal mark-read failure
      }
    }
  }
  renderStatus(appState);
  renderStationConversations(stationConversationsCache);
  await refreshStationMessages(true);
}

async function markAllStationChatsRead() {
  try {
    const res = await apiCall("/api/station/mark-all-read", "POST");
    stationConversationsCache.forEach((c) => {
      c.unread_count = 0;
    });
    if (res?.chat_counts) appState.chat_counts = res.chat_counts;
    renderStatus(appState);
    renderStationConversations(stationConversationsCache);
    await refreshStationMessages(false);
    showToast("Marked all P2P chats as read");
  } catch (err) {
    showToast(`Failed to mark chats read: ${err.message}`, "err");
  }
}

function scrollChatToBottom(force = false) {
  const feed = document.getElementById("chat-messages-feed");
  const jumpBtn = document.getElementById("btn-chat-jump-bottom");
  if (!feed) return;
  if (force || !chatUserScrolledUp) {
    feed.scrollTop = feed.scrollHeight;
    chatUserScrolledUp = false;
    if (jumpBtn) jumpBtn.classList.add("hidden");
  } else if (jumpBtn) {
    jumpBtn.classList.remove("hidden");
  }
}

function renderStationMessages(rows, forceScroll = false) {
  const feed = document.getElementById("chat-messages-feed");
  const classic = document.getElementById("chat-messages-classic");
  if (!feed || !classic) return;
  const wasNearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
  const lines = [];
  const gestures = appState.station?.gestures || [{ emoji: "👍" }, { emoji: "❤️" }, { emoji: "🔥" }];
  const items = Array.isArray(rows) ? rows : [];

  if (!items.length) {
    const targetLabel = selectedChatPartner ? `with ${escHtml(selectedChatPartner)}` : "for this station";
    feed.innerHTML = `
      <div class="chat-empty-state">
        <strong>No P2P messages recorded ${targetLabel} yet</strong>
        Connect to a station from <em>Heard Beacons &amp; CQs</em> (or enter a callsign on the left) to start a live P2P chat. Raw link telemetry lives in the <strong>DataStream</strong> button in the top bar.
      </div>`;
    classic.textContent = `(No station messages ${selectedChatPartner ? `with ${selectedChatPartner}` : ""} yet)`;
    return;
  }

  const frag = document.createDocumentFragment();
  let lastDateStr = "";

  items.forEach((r) => {
    const ts = parseUtcTimestampParts(r.creation_time);
    const dStr = ts.date;
    const dtHtml = renderUtcTimeEl(r.creation_time, { includeSeconds: true, suffixUtc: true });
    const classicStamp = ts.full || ts.time || ts.date || "";
    const cat = String(r.category || "chat").toLowerCase();
    const dir = String(r.direction || "rx").toLowerCase();
    const sender = String(r.sender_callsign || r.callsign || "SYSTEM").toUpperCase();
    const partner = String(r.partner_callsign || sender).toUpperCase();
    const body = String(r.body ?? r.entry ?? "");
    const subj = String(r.subject || "");

    if (dStr && dStr !== lastDateStr) {
      lastDateStr = dStr;
      const dayLabel = formatUtcDayDividerLabel(dStr);
      const dayDiv = document.createElement("div");
      dayDiv.className = "chat-date-divider";
      dayDiv.setAttribute("role", "separator");
      dayDiv.setAttribute("aria-label", dayLabel);
      dayDiv.dataset.utcDate = dStr;
      dayDiv.innerHTML = `<time datetime="${escHtml(dStr)}">${escHtml(dayLabel)}</time>`;
      frag.appendChild(dayDiv);
      lines.push(`=== ${dayLabel} ===`);
    }

    if (cat === "session") {
      const div = document.createElement("div");
      div.className = "chat-session-divider";
      const tsSuffix = dtHtml ? ` · ${dtHtml}` : "";
      div.innerHTML = `<span class="chat-session-pill">${escHtml(subj || "Session")} · ${escHtml(body)}${tsSuffix}</span>`;
      frag.appendChild(div);
      lines.push(`--- [${classicStamp}] ${partner}: ${subj || "Session"} — ${body} ---`);
      return;
    }

    if (cat === "vmail" || cat === "email_gw") {
      const card = document.createElement("div");
      card.className = `chat-event-card cat-${cat}`;
      const icon = cat === "email_gw" ? "✉ Email GW" : "📬 VMail";
      const refGuid = String(r.ref_guid || "");
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn-xs btn-accent";
      openBtn.textContent = "Open VMail";
      openBtn.setAttribute("aria-label", `Open VMail ${subj || "(No Subject)"}`);
      openBtn.addEventListener("click", () => openModal("modal-vmail", refGuid || null));
      const tsPart = dtHtml ? ` · ${dtHtml}` : "";
      card.innerHTML = `
        <div class="chat-event-card-body">
          <div class="chat-event-card-title">${icon} · ${escHtml(subj || "(No Subject)")} <span class="muted">(${escHtml(sender)}${tsPart})</span></div>
          <div class="chat-event-card-text">${escHtml(body)}</div>
        </div>
      `;
      card.appendChild(openBtn);
      frag.appendChild(card);
      lines.push(`[${classicStamp}] [${cat.toUpperCase()}] <${sender}> ${subj}: ${body}`);
      return;
    }

    if (cat === "file" || cat === "image") {
      const card = document.createElement("div");
      card.className = `chat-event-card cat-${cat}`;
      const fname = subj || (r.file_path ? String(r.file_path).split("/").pop() : "file");
      const hasSavedFile = Boolean(r.file_path);
      const isSafeRaster = hasSavedFile && SAFE_INLINE_IMAGE_RE.test(fname);
      const safeFileUrl = `/api/files/download/${encodeURIComponent(fname)}`;
      const thumbHtml = isSafeRaster
        ? `<a class="chat-img-thumb-link" href="${safeFileUrl}?inline=1" target="_blank" rel="noopener noreferrer" title="Open ${escHtml(fname)} full size"><img src="${safeFileUrl}?inline=1" alt="${escHtml(fname)}" class="chat-img-thumb" width="240" height="150" loading="lazy" /></a>`
        : "";
      const dlBtn = hasSavedFile
        ? `<a class="btn-xs btn-accent" href="${safeFileUrl}" download style="text-decoration:none;">Download</a>`
        : `<button type="button" class="btn-xs" onclick="openModal('modal-files')">Files</button>`;
      const tsPart = dtHtml ? ` · ${dtHtml}` : "";
      card.innerHTML = `
        <div class="chat-event-card-body">
          <div class="chat-event-card-title">${isSafeRaster ? "🖼️" : "📎"} ${dir === "rx" ? "Received" : "Sent"} ${cat === "image" ? "Image" : "File"} · ${escHtml(fname)} <span class="muted">(${escHtml(sender)}${tsPart})</span></div>
          <div class="chat-event-card-text">${escHtml(body)}</div>
          ${thumbHtml}
        </div>
        ${dlBtn}
      `;
      frag.appendChild(card);
      lines.push(`[${classicStamp}] [${cat.toUpperCase()}] <${sender}> ${body}`);
      return;
    }

    // Real P2P Chat bubble (`category === "chat"`)
    const rowEl = document.createElement("div");
    const isUnread = dir === "rx" && Number(r.read_status ?? 1) === 0;
    rowEl.className = `chat-bubble-row ${dir === "tx" ? "is-tx" : "is-rx"}${isUnread ? " is-unread" : ""}`;
    if (r.chat_id) rowEl.dataset.chatId = r.chat_id;

    const replyHtml = r.reply_on_chat_id
      ? `<div class="chat-reply-quote">↳ Replying to #${escHtml(r.reply_on_chat_id)}</div>`
      : "";
    const metaExtras = [r.band || "", r.snr ? `${r.snr} dB` : ""].filter(Boolean).join(" · ");
    const reactDisplay = r.reaction_id ? `<span class="chat-reaction-pill">${escHtml(r.reaction_id)}</span>` : "";
    const reactBtns = r.chat_id
      ? gestures
          .slice(0, 3)
          .map(
            (g) =>
              `<button type="button" class="btn-xs" onclick="reactToChat('${escHtml(r.chat_id)}', '${escHtml(g.emoji)}')" aria-label="React ${escHtml(g.label || g.emoji)} to ${escHtml(sender)}">${escHtml(g.emoji)}</button>`
          )
          .join("")
      : "";
    const replyBtn = r.chat_id
      ? `<button type="button" class="btn-xs" onclick="setReply('${escHtml(r.chat_id)}')" title="Reply to this P2P chat message" aria-label="Reply to ${escHtml(sender)} message">↩</button>`
      : "";

    rowEl.innerHTML = `
      <div class="chat-bubble-meta">
        <button type="button" class="chat-bubble-call" onclick="openHistoryForCall('${escHtml(sender)}')">${escHtml(sender)}</button>
        ${selectedChatPartner === "" && partner !== sender ? `<span>&rarr; ${escHtml(partner)}</span>` : ""}
        ${dtHtml ? `<span class="chat-bubble-time">${dtHtml}</span>` : ""}
        ${metaExtras ? `<span>(${escHtml(metaExtras)})</span>` : ""}
        ${isUnread ? `<span class="badge badge-warn">NEW</span>` : ""}
      </div>
      <div class="chat-bubble">${replyHtml}${escHtml(body)}</div>
      <div class="chat-bubble-actions">
        ${reactDisplay}
        ${replyBtn}
        ${reactBtns}
      </div>
    `;
    frag.appendChild(rowEl);
    const replyPrefix = r.reply_on_chat_id ? `[↳ ${r.reply_on_chat_id}] ` : "";
    lines.push(`[${classicStamp}] <${sender}> ${replyPrefix}${body}${r.reaction_id ? ` ${r.reaction_id}` : ""}`);
  });

  feed.replaceChildren(frag);

  classic.textContent = lines.join("\n");
  if (forceScroll || wasNearBottom) {
    scrollChatToBottom(true);
  } else {
    chatUserScrolledUp = true;
    const jumpBtn = document.getElementById("btn-chat-jump-bottom");
    if (jumpBtn) jumpBtn.classList.remove("hidden");
  }
}

function toggleChatClassicView() {
  chatClassicMode = !chatClassicMode;
  const feed = document.getElementById("chat-messages-feed");
  const cls = document.getElementById("chat-messages-classic");
  const btn = document.getElementById("btn-chat-classic");
  if (feed) feed.classList.toggle("hidden", chatClassicMode);
  if (cls) cls.classList.toggle("hidden", !chatClassicMode);
  if (btn) {
    btn.setAttribute("aria-pressed", String(chatClassicMode));
    btn.textContent = chatClassicMode ? "Chat Bubbles" : "Classic View";
  }
}

function renderHeard(heard) {
  if (!heard) return;
  lastHeardCache = heard;
  const hList = document.getElementById("heard-list");
  const bList = document.getElementById("broadcast-list");
  hList.innerHTML = "";
  bList.innerHTML = "";
  const isEmcommUi = document.body.dataset.uiMode === "EmComm";
  const rawCqs = heard.cqframes || [];
  const cqs = isEmcommUi && emcommFilterOnly ? rawCqs.filter((c) => Boolean(c.is_emcomm)) : rawCqs;
  if (!cqs.length) {
    hList.innerHTML = `<div class="muted" style="padding:6px;">${
      isEmcommUi && emcommFilterOnly ? "No EmComm-flagged stations heard yet." : "No CQs or Beacons heard yet."
    }</div>`;
  }
  cqs.forEach((c) => {
    const div = document.createElement("div");
    div.className = "feed-item";
    const utcHtml = renderUtcTimeEl(c.cqframe_time || c.creation_time, { includeSeconds: true });
    const ftype = c.cqframe_type_id === 1 ? "BEACON" : `CQ (Slot ${c.slot})`;
    const badges = [];
    if (c.vmail_parking_allowed) badges.push(`<span class="badge badge-info" title="Accepts VMail Relay Parking">VMail</span>`);
    if (c.is_bbs) badges.push(`<span class="badge badge-info" title="Station BBS Active">BBS</span>`);
    if (c.is_emcomm) badges.push(`<span class="badge badge-warn" title="EmComm Station">EmComm</span>`);
    if (c.is_email_gateway) badges.push(`<span class="badge badge-info" title="Email Gateway">Email</span>`);
    if (c.is_ai_gateway) badges.push(`<span class="badge badge-info" title="AI Gateway">AI</span>`);
    const badgeHtml = badges.length
      ? `<div class="feed-item-badges" style="display:flex;flex-wrap:wrap;gap:6px;margin-top:5px;">${badges.join("")}</div>`
      : "";
    div.innerHTML = `
      <div class="feed-item-main" style="display:flex;flex-direction:column;gap:4px;min-width:0;flex:1;">
        <div style="line-height:1.45;">
          <span class="muted feed-item-time">[${utcHtml}]</span>
          <strong style="color:var(--accent);cursor:pointer;" onclick="openHistoryForCall('${escHtml(c.from_callsign)}')">${escHtml(c.from_callsign)}</strong>
          (${c.snr} dB) &mdash; ${escHtml(ftype)} ${escHtml(c.band)} ${escHtml(c.locator || "")}
        </div>
        ${badgeHtml}
      </div>
      <div class="feed-item-actions" style="display:flex;gap:6px;flex-shrink:0;align-items:center;">
        <button class="btn-xs" onclick="quickPing('${escHtml(c.from_callsign)}', ${Number(c.slot) || 0})" title="Send quick VARA Ping (-T) SNR test">Ping</button>
        <button class="btn-xs btn-primary" onclick="quickConnect('${escHtml(c.from_callsign)}', ${Number(c.slot) || 0})">Connect</button>
      </div>`;
    hList.appendChild(div);
  });

  const bcasts = heard.broadcasts || [];
  if (!bcasts.length) {
    bList.innerHTML = `<div class="muted" style="padding:6px;">No broadcasts recorded yet.</div>`;
  }
  const myCall = String(appState.station?.callsign || "").toUpperCase();
  bcasts.forEach((b) => {
    const div = document.createElement("div");
    div.className = "feed-item";
    const utcHtml = renderUtcTimeEl(b.broadcast_time || b.creation_time, { includeSeconds: true });
    const fromCall = String(b.from_callsign || "").toUpperCase();
    const replyAction = fromCall && fromCall !== myCall
      ? `<button type="button" class="btn-xs" onclick="openBroadcastReply('${escHtml(b.from_callsign)}')" title="Reply to ${escHtml(b.from_callsign)} via Unconnected Broadcast (:8100)">Reply</button>`
      : "";
    div.innerHTML = `<div class="feed-item-main" style="min-width:0;flex:1;"><span class="muted feed-item-time">[${utcHtml}]</span> <strong>${escHtml(b.from_callsign)} &rarr; ${escHtml(b.to_callsign)}</strong>: ${escHtml(b.broadcast_message)}</div>${replyAction ? `<div class="feed-item-actions" style="flex-shrink:0;">${replyAction}</div>` : ""}`;
    bList.appendChild(div);
  });
}

// --- Topbar & VFO Actions ---
async function initRadio() {
  const res = await apiCall("/api/rig/initialize", "POST");
  const st = res?.state || res || {};
  const mode = st.mode || "PKTUSB";
  const pb = st.passband_hz || 3000;
  const freqMhz = ((Number(st.frequency_hz) || 14105000) / 1e6).toFixed(6);
  showToast(`Radio conditioned: ${mode} ${pb}Hz @ ${freqMhz} MHz`);
  await refreshAll();
}

async function reconnectBackends() {
  const res = await apiCall("/api/connections/reconnect", "POST");
  showToast(`Reconnected backends (rigctld: ${res.rig_connected ? "ONLINE" : "SIM"}, xara: checked)`);
  await refreshAll();
}

async function returnToCf() {
  const cf = appState.rig?.calling_freq_hz || 14105000;
  await apiCall("/api/rig/vfo", "POST", { frequency_hz: cf });
  showToast(`Returned to Calling Frequency (${(cf / 1e6).toFixed(6)} MHz)`);
  await refreshAll();
}

async function changeBand(band) {
  await apiCall("/api/rig/vfo", "POST", { band });
  showToast(`Switched band to ${band}`);
  await refreshAll();
}

async function changeSlot(slot) {
  await apiCall("/api/rig/vfo", "POST", { slot });
  showToast(`Tuned to Slot ${slot}`);
  await refreshAll();
}

async function promptManualFrequency() {
  const curMhz = ((appState.rig?.frequency_hz || 14105000) / 1e6).toFixed(6);
  const input = prompt("Enter VFO Frequency in MHz (e.g. 14.105000) or Hz (e.g. 14105000):", curMhz);
  if (!input) return;
  const num = parseFloat(input.trim());
  if (isNaN(num) || num <= 0) return;
  const hz = num < 1000 ? Math.round(num * 1e6) : Math.round(num);
  await apiCall("/api/rig/vfo", "POST", { frequency_hz: hz });
  showToast(`VFO tuned to ${(hz / 1e6).toFixed(6)} MHz`);
  await refreshAll();
}

async function startSniff() {
  const slot = (appState.rig?.slot || 0) + 1;
  await apiCall("/api/rig/sniffer", "POST", { active: true, slot });
  await refreshAll();
}

async function stopSniff() {
  await apiCall("/api/rig/sniffer", "POST", { active: false });
  await refreshAll();
}

async function requestQsy(direction, btnEl = null) {
  const origText = btnEl ? btnEl.textContent : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "Sending QSY...";
  }
  try {
    const res = await apiCall("/api/qsy/request", "POST", { direction });
    const hz = Number(res?.pending_qsy_offer_hz || res?.target_freq_hz || 0);
    if (Number.isFinite(hz) && hz > 0) {
      showToast(`QSY proposed to ${(hz / 1e6).toFixed(6)} MHz`);
    } else {
      showToast("QSY proposal sent, waiting for confirmation...");
    }
    await refreshAll();
  } catch (err) {
    showToast(err?.message || "Failed to send QSY request", "err");
  } finally {
    if (btnEl && btnEl.isConnected) {
      btnEl.disabled = false;
      btnEl.textContent = origText;
    }
  }
}

async function respondQsyOffer(accept, btnEl = null) {
  const banner = document.getElementById("qsy-invite-banner");
  const btns = banner ? Array.from(banner.querySelectorAll("button")) : [];
  const origLabel = btnEl ? btnEl.textContent : "";
  btns.forEach((b) => {
    b.disabled = true;
  });
  if (btnEl) {
    btnEl.textContent = accept ? "Accepting QSY..." : origLabel === "Cancel" ? "Cancelling..." : "Declining...";
  }
  try {
    const res = await apiCall("/api/qsy/respond", "POST", { accept });
    if (res?.cancelled) {
      showToast("Cancelled QSY proposal");
    } else if (accept) {
      const freqHz = Number(res?.frequency_hz || 0);
      const mhz = Number.isFinite(freqHz) && freqHz > 0 ? ` to ${(freqHz / 1e6).toFixed(6)} MHz` : "";
      showToast(res?.retune_pending ? `QSY accepted${mhz} — sending <QSYR> & tuning...` : `Moved${mhz}`);
    } else {
      showToast("Declined QSY request");
    }
    await refreshAll();
  } catch (err) {
    showToast(err?.message || "QSY response rejected", "err");
  } finally {
    btns.forEach((b) => {
      if (b.isConnected) b.disabled = false;
    });
    if (btnEl && btnEl.isConnected) btnEl.textContent = origLabel;
  }
}

// --- Session & Chat Actions ---
async function connectStation(isPing) {
  const callsign = document.getElementById("input-target-call").value.trim() || "W1AW";
  const via = document.getElementById("input-via-call").value.trim();
  const bandwidth = parseInt(document.getElementById("select-bw").value, 10) || 2300;
  await apiCall("/api/session/connect", "POST", { callsign, via, bandwidth, is_ping: isPing });
  showToast(`${isPing ? "Pinging" : "Connecting to"} ${callsign.toUpperCase()}...`);
  await refreshAll();
}

async function quickConnect(callsign, slot) {
  document.getElementById("input-target-call").value = callsign.replace(/-\d+$/, "");
  if (slot && slot !== 0) {
    await apiCall("/api/rig/vfo", "POST", { slot });
  }
  await connectStation(false);
}

async function quickPing(callsign, slot) {
  document.getElementById("input-target-call").value = callsign.replace(/-\d+$/, "");
  if (slot && slot !== 0) {
    await apiCall("/api/rig/vfo", "POST", { slot });
  }
  await connectStation(true);
}

async function disconnectStation() {
  await apiCall("/api/session/disconnect", "POST");
  showToast("Disconnecting link...");
  await refreshAll();
}

async function abortStation() {
  await apiCall("/api/session/abort", "POST");
  showToast("Aborted link immediately", "err");
  await refreshAll();
}

function handleChatKeydown(ev) {
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    if (ev.isComposing || ev.keyCode === 229) {
      return;
    }
    const form = document.getElementById("chat-form");
    if (form && typeof form.requestSubmit === "function") {
      form.requestSubmit();
    } else {
      sendChat();
    }
  }
}

function handleChatSubmit(ev) {
  if (ev) ev.preventDefault();
  sendChat();
}

function openBroadcastReply(callsign) {
  const target = String(callsign || "ALL").trim().toUpperCase() || "ALL";
  openModal("modal-broadcast", target);
}

function insertCanned(idxStr) {
  if (idxStr === "") return;
  const list = appState.station?.canned_messages || [];
  const item = list[parseInt(idxStr, 10)];
  if (item) {
    const el = document.getElementById("chat-input");
    el.value = (el.value ? el.value + " " : "") + item.text;
    el.focus();
  }
  document.getElementById("canned-quick-select").value = "";
}

async function sendChat() {
  const el = document.getElementById("chat-input");
  const text = el.value.trim();
  if (!text) return;
  if (appState.modem?.data_connected && appState.modem?.link_state !== "CONNECTED") {
    el.setAttribute("aria-invalid", "true");
    el.focus();
    showToast("Not connected to a station — connect first, or use Broadcast (:8100) for unconnected messages.", "err");
    return;
  }
  try {
    await apiCall("/api/chat/send", "POST", { text, reply_on_chat_id: replyOnChatId });
  } catch (err) {
    el.setAttribute("aria-invalid", "true");
    el.focus();
    showToast(err.message || "Failed to send chat message", "err");
    return;
  }
  el.removeAttribute("aria-invalid");
  el.value = "";
  lastTypingNotifyMs = 0;
  replyOnChatId = null;
  document.getElementById("reply-badge").classList.add("hidden");
  await refreshAll();
}

function setReply(chatId) {
  replyOnChatId = chatId;
  const b = document.getElementById("reply-badge");
  b.textContent = `Replying to #${chatId} (click to clear)`;
  b.classList.remove("hidden");
  b.onclick = () => {
    replyOnChatId = null;
    b.classList.add("hidden");
  };
}

async function reactToChat(chatId, reactionId) {
  try {
    await apiCall("/api/chat/react", "POST", { chat_id: chatId, reaction_id: reactionId });
    await refreshAll();
  } catch (err) {
    showToast(err.message || "Failed to send reaction", "err");
  }
}

async function notifyTyping() {
  const el = document.getElementById("chat-input");
  if (el && el.getAttribute("aria-invalid") === "true") {
    el.removeAttribute("aria-invalid");
  }
  if (!el || !el.value.trim()) return;
  if (appState.modem?.link_state !== "CONNECTED") return;
  if (
    (appState.modem?.tx_buffer_bytes || 0) > 0 ||
    appState.session?.currently_sending ||
    (appState.session?.in_queue?.length || 0) > 0
  ) {
    return;
  }
  const now = Date.now();
  if (now - lastTypingNotifyMs < TYPING_NOTIFY_COOLDOWN_MS) return;
  lastTypingNotifyMs = now;
  try {
    await apiCall("/api/chat/typing", "POST");
  } catch (err) {
    lastTypingNotifyMs = 0;
    console.warn("[XarAC] Typing indicator failed:", err);
  }
}

async function clearWatermark() {
  try {
    await apiCall("/api/chat/clear-watermark", "POST");
    showToast("Sent Clear Watermark (<CWM>)");
    await refreshAll();
  } catch (err) {
    showToast(err.message || "Failed to clear watermark", "err");
  }
}

async function clearSendingQueue() {
  await apiCall("/api/chat/queue/clear-sending", "POST");
  showToast("Flushed TX buffer & sent <MAB>");
  await refreshAll();
}

async function clearPendingQueue() {
  await apiCall("/api/chat/queue/clear-pending", "POST");
  showToast("Cleared pending queue");
  await refreshAll();
}

async function popQueueForEdit() {
  const res = await apiCall("/api/chat/queue/pop-edit", "POST");
  if (res.edited_text) {
    document.getElementById("chat-input").value = res.edited_text;
    showToast("Pulled queued message back into composer for editing");
  }
  await refreshAll();
}

async function sendBeaconNow() {
  await apiCall("/api/kiss/beacon", "POST");
  showToast("Transmitted Unconnected Beacon on KISS (:8100)");
  await refreshAll();
}

async function sendEmcommCheckin() {
  await apiCall("/api/kiss/emcomm-checkin", "POST");
  showToast("Transmitted EmComm Check-In (<EC>)");
  await refreshAll();
}

async function setUiMode(mode) {
  await apiCall("/api/config", "PUT", { ui_mode: mode });
  document.body.dataset.uiMode = mode;
  if (mode !== "EmComm") {
    emcommFilterOnly = false;
    const chk = document.getElementById("chk-emcomm-filter");
    if (chk) chk.checked = false;
  }
  showToast(`UI Mode switched to ${mode}`);
  await refreshAll();
}

async function toggleAutoBand(enabled) {
  try {
    await apiCall("/api/config", "PUT", { auto_band_enabled: Boolean(enabled) });
    const allowed = appState.scheduler?.auto_band_allowed || [];
    showToast(
      enabled
        ? `Auto-Band ENABLED (Allowed: ${allowed.join(", ") || "none"})`
        : "Auto-Band DISABLED — holding current band"
    );
    await refreshAll();
  } catch (err) {
    showToast(`Failed to toggle Auto-Band: ${err.message}`, "err");
    await refreshAll();
  }
}

function toggleEmcommFilter(enabled) {
  emcommFilterOnly = Boolean(enabled);
  if (lastHeardCache) renderHeard(lastHeardCache);
}

function insertEmcommSitrep() {
  const el = document.getElementById("chat-input");
  if (!el) return;
  const sitrep = "EMCOMM SITREP de <CALL> (<LOC>): OPS NORMAL, PWR/COMMS GREEN. STANDING BY.";
  el.value = (el.value ? el.value + " " : "") + sitrep;
  el.focus();
}

async function toggleAway() {
  const next = !(appState.station?.away_enabled);
  if (next) {
    manualAwaySuppressUntilMs = Date.now() + 1500;
  }
  await apiCall("/api/config", "PUT", { away_enabled: next });
  showToast(`Away Mode ${next ? "ENABLED" : "DISABLED"}`);
  await refreshAll();
}

async function togglePttDisable() {
  const next = !(appState.station?.ptt_disabled);
  await apiCall("/api/config", "PUT", { ptt_disabled: next });
  showToast(`PTT ${next ? "DISABLED (RX-only)" : "ENABLED"}`);
  await refreshAll();
}

async function toggleAutoLog(explicitVal = null) {
  const next = explicitVal === null ? !Boolean(appState.station?.grid_buster_auto_log_on_disconnect) : Boolean(explicitVal);
  try {
    await apiCall("/api/config", "PUT", { grid_buster_auto_log_on_disconnect: next });
    showToast(
      next
        ? "Auto-Log on Disconnect ENABLED (two-way interactive chat QSOs only; skips Away, VMail & BBS)"
        : "Auto-Log on Disconnect DISABLED (manual Log QSO only)"
    );
    await refreshAll();
    if (activeModalId === "modal-logqso") {
      await renderLogQsoModal(document.getElementById("modal-body"));
    }
  } catch (err) {
    showToast(`Failed to toggle Auto-Log: ${err.message}`, "err");
  }
}

function toggleDatastreamView() {
  toggleChatClassicView();
}

function switchModalTab(tabPrefix, tabName) {
  document.querySelectorAll(`[data-tabgroup="${tabPrefix}"]`).forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-tabtarget") === tabName);
  });
  document.querySelectorAll(`[data-panegroup="${tabPrefix}"]`).forEach((pane) => {
    pane.classList.toggle("active", pane.id === tabName);
  });
}

function openHistoryForCall(callsign) {
  document.getElementById("input-target-call").value = callsign;
  openModal("modal-history", callsign);
}

// ============================================================================
// UNIVERSAL MODAL ROUTER (ALL 17 INTERACTIVE VIEWS)
// ============================================================================

function setBackgroundInert(isInert) {
  document.querySelectorAll("header.topbar, section.vfobar, main.workspace, #emcomm-mode-banner").forEach((el) => {
    if (isInert) {
      el.setAttribute("inert", "");
    } else {
      el.removeAttribute("inert");
    }
  });
}

async function openModal(modalId, contextArg = null) {
  if (window.XaracMap) window.XaracMap.destroy();
  if (!activeModalId) {
    lastFocusedBeforeModal = document.activeElement;
  }
  activeModalId = modalId;
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  const title = document.getElementById("modal-title");
  const body = document.getElementById("modal-body");
  if (card) {
    card.classList.toggle("modal-wide", modalId === "modal-map" || modalId === "modal-help" || modalId === "modal-datastream" || modalId === "modal-vmail");
  }
  setBackgroundInert(true);
  backdrop.classList.remove("hidden");

  try {
    if (modalId === "modal-datastream") {
      title.textContent = "RAW OPERATIONAL DATASTREAM (RF LINK, QSY & MODEM LOG)";
      await renderDatastreamModal(body);
    } else if (modalId === "modal-settings") {
      title.textContent = "⚙ STATION, MODEM (xara) & RADIO (rigctld) SETTINGS";
      await renderSettingsModal(body);
    } else if (modalId === "modal-help") {
      title.textContent = "? XARAC OPERATOR HELP, QUICK START & PROTOCOL GUIDE";
      renderHelpModal(body);
    } else if (modalId === "modal-cq") {
      title.textContent = "CALL CQ & AUTO-QSY SLOT SELECTOR";
      renderCqModal(body);
    } else if (modalId === "modal-broadcast") {
      title.textContent = "UNCONNECTED KISS BROADCAST (:8100)";
      await renderBroadcastModal(body, contextArg || "ALL");
    } else if (modalId === "modal-vmail") {
      title.textContent = "VMAIL MAILBOX, PARKING & TEMPLATES";
      let targetFolder = 1;
      const targetGuid = typeof contextArg === "string" && contextArg.trim() ? contextArg.trim() : null;
      if (targetGuid) {
        try {
          const allVmails = await apiCall("/api/vmail");
          const match = (allVmails || []).find((v) => String(v.guid || "") === targetGuid);
          if (match && Number(match.folder_id) >= 1 && Number(match.folder_id) <= 5) {
            targetFolder = Number(match.folder_id);
          }
        } catch {
          // Default to Inbox if folder lookup fails
        }
      }
      await renderVmailModal(body, targetFolder, targetGuid);
    } else if (modalId === "modal-files") {
      title.textContent = "FILE TRANSFER MANAGER (<SFS> / <SFB>)";
      await renderFilesModal(body);
    } else if (modalId === "modal-shrinker") {
      title.textContent = "IMAGE SHRINKER & VARA TRANSMISSION ESTIMATOR";
      renderShrinkerModal(body);
    } else if (modalId === "modal-bbs") {
      title.textContent = "XARAC BULLETIN BOARD SYSTEM (BBS)";
      await renderBbsModal(body);
    } else if (modalId === "modal-inquire") {
      title.textContent = "REMOTE INQUIRE & PEEKING TOOLS";
      renderInquireModal(body);
    } else if (modalId === "modal-alerts") {
      title.textContent = "ALERT CENTER (@TAGS & WATCHED CALLSIGNS)";
      await renderAlertsModal(body);
    } else if (modalId === "modal-history") {
      title.textContent = "CALLSIGN HISTORY DOSSIER & CONTACT RECORD";
      const target = contextArg || appState.session?.partner?.callsign || document.getElementById("input-target-call").value.trim() || "W1AW";
      await renderHistoryModal(body, target);
    } else if (modalId === "modal-path") {
      title.textContent = "PROPAGATION PATH ANALYZER & LIVE RF PATH FINDER";
      await renderPathModal(body);
    } else if (modalId === "modal-map") {
      title.textContent = "INTERACTIVE STATION & PROPAGATION MAP";
      await renderMapModal(body);
    } else if (modalId === "modal-stats") {
      title.textContent = "STATION STATISTICS & BAND ANALYTICS";
      await renderStatsModal(body);
    } else if (modalId === "modal-scheduler") {
      title.textContent = "AUTO-BAND (PSKREPORTER), ALLOWED BANDS & SCANNER";
      await renderSchedulerModal(body);
    } else if (modalId === "modal-ale") {
      title.textContent = "AUTOMATIC LINK ESTABLISHMENT (MULTI-BAND ALE)";
      await renderAleModal(body, contextArg || "");
    } else if (modalId === "modal-canned") {
      title.textContent = "CANNED MESSAGES (F1-F5), MACROS & GESTURE REACTIONS";
      await renderCannedModal(body);
    } else if (modalId === "modal-games") {
      title.textContent = "HAMPLAY MINI-GAMES (TIC-TAC-TOE & CONNECT-4)";
      renderGamesModal(body);
    } else if (modalId === "modal-qsl") {
      title.textContent = "VISUAL QSL CARD GENERATOR & HF TRANSFER";
      renderQslModal(body);
    } else if (modalId === "modal-logqso") {
      title.textContent = "LOG QSO (WAVELOG VIA GRID BUSTER) & ADIF EXPORT";
      await renderLogQsoModal(body);
    }
    wireAccessibleHints(body);
    if (!card?.contains(document.activeElement)) {
      const firstFocus = card?.querySelector("input, select, textarea, button");
      if (firstFocus && typeof firstFocus.focus === "function") {
        firstFocus.focus();
      }
    }
  } catch (err) {
    body.innerHTML = `<div class="section-box"><p style="color:var(--danger);">Error loading view: ${escHtml(err.message)}</p></div>`;
  }
}

function closeAllModals() {
  if (window.XaracMap) window.XaracMap.destroy();
  activeModalId = null;
  activeVmailReadGuid = null;
  const card = document.getElementById("modal-card");
  if (card) card.classList.remove("modal-wide");
  document.getElementById("modal-backdrop").classList.add("hidden");
  setBackgroundInert(false);
  if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
    try {
      lastFocusedBeforeModal.focus();
    } catch {
      // Ignore detached elements
    }
  }
  lastFocusedBeforeModal = null;
}

// ============================================================================
// 0. RAW OPERATIONAL DATASTREAM MODAL (`modal-datastream`)
// ============================================================================
async function renderDatastreamModal(body) {
  const dsTtl = Number(appState.station?.datastream_ttl_days ?? 14);
  const cqTtl = Number(appState.station?.cqframe_ttl_days ?? 30);
  body.innerHTML = `
    <div class="section-box">
      <div class="datastream-modal-toolbar">
        <label for="ds-modal-search" class="visually-hidden">Filter DataStream log</label>
        <input id="ds-modal-search" type="text" value="${escHtml(lastDatastreamSearch)}" placeholder="Filter by callsign or text (e.g. QSY, SNR, EMAIL, KD6HWZ)..." oninput="lastDatastreamSearch = this.value; refreshDatastreamModalTable()" />
        <button type="button" class="btn-sm btn-accent" onclick="refreshDatastreamModalTable()">↻ Refresh</button>
        <button type="button" class="btn-sm btn-warn" onclick="pruneDatastreamNow()" title="Delete expired raw DataStream &amp; Beacon/CQ rows older than configured TTL (never touches Station P2P Chat or VMail)">Prune Expired Now</button>
      </div>
      <div class="muted" style="margin-top:4px;">
        Retention TTL: Raw DataStream <strong>${dsTtl > 0 ? `${dsTtl} days` : "Forever"}</strong> · Heard Beacons/CQs <strong>${cqTtl > 0 ? `${cqTtl} days` : "Forever"}</strong> · Station P2P Chat, VMails, QSOs &amp; Contacts are <strong>Permanent</strong> (edit in Settings).
      </div>
    </div>
    <div class="section-box">
      <div tabindex="0" role="region" aria-label="Raw DataStream Log Table" class="table-wrapper" style="max-block-size:min(520px, 65vh);">
        <table class="modal-table">
          <thead>
            <tr>
              <th scope="col" style="width:155px;">UTC Time</th>
              <th scope="col" style="width:105px;">Callsign</th>
              <th scope="col">Raw Link / QSY / Modem Event</th>
            </tr>
          </thead>
          <tbody id="datastream-modal-tbody">
            <tr><td colspan="3" class="muted">Loading DataStream...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  `;
  await refreshDatastreamModalTable();
}

async function refreshDatastreamModalTable() {
  const tbody = document.getElementById("datastream-modal-tbody");
  if (!tbody) return;
  const q = new URLSearchParams({ limit: "300" });
  if (lastDatastreamSearch.trim()) q.set("search", lastDatastreamSearch.trim());
  try {
    const rows = await apiCall(`/api/chat/datastream?${q.toString()}`);
    if (!rows || !rows.length) {
      tbody.innerHTML = `<tr><td colspan="3" class="muted">No matching operational DataStream rows recorded.</td></tr>`;
      return;
    }
    tbody.innerHTML = rows
      .slice()
      .reverse()
      .map(
        (r) => `<tr>
          <td>${escHtml(String(r.creation_time || "").replace("T", " ").slice(0, 19))}</td>
          <td><strong style="cursor:pointer;color:var(--accent);" onclick="openHistoryForCall('${escHtml(r.callsign || "")}')">${escHtml(r.callsign || "")}</strong></td>
          <td style="white-space:pre-wrap;word-break:break-word;">${escHtml(r.entry || "")}</td>
        </tr>`
      )
      .join("");
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="3" style="color:var(--danger);">Failed to load DataStream: ${escHtml(err.message)}</td></tr>`;
  }
}

async function pruneDatastreamNow() {
  try {
    const res = await apiCall("/api/datastream/prune", "POST", {});
    showToast(`Pruned ${res.datastream_deleted || 0} DataStream row(s) and ${res.cqframe_deleted || 0} Beacon/CQ row(s)`);
    await refreshDatastreamModalTable();
  } catch (err) {
    showToast(`Prune failed: ${err.message}`, "err");
  }
}

// ============================================================================
// 1. SETTINGS MODAL (`modal-settings`)
// ============================================================================
async function renderSettingsModal(body) {
  const [cfg, dbStatus] = await Promise.all([
    apiCall("/api/config"),
    apiCall("/api/database/status").catch(() => null),
  ]);
  const tlsState = appState.tls || {};
  const tlsBadge = tlsState.active
    ? `<span class="badge badge-ok">HTTPS Active</span>`
    : `<span class="badge badge-warn">HTTP Only</span>`;
  const tlsRestartBadge = tlsState.restart_required
    ? `<span class="badge badge-warn">Restart Required</span>`
    : "";
  const dbActiveBackend = String(dbStatus?.active_backend || appState.database?.active_backend || "sqlite");
  const dbBadge = dbActiveBackend === "mysql"
    ? `<span class="badge badge-ok">MySQL / MariaDB</span>`
    : `<span class="badge badge-info">SQLite (Local)</span>`;
  body.innerHTML = `<form id="settings-form" onsubmit="event.preventDefault()">
    <div class="tab-bar">
      <button type="button" class="tab-btn active" data-tabgroup="cfg" data-tabtarget="cfg-tab-station" onclick="switchModalTab('cfg', 'cfg-tab-station')">1. Station &amp; Profile</button>
      <button type="button" class="tab-btn" data-tabgroup="cfg" data-tabtarget="cfg-tab-rig" onclick="switchModalTab('cfg', 'cfg-tab-rig')">2. Radio Control (rigctld)</button>
      <button type="button" class="tab-btn" data-tabgroup="cfg" data-tabtarget="cfg-tab-modem" onclick="switchModalTab('cfg', 'cfg-tab-modem')">3. Modem (xara TCP)</button>
      <button type="button" class="tab-btn" data-tabgroup="cfg" data-tabtarget="cfg-tab-slots" onclick="switchModalTab('cfg', 'cfg-tab-slots')">4. Slots, QSY &amp; Beacons</button>
      <button type="button" class="tab-btn" data-tabgroup="cfg" data-tabtarget="cfg-tab-integrations" onclick="switchModalTab('cfg', 'cfg-tab-integrations')">5. Files, BBS, Gateways &amp; Grid Buster</button>
      <button type="button" class="tab-btn" data-tabgroup="cfg" data-tabtarget="cfg-tab-database" onclick="switchModalTab('cfg', 'cfg-tab-database')">6. Database Storage</button>
    </div>

    <!-- Tab 1: Station & Profile -->
    <div id="cfg-tab-station" class="tab-pane active" data-panegroup="cfg">
      <div class="section-box">
        <h4>STATION IDENTITY &amp; OPERATOR PROFILE</h4>
        <div class="form-grid">
          <div class="form-group">
            <label>Base Callsign</label>
            <input id="cfg-callsign" type="text" value="${escHtml(cfg.callsign)}" />
          </div>
          <div class="form-group">
            <label>Full Callsign (Compound / Portable)</label>
            <input id="cfg-full_callsign" type="text" value="${escHtml(cfg.full_callsign)}" />
          </div>
          <div class="form-group">
            <label>Maidenhead Grid Locator (6-char)</label>
            <input id="cfg-locator" type="text" value="${escHtml(cfg.locator)}" />
          </div>
          <div class="form-group">
            <label>Operator Name</label>
            <input id="cfg-name" type="text" value="${escHtml(cfg.name)}" />
          </div>
          <div class="form-group">
            <label>QTH (City / State / Country)</label>
            <input id="cfg-qth" type="text" value="${escHtml(cfg.qth)}" />
          </div>
          <div class="form-group">
            <label>Operator Email</label>
            <input id="cfg-email" type="text" value="${escHtml(cfg.email)}" />
          </div>
          <div class="form-group">
            <label>Transceiver (Rig)</label>
            <input id="cfg-rig" type="text" value="${escHtml(cfg.rig)}" />
          </div>
          <div class="form-group">
            <label>TX Power</label>
            <input id="cfg-power" type="text" value="${escHtml(cfg.power)}" />
          </div>
          <div class="form-group">
            <label>Antenna</label>
            <input id="cfg-antenna" type="text" value="${escHtml(cfg.antenna)}" />
          </div>
          <div class="form-group">
            <label>Age</label>
            <input id="cfg-age" type="text" value="${escHtml(cfg.age)}" />
          </div>
          <div class="form-group">
            <label>Profession</label>
            <input id="cfg-profession" type="text" value="${escHtml(cfg.profession)}" />
          </div>
          <div class="form-group">
            <label>Hobbies</label>
            <input id="cfg-hobbies" type="text" value="${escHtml(cfg.hobbies)}" />
          </div>
        </div>
      </div>

      <div class="section-box">
        <h4>WELCOME MESSAGE, AWAY MODE &amp; UI PREFERENCES</h4>
        <div class="form-grid">
          <div class="form-group">
            <label>UI Mode</label>
            <select id="cfg-ui_mode">
              <option value="Advanced" ${cfg.ui_mode === "Advanced" ? "selected" : ""}>Advanced</option>
              <option value="Simple" ${cfg.ui_mode === "Simple" ? "selected" : ""}>Simple</option>
              <option value="EmComm" ${cfg.ui_mode === "EmComm" ? "selected" : ""}>EmComm</option>
            </select>
          </div>
          <div class="form-group">
            <label>Default Chat View</label>
            <select id="cfg-datastream_view">
              <option value="Tabular" ${cfg.datastream_view === "Tabular" ? "selected" : ""}>Chat Bubbles</option>
              <option value="Classic" ${cfg.datastream_view === "Classic" ? "selected" : ""}>Classic Terminal</option>
            </select>
          </div>
          <div class="form-group">
            <label for="cfg-auto_away_timeout_sec">Auto-Away Idle Timeout (Seconds)</label>
            <input id="cfg-auto_away_timeout_sec" type="number" min="15" value="${cfg.auto_away_timeout_sec ?? 120}" />
          </div>
          <div class="form-group">
            <label for="cfg-previous_chats_preload_count">Preload Previous Chats Count</label>
            <input id="cfg-previous_chats_preload_count" type="number" min="0" max="100" value="${cfg.previous_chats_preload_count ?? 10}" />
          </div>
          <div class="form-group">
            <label for="cfg-datastream_ttl_days">Raw DataStream TTL (Days, 0 = Forever)</label>
            <input id="cfg-datastream_ttl_days" type="number" min="0" value="${cfg.datastream_ttl_days ?? 14}" />
          </div>
          <div class="form-group">
            <label for="cfg-cqframe_ttl_days">Heard Beacons/CQs TTL (Days, 0 = Forever)</label>
            <input id="cfg-cqframe_ttl_days" type="number" min="0" value="${cfg.cqframe_ttl_days ?? 30}" />
          </div>
          <div class="form-group full-width">
            <label>Welcome Message Template</label>
            <input id="cfg-welcome_message" type="text" value="${escHtml(cfg.welcome_message)}" />
          </div>
          <div class="form-group full-width">
            <label>Away Mode Auto-Reply Message</label>
            <input id="cfg-away_message" type="text" value="${escHtml(cfg.away_message)}" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row"><input id="cfg-auto_away_enabled" type="checkbox" ${cfg.auto_away_enabled !== false ? "checked" : ""} /> Auto-Enable Away After Idle Timeout (Click UI to Wake)</label>
          <label class="checkbox-row" title="Automatically accept incoming partner QSY invitations and auto-move off Calling Frequency when calling an &lt;AWQ&gt; station"><input id="cfg-auto_accept_qsy" type="checkbox" ${cfg.auto_accept_qsy !== false ? "checked" : ""} /> Auto-Accept Incoming QSY &amp; Auto-Move on &lt;AWQ&gt;</label>
          <label class="checkbox-row"><input id="cfg-away_auto_qsy" type="checkbox" ${cfg.away_auto_qsy ? "checked" : ""} /> Away Auto-QSY (&lt;AWQ&gt;) on Incoming Connects</label>
          <label class="checkbox-row"><input id="cfg-send_welcome_on_connect" type="checkbox" ${cfg.send_welcome_on_connect ? "checked" : ""} /> Send Welcome on Connect</label>
          <label class="checkbox-row"><input id="cfg-delay_welcome_until_qsy" type="checkbox" ${cfg.delay_welcome_until_qsy ? "checked" : ""} /> Delay Welcome Until QSY off CF</label>
          <label class="checkbox-row"><input id="cfg-send_welcome_when_away" type="checkbox" ${cfg.send_welcome_when_away ? "checked" : ""} /> Send Welcome When Away</label>
          <label class="checkbox-row"><input id="cfg-zero_slash" type="checkbox" ${cfg.zero_slash ? "checked" : ""} /> Render Slashed Zero (Ø)</label>
        </div>
      </div>
    </div>

    <!-- Tab 2: Radio Control (rigctld) -->
    <div id="cfg-tab-rig" class="tab-pane" data-panegroup="cfg">
      <div class="section-box">
        <h4>HAMLIB rigctld TCP CONNECTION &amp; 7-STEP DIGITAL CONDITIONING</h4>
        <div class="form-grid">
          <div class="form-group">
            <label>rigctld Host / IP</label>
            <input id="cfg-rigctld_host" type="text" value="${escHtml(cfg.rigctld_host)}" />
          </div>
          <div class="form-group">
            <label>rigctld TCP Port (Default 4532)</label>
            <input id="cfg-rigctld_port" type="number" value="${cfg.rigctld_port}" />
          </div>
          <div class="form-group">
            <label>Target VFO</label>
            <select id="cfg-rigctld_target_vfo">
              <option value="VFOA" ${cfg.rigctld_target_vfo === "VFOA" ? "selected" : ""}>VFOA</option>
              <option value="VFOB" ${cfg.rigctld_target_vfo === "VFOB" ? "selected" : ""}>VFOB</option>
            </select>
          </div>
          <div class="form-group">
            <label>Default Digital Mode</label>
            <select id="cfg-rigctld_default_mode">
              <option value="PKTUSB" ${cfg.rigctld_default_mode === "PKTUSB" ? "selected" : ""}>PKTUSB (USB-D)</option>
              <option value="USB" ${cfg.rigctld_default_mode === "USB" ? "selected" : ""}>USB</option>
              <option value="PKTFM" ${cfg.rigctld_default_mode === "PKTFM" ? "selected" : ""}>PKTFM (VHF/UHF)</option>
              <option value="FM" ${cfg.rigctld_default_mode === "FM" ? "selected" : ""}>FM</option>
            </select>
          </div>
          <div class="form-group">
            <label>IF Passband Width (Hz)</label>
            <input id="cfg-rigctld_default_passband_hz" type="number" value="${cfg.rigctld_default_passband_hz}" />
          </div>
          <div class="form-group">
            <label>Default Calling Frequency (Hz)</label>
            <input id="cfg-rigctld_default_cf_hz" type="number" value="${cfg.rigctld_default_cf_hz}" />
          </div>
          <div class="form-group">
            <label>Target RF Power Drive (0.05 – 1.00)</label>
            <input id="cfg-rigctld_target_rfpower" type="number" step="0.05" min="0.05" max="1.0" value="${cfg.rigctld_target_rfpower}" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row"><input id="cfg-rigctld_init_on_startup" type="checkbox" ${cfg.rigctld_init_on_startup ? "checked" : ""} /> Run 7-Step Radio Conditioning on Startup</label>
          <label class="checkbox-row"><input id="cfg-rigctld_disable_split" type="checkbox" ${cfg.rigctld_disable_split ? "checked" : ""} /> Force Split OFF (S 0 VFOA)</label>
          <label class="checkbox-row"><input id="cfg-rigctld_tune_default_cf_on_startup" type="checkbox" ${cfg.rigctld_tune_default_cf_on_startup ? "checked" : ""} /> Tune Default Calling Freq on Startup</label>
          <label class="checkbox-row"><input id="cfg-rigctld_open_squelch" type="checkbox" ${cfg.rigctld_open_squelch ? "checked" : ""} /> Open Squelch (L SQL 0.0)</label>
          <label class="checkbox-row"><input id="cfg-rigctld_disable_nb_nr" type="checkbox" ${cfg.rigctld_disable_nb_nr ? "checked" : ""} /> Disable NB / NR / ANF DSP Filters</label>
          <label class="checkbox-row"><input id="cfg-rigctld_auto_fix_drift_before_tx" type="checkbox" ${cfg.rigctld_auto_fix_drift_before_tx ? "checked" : ""} /> Auto-Correct Mode/Split Drift Before TX</label>
          <label class="checkbox-row" title="Leave unchecked when xara controls PTT directly via --ptt rigctld:..."><input id="cfg-rigctld_ptt_enabled" type="checkbox" ${cfg.rigctld_ptt_enabled ? "checked" : ""} /> Send PTT (T 1 / T 0) via rigctld (Unchecked = xara owns PTT)</label>
        </div>
      </div>
    </div>

    <!-- Tab 3: Modem (xara TCP) -->
    <div id="cfg-tab-modem" class="tab-pane" data-panegroup="cfg">
      <div class="section-box">
        <h4>OPEN-SOURCE xara MODEM TCP ENDPOINTS</h4>
        <div class="form-grid">
          <div class="form-group">
            <label>xara Modem Host / IP</label>
            <input id="cfg-xara_host" type="text" value="${escHtml(cfg.xara_host)}" />
          </div>
          <div class="form-group">
            <label>Control Socket Port (Default 8300)</label>
            <input id="cfg-xara_control_port" type="number" value="${cfg.xara_control_port}" />
          </div>
          <div class="form-group">
            <label>Data Stream Socket Port (Default 8301)</label>
            <input id="cfg-xara_data_port" type="number" value="${cfg.xara_data_port}" />
          </div>
          <div class="form-group">
            <label>AX.25 KISS Socket Port (Default 8100)</label>
            <input id="cfg-xara_kiss_port" type="number" value="${cfg.xara_kiss_port}" />
          </div>
          <div class="form-group">
            <label>Optional Monitor Host</label>
            <input id="cfg-xara_monitor_host" type="text" value="${escHtml(cfg.xara_monitor_host)}" />
          </div>
          <div class="form-group">
            <label>Optional Monitor Port (8350)</label>
            <input id="cfg-xara_monitor_port" type="number" value="${cfg.xara_monitor_port}" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row"><input id="cfg-ptt_disabled" type="checkbox" ${cfg.ptt_disabled ? "checked" : ""} /> Disable PTT (Receive-Only Testing Mode)</label>
          <label class="checkbox-row"><input id="cfg-ignore_dcd" type="checkbox" ${cfg.ignore_dcd ? "checked" : ""} /> Ignore DCD / Carrier Detect Busy Lock</label>
        </div>
      </div>
    </div>

    <!-- Tab 4: Slots, QSY & Beacons -->
    <div id="cfg-tab-slots" class="tab-pane" data-panegroup="cfg">
      <div class="section-box">
        <h4>FREQUENCY SLOTS, QSY TIMERS &amp; BEACON INTERVALS</h4>
        <div class="form-grid">
          <div class="form-group">
            <label>HF Slot Step (Hz)</label>
            <input id="cfg-hf_slot_step_hz" type="number" value="${cfg.hf_slot_step_hz}" />
          </div>
          <div class="form-group">
            <label>Satellite Slot Step (Hz)</label>
            <input id="cfg-sat_slot_step_hz" type="number" value="${cfg.sat_slot_step_hz}" />
          </div>
          <div class="form-group">
            <label>CQ Slot Wait Countdown (Seconds)</label>
            <input id="cfg-cq_slot_wait_seconds" type="number" value="${cfg.cq_slot_wait_seconds}" />
          </div>
          <div class="form-group">
            <label>Calling Freq QSO Warning (Seconds)</label>
            <input id="cfg-cf_qso_warning_seconds" type="number" value="${cfg.cf_qso_warning_seconds}" />
          </div>
          <div class="form-group">
            <label>Allowed QSY Excursion from CF (Hz)</label>
            <input id="cfg-allowed_qsy_range_hz" type="number" value="${cfg.allowed_qsy_range_hz}" />
          </div>
          <div class="form-group">
            <label>Beacon Interval (Minutes)</label>
            <input id="cfg-beacon_interval_min" type="number" value="${cfg.beacon_interval_min}" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row"><input id="cfg-auto_return_cf_on_disconnect" type="checkbox" ${cfg.auto_return_cf_on_disconnect ? "checked" : ""} /> Auto-Return to Calling Freq on Disconnect</label>
          <label class="checkbox-row"><input id="cfg-beacon_enabled" type="checkbox" ${cfg.beacon_enabled ? "checked" : ""} /> Enable Periodic Unconnected Beacons</label>
        </div>
      </div>
    </div>

    <!-- Tab 5: Files, BBS, Privacy, Gateways & Grid Buster -->
    <div id="cfg-tab-integrations" class="tab-pane" data-panegroup="cfg">
      <div class="section-box">
        <h4>FILE TRANSFER, BBS &amp; CLUSTER</h4>
        <div class="form-grid">
          <div class="form-group">
            <label title="Incoming files larger than this byte threshold pause for manual operator approval">Incoming File Size Gate Limit (Bytes)</label>
            <input id="cfg-incoming_file_size_limit" type="number" value="${cfg.incoming_file_size_limit}" />
          </div>
          <div class="form-group">
            <label title="Identifier for this station instance in SQLite cluster tracking">Cluster Instance Name</label>
            <input id="cfg-cluster_instance_name" type="text" value="${escHtml(cfg.cluster_instance_name)}" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row" title="Zlib-compress outbound binary files before HF transmission"><input id="cfg-compress_files_before_send" type="checkbox" ${cfg.compress_files_before_send ? "checked" : ""} /> GZip-Compress Outbound Files</label>
          <label class="checkbox-row" title="Allow connected remote stations to browse (&lt;BLR&gt;) and download (&lt;BG:&gt;) files uploaded to your BBS folder"><input id="cfg-bbs_enabled" type="checkbox" ${cfg.bbs_enabled ? "checked" : ""} /> Enable Station BBS</label>
          <label class="checkbox-row" title="Allow remote stations to park store-and-forward VMails on your station for relay delivery"><input id="cfg-vmail_parking_enabled" type="checkbox" ${cfg.vmail_parking_enabled ? "checked" : ""} /> Allow VMail Relay Parking</label>
          <label class="checkbox-row" title="Enable Multi-Rig Cluster instance tracking"><input id="cfg-cluster_enabled" type="checkbox" ${cfg.cluster_enabled ? "checked" : ""} /> Enable Multi-Rig Cluster Mode</label>
        </div>
      </div>

      <div class="section-box">
        <h4>HANDS-OFF VMAIL AUTOMATION &amp; RESPECTFUL RF PACING</h4>
        <div class="form-grid">
          <label class="checkbox-row" title="Automatically attempt direct delivery, gather path data, watch for the recipient, and fall back to scored relay parking for Outbox VMails"><input id="cfg-vmail_auto_deliver_enabled" type="checkbox" ${cfg.vmail_auto_deliver_enabled !== false ? "checked" : ""} /> Enable Hands-Off Outbox Auto-Delivery</label>
          <label class="checkbox-row" title="Automatically connect and collect waiting VMails when a relay sends &lt;SMP&gt;/&lt;SMU&gt; addressed to your callsign"><input id="cfg-vmail_auto_pickup_enabled" type="checkbox" ${cfg.vmail_auto_pickup_enabled !== false ? "checked" : ""} /> Auto-Pickup Waiting VMails on &lt;SMP&gt;/&lt;SMU&gt;</label>
          <label class="checkbox-row" title="Automatically park on the highest-scored two-hop &lt;S:V&gt; relay when the watch window expires (uncheck to confirm manually)"><input id="cfg-vmail_auto_park_enabled" type="checkbox" ${cfg.vmail_auto_park_enabled !== false ? "checked" : ""} /> Auto-Park on Best Relay After Watch</label>
          <label class="checkbox-row" title="During the watch window, follow fresh PSKReporter VARAC spots for the recipient across Allowed Bands"><input id="cfg-vmail_auto_watch_follow_spots" type="checkbox" ${cfg.vmail_auto_watch_follow_spots !== false ? "checked" : ""} /> Follow Recipient PSKReporter Spots Across Allowed Bands</label>
          <label class="checkbox-row" title="Automatically deliver callsign-free Email Gateway Outbox VMails to the strongest recent &lt;S:E&gt; gateway"><input id="cfg-vmail_auto_deliver_email_gw" type="checkbox" ${cfg.vmail_auto_deliver_email_gw !== false ? "checked" : ""} /> Auto-Deliver Email Gateway Outbox VMails</label>
        </div>
        <div class="form-grid" style="margin-top:8px;">
          <div class="form-group">
            <label for="cfg-vmail_auto_watch_minutes" title="Minutes to park on band watching for the recipient's beacon before falling back to relay parking (5–1440)">Direct Watch Window (Minutes)</label>
            <input id="cfg-vmail_auto_watch_minutes" type="number" min="5" max="1440" value="${Number(cfg.vmail_auto_watch_minutes || 120)}" />
          </div>
          <div class="form-group">
            <label for="cfg-vmail_auto_min_tx_interval_sec" title="Minimum quiet interval between unattended automated RF TX attempts across all jobs (15–600s)">Min Automated TX Gap (Sec)</label>
            <input id="cfg-vmail_auto_min_tx_interval_sec" type="number" min="15" max="600" value="${Number(cfg.vmail_auto_min_tx_interval_sec || 60)}" />
          </div>
          <div class="form-group">
            <label for="cfg-vmail_auto_max_tx_per_hour" title="Maximum unattended automated RF TX bursts per rolling 60-minute window to keep bands respectful (1–30)">Max Automated TX / Hour</label>
            <input id="cfg-vmail_auto_max_tx_per_hour" type="number" min="1" max="30" value="${Number(cfg.vmail_auto_max_tx_per_hour || 8)}" />
          </div>
          <div class="form-group">
            <label for="cfg-vmail_auto_pf_cooldown_sec" title="Minimum seconds between RF Path Finder (^TARGET) queries for the same callsign (300–7200s)">Path Finder Cooldown (Sec)</label>
            <input id="cfg-vmail_auto_pf_cooldown_sec" type="number" min="300" max="7200" value="${Number(cfg.vmail_auto_pf_cooldown_sec || 1800)}" />
          </div>
          <div class="form-group">
            <label for="cfg-vmail_auto_pickup_cooldown_sec" title="Per-relay backoff between automatic &lt;SMP&gt; pickup attempts (60–7200s)">Auto-Pickup Relay Backoff (Sec)</label>
            <input id="cfg-vmail_auto_pickup_cooldown_sec" type="number" min="60" max="7200" value="${Number(cfg.vmail_auto_pickup_cooldown_sec || 900)}" />
          </div>
          <div class="form-group">
            <label for="cfg-vmail_auto_pickup_idle_disconnect_sec" title="Seconds to wait after last &lt;SMR&gt; during auto-pickup before disconnecting cleanly (5–60s)">Pickup Idle Disconnect (Sec)</label>
            <input id="cfg-vmail_auto_pickup_idle_disconnect_sec" type="number" min="5" max="60" value="${Number(cfg.vmail_auto_pickup_idle_disconnect_sec || 15)}" />
          </div>
        </div>
      </div>

      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <h4 style="border:none;padding:0;">VMAIL EMAIL GATEWAY (CLUSTER POSTFIX SMTP)</h4>
          <button type="button" class="btn-xs btn-accent" onclick="testSmtpRelay()" title="Run a safe EHLO + NOOP check against the configured Postfix SMTP relay (sends no mail)">Test Postfix SMTP</button>
        </div>
        <div class="form-grid">
          <div class="form-group">
            <label title="Outbound SMTP relay hostname (e.g. localhost or mail.example.org)">SMTP Host</label>
            <input id="cfg-smtp_host" type="text" value="${escHtml(cfg.smtp_host)}" placeholder="mail.example.org" />
          </div>
          <div class="form-group">
            <label title="Postfix SMTP relay port (default 25 for internal cluster Postfix)">SMTP Port</label>
            <input id="cfg-smtp_port" type="number" value="${cfg.smtp_port}" />
          </div>
          <div class="form-group">
            <label title="Optional envelope From address (defaults to your Station Operator Email if blank)">SMTP From Address (Optional)</label>
            <input id="cfg-smtp_from" type="text" value="${escHtml(cfg.smtp_from || "")}" placeholder="Defaults to Station Email" />
          </div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row" title="Accept RF VMails tagged &lt;RE:user@domain&gt;, advertise EmailGW on beacons, and relay via Postfix SMTP"><input id="cfg-email_gateway_enabled" type="checkbox" ${cfg.email_gateway_enabled ? "checked" : ""} /> Enable VMail Email Gateway</label>
          <label class="checkbox-row" title="Upgrade SMTP session with STARTTLS (leave unchecked for internal port-25 Postfix relay)"><input id="cfg-smtp_use_tls" type="checkbox" ${cfg.smtp_use_tls ? "checked" : ""} /> Use SMTP STARTTLS</label>
        </div>
        <div id="smtp-test-result" class="muted"></div>
      </div>

      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <h4 style="border:none;padding:0;">AI CHAT GATEWAY (AI: PREFIX VIA AI-GATEWAY)</h4>
          <button type="button" class="btn-xs btn-accent" onclick="testAiGateway()" title="Send a live test prompt to ai-gateway using the selected model">Test AI Gateway</button>
        </div>
        <div class="form-grid">
          <div class="form-group">
            <label title="OpenAI-compatible LLM base URL (e.g. Ollama at http://localhost:11434)">AI Gateway Base URL</label>
            <input id="cfg-ai_gateway_url" type="text" value="${escHtml(cfg.ai_gateway_url || "")}" placeholder="http://localhost:11434" />
          </div>
          <div class="form-group">
            <label title="Exact Ollama / OpenAI model ID hosted behind ai-gateway">AI Model Name</label>
            <input id="cfg-ai_model_name" type="text" value="${escHtml(cfg.ai_model_name || "qwen3.5:0.8b")}" />
          </div>
          <div class="form-group">
            <label title="Hard character limit for over-the-air HF replies to keep VARA TX duration short">Max HF Reply Chars</label>
            <input id="cfg-ai_max_response_chars" type="number" min="80" max="1000" value="${cfg.ai_max_response_chars || 380}" />
          </div>
        </div>
        <label class="checkbox-row" title="Respond automatically to connected RF stations typing 'AI: &lt;question&gt;' via ai-gateway and advertise AI on beacons"><input id="cfg-ai_gateway_enabled" type="checkbox" ${cfg.ai_gateway_enabled ? "checked" : ""} /> Enable AI Chat Gateway (AI: prefix)</label>
        <div id="ai-test-result" class="muted"></div>
      </div>

      <div class="section-box">
        <h4>PRIVACY &amp; REMOTE PEEKING PERMISSIONS</h4>
        <div class="form-grid">
          <label class="checkbox-row" title="Reply with rig, power, antenna &amp; operator profile when a partner sends &lt;INFO&gt;"><input id="cfg-allow_info_inquire" type="checkbox" ${cfg.allow_info_inquire ? "checked" : ""} /> Allow Station Profile Inquire (&lt;INFO&gt;)</label>
          <label class="checkbox-row" title="Allow partners to peek your recent heard stations (&lt;LHR&gt; / &lt;LHC:&gt;)"><input id="cfg-allow_last_heard_peeking" type="checkbox" ${cfg.allow_last_heard_peeking ? "checked" : ""} /> Allow Last Heard Peeking (&lt;LHR&gt;)</label>
          <label class="checkbox-row" title="Allow partners to peek your daily UTC frequency schedule (&lt;FSR&gt;)"><input id="cfg-allow_schedule_peeking" type="checkbox" ${cfg.allow_schedule_peeking ? "checked" : ""} /> Allow Schedule Peeking (&lt;FSR&gt;)</label>
          <label class="checkbox-row" title="Allow partners to check if you hold parked VMails for them (&lt;VRP&gt;)"><input id="cfg-allow_vmail_peeking" type="checkbox" ${cfg.allow_vmail_peeking ? "checked" : ""} /> Allow VMail Parking Peeking (&lt;VRP&gt;)</label>
          <label class="checkbox-row" title="Allow EmComm Net Control to peek your last 5 connections (&lt;LCR&gt;)"><input id="cfg-allow_emcomm_peeking" type="checkbox" ${cfg.allow_emcomm_peeking ? "checked" : ""} /> Allow EmComm Connections Peeking (&lt;LCR&gt;)</label>
        </div>
      </div>

      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <h4 style="border:none;padding:0;">GRID BUSTER (TX INTERLOCK, WAVELOG QSO LOGGING &amp; PSKREPORTER)</h4>
          <button type="button" id="btn-test-interlock" class="btn-xs btn-accent">Test TX Interlock</button>
        </div>
        <p class="muted">Connects XarAC to Grid Buster for bidirectional multi-radio TX interlock (preventing simultaneous RF transmissions across shack transceivers), Wavelog QSO logging (<code>POST /api/qso</code>), and live PSKReporter corridor spots.</p>
        <div class="form-grid">
          <div class="form-group">
            <label for="cfg-grid_buster_url">Grid Buster URL</label>
            <input id="cfg-grid_buster_url" name="grid_buster_url" type="text" value="${escHtml(cfg.grid_buster_url || "")}" placeholder="https://grid-buster.example.org" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" />
          </div>
          <div class="form-group">
            <label for="cfg-grid_buster_radio_port">Grid Buster Radio Port</label>
            <input id="cfg-grid_buster_radio_port" name="grid_buster_radio_port" type="number" min="1" max="65535" value="${cfg.grid_buster_radio_port || 2238}" />
          </div>
        </div>
        <fieldset class="db-fieldset" style="margin-top:8px;">
          <legend>Multi-Radio TX Interlock</legend>
          <div class="checkbox-row">
            <input id="cfg-grid_buster_interlock_enabled" name="grid_buster_interlock_enabled" type="checkbox" ${cfg.grid_buster_interlock_enabled ? "checked" : ""} aria-describedby="cfg-interlock-help" />
            <label for="cfg-grid_buster_interlock_enabled" style="cursor:pointer;">Enable Multi-Radio TX Interlock (via Grid Buster)</label>
          </div>
          <div class="checkbox-row" style="margin-top:6px;">
            <input id="cfg-grid_buster_interlock_fail_closed" name="grid_buster_interlock_fail_closed" type="checkbox" ${cfg.grid_buster_interlock_fail_closed ? "checked" : ""} aria-describedby="cfg-interlock-help" />
            <label for="cfg-grid_buster_interlock_fail_closed" style="cursor:pointer;">Fail-Closed if Grid Buster Unreachable (leave unchecked to Fail-Open with a Warning Banner)</label>
          </div>
          <div class="form-group" style="margin-top:8px;max-width:260px;">
            <label for="cfg-grid_buster_interlock_lease_ttl_sec">Interlock Lease TTL (seconds, 15–300)</label>
            <input id="cfg-grid_buster_interlock_lease_ttl_sec" name="grid_buster_interlock_lease_ttl_sec" type="text" inputmode="numeric" value="${escHtml(String(cfg.grid_buster_interlock_lease_ttl_sec || 60))}" placeholder="60" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" aria-describedby="cfg-interlock-help" aria-invalid="false" />
          </div>
          <div id="cfg-interlock-help" class="muted" style="margin-top:4px;">
            Before transmitting, XarAC checks Grid Buster and holds an auto-refreshing Redis lease (<code>POST /api/interlock/lease</code>) so FT8, JS8Call, Winlink, SSTV, CW, and FLDIGI never transmit simultaneously. Operator-initiated actions may preempt idle FT8 CQ (never active QSOs); automated beacons/ALE/VMail defer to all activity. When unchecked for Fail-Closed, an unreachable Grid Buster allows TX Fail-Open while showing a warning banner.
          </div>
          <div id="interlock-test-result" class="muted" role="status" aria-live="polite" style="margin-top:6px;"></div>
        </fieldset>
        <div class="form-grid" style="margin-top:8px;">
          <div class="checkbox-row">
            <input id="cfg-grid_buster_log_enabled" name="grid_buster_log_enabled" type="checkbox" ${cfg.grid_buster_log_enabled ? "checked" : ""} />
            <label for="cfg-grid_buster_log_enabled" style="cursor:pointer;">Enable Manual Log QSO &rarr; Wavelog (via Grid Buster)</label>
          </div>
          <div class="checkbox-row">
            <input id="cfg-grid_buster_auto_log_on_disconnect" name="grid_buster_auto_log_on_disconnect" type="checkbox" ${cfg.grid_buster_auto_log_on_disconnect ? "checked" : ""} />
            <label for="cfg-grid_buster_auto_log_on_disconnect" style="cursor:pointer;">Auto-Log Two-Way Chat QSOs on Disconnect (Off by Default)</label>
          </div>
          <div class="checkbox-row">
            <input id="cfg-grid_buster_verify_ssl" name="grid_buster_verify_ssl" type="checkbox" ${cfg.grid_buster_verify_ssl ? "checked" : ""} />
            <label for="cfg-grid_buster_verify_ssl" style="cursor:pointer;">Verify Grid Buster TLS Certificate</label>
          </div>
        </div>
      </div>

      <div class="section-box">
        <h4>INTERACTIVE MAP (CARTO BASEMAPS)</h4>
        <div class="form-group">
          <label for="cfg-carto_api_key">CARTO Basemap API Key</label>
          <div style="display:flex;gap:6px;align-items:center;">
            <input id="cfg-carto_api_key" name="carto_api_key" type="password" value="${escHtml(cfg.carto_api_key || "")}" data-initial-value="${escHtml(cfg.carto_api_key || "")}" placeholder="Paste CARTO basemaps API key (optional)" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="done" aria-describedby="cfg-carto_api_key-help" style="flex:1;" />
            <button type="button" id="btn-toggle-carto-key" class="btn-xs" aria-pressed="false" aria-controls="cfg-carto_api_key" aria-label="Show CARTO API key">Show</button>
          </div>
          <div id="cfg-carto_api_key-help" class="muted">Optional raster basemap API key from <a href="https://carto.com/basemaps/apikey" target="_blank" rel="noopener">carto.com/basemaps/apikey</a> to remove tile watermarks. Saved in the station database (shared across all MySQL radios via <code>station_parameter</code>) and overrides <code>CARTO_API_KEY</code> env / mounted secret files.</div>
        </div>
      </div>

      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <h4 id="cfg-tls-heading" style="border:none;padding:0;display:flex;align-items:center;gap:6px;">LOCAL HTTPS / TLS CERTIFICATE ${tlsBadge} ${tlsRestartBadge}</h4>
          <button type="button" id="btn-verify-tls" class="btn-xs btn-accent" title="Check that the configured certificate and private key exist, have safe permissions, and load cleanly">Verify Certificate</button>
        </div>
        <div class="form-grid">
          <div class="form-group">
            <label for="cfg-tls_certfile">TLS Certificate File Path (PEM / .crt)</label>
            <input id="cfg-tls_certfile" name="tls_certfile" type="text" value="${escHtml(cfg.tls_certfile || "")}" placeholder="/certs/server.crt" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-describedby="cfg-tls-help" aria-invalid="false" />
          </div>
          <div class="form-group">
            <label for="cfg-tls_keyfile">TLS Private Key File Path (PEM / .key — optional if sibling .key exists)</label>
            <input id="cfg-tls_keyfile" name="tls_keyfile" type="text" value="${escHtml(cfg.tls_keyfile || "")}" placeholder="/certs/server.key (auto-detected if blank)" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="done" aria-describedby="cfg-tls-help" aria-invalid="false" />
          </div>
        </div>
        <div class="checkbox-row" style="margin-top:4px;">
          <input id="cfg-tls_enabled" name="tls_enabled" type="checkbox" ${cfg.tls_enabled ? "checked" : ""} aria-describedby="cfg-tls-help" />
          <label for="cfg-tls_enabled" style="cursor:pointer;">Enable Local HTTPS / TLS on Server Startup (enables Browser Desktop Notifications on LAN hosts)</label>
        </div>
        <div id="cfg-tls-help" class="muted" style="margin-top:4px;">
          Provide the full filesystem path to a PEM certificate on the XarAC host. If the Private Key path is left blank, XarAC automatically checks for a matching <code>.key</code> file alongside the certificate (private keys must be owner-only, e.g. <code>chmod 600</code>). Saved in <code>xarac.db</code> and applied on server restart (leave disabled behind Kubernetes/reverse-proxy TLS termination).
        </div>
        ${tlsState.error ? `<div class="muted" style="color:var(--danger);margin-top:4px;">Last startup TLS error: ${escHtml(tlsState.error)}</div>` : ""}
        <div id="tls-test-result" class="muted" role="status" aria-live="polite" style="margin-top:4px;"></div>
      </div>
    </div>

    <!-- Tab 6: Database Storage (SQLite <-> MySQL / MariaDB) -->
    <div id="cfg-tab-database" class="tab-pane" data-panegroup="cfg">
      <div class="section-box">
        <div class="db-status-header">
          <h4 style="border:none;padding:0;display:flex;align-items:center;gap:6px;">ACTIVE DATABASE STORAGE ${dbBadge}</h4>
          <button type="button" id="btn-db-refresh" class="btn-xs" title="Refresh active database row counts and schema diagnostics">Refresh Counts</button>
        </div>
        <div id="db-status-summary" class="db-status-card"></div>
      </div>

      <div class="section-box">
        <h4>STORAGE ENGINE &amp; MIGRATION</h4>
        <p class="muted">Choose local SQLite or a remote MySQL / MariaDB server. Table prefixes let multiple XarAC radios share a single MySQL database with strict per-radio isolation. Schema creation and future upgrades run automatically on both engines.</p>
        <fieldset class="db-fieldset">
          <legend>Target Storage Engine</legend>
          <div class="db-radio-row">
            <input type="radio" id="db-backend-sqlite" name="db_target_backend" value="sqlite" ${dbActiveBackend !== "mysql" ? "checked" : ""} />
            <label for="db-backend-sqlite"><strong>Local SQLite</strong> — Single self-contained file under <code>XARAC_DATA_DIR</code> (default, zero external dependencies)</label>
          </div>
          <div class="db-radio-row">
            <input type="radio" id="db-backend-mysql" name="db_target_backend" value="mysql" ${dbActiveBackend === "mysql" ? "checked" : ""} />
            <label for="db-backend-mysql"><strong>MySQL / MariaDB</strong> — Centralized relational database with optional per-radio table prefix</label>
          </div>
        </fieldset>

        <div id="db-mysql-fields" style="margin-top:10px;">
          <div class="form-grid">
            <div class="form-group">
              <label for="db-mysql_host">MySQL Hostname / IP <span aria-hidden="true">*</span></label>
              <input id="db-mysql_host" name="db_mysql_host" type="text" value="${escHtml(dbStatus?.mysql_host || "")}" placeholder="db.example.org" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-invalid="false" data-error="db-err-host" />
              <span id="db-err-host" class="db-error-msg">Enter a valid MySQL hostname or IP address.</span>
            </div>
            <div class="form-group">
              <label for="db-mysql_port">TCP Port (Default 3306)</label>
              <input id="db-mysql_port" name="db_mysql_port" type="text" inputmode="numeric" value="${escHtml(String(dbStatus?.mysql_port || 3306))}" placeholder="3306" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-invalid="false" data-error="db-err-port" />
              <span id="db-err-port" class="db-error-msg">Port must be a number between 1 and 65535.</span>
            </div>
            <div class="form-group">
              <label for="db-mysql_database">Database Name <span aria-hidden="true">*</span></label>
              <input id="db-mysql_database" name="db_mysql_database" type="text" value="${escHtml(dbStatus?.mysql_database || "")}" placeholder="xarac" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-invalid="false" data-error="db-err-database" />
              <span id="db-err-database" class="db-error-msg">Database name must be 1–64 chars (letters, digits, _, -).</span>
            </div>
            <div class="form-group">
              <label for="db-mysql_prefix">Table Prefix (Optional — e.g. Radio Name)</label>
              <div style="display:flex;gap:6px;align-items:center;">
                <input id="db-mysql_prefix" name="db_mysql_prefix" type="text" value="${escHtml(dbStatus?.mysql_prefix || "")}" placeholder="e.g. IC-705 or ic_705_" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-invalid="false" aria-describedby="db-prefix-preview" data-error="db-err-prefix" style="flex:1;" />
                <button type="button" id="btn-db-use-rig-prefix" class="btn-xs btn-accent" title="Fill prefix from this station's configured Transceiver (Rig) name">Use Radio Name</button>
              </div>
              <span id="db-err-prefix" class="db-error-msg">Prefix normalizes to max 24 chars (a-z, 0-9, _).</span>
            </div>
            <div class="form-group">
              <label for="db-mysql_user">MySQL Username <span aria-hidden="true">*</span></label>
              <input id="db-mysql_user" name="db_mysql_user" type="text" value="${escHtml(dbStatus?.mysql_user || "")}" placeholder="xarac" autocomplete="username" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" aria-invalid="false" data-error="db-err-user" />
              <span id="db-err-user" class="db-error-msg">MySQL username is required.</span>
            </div>
            <div class="form-group">
              <label for="db-mysql_password">MySQL Password</label>
              <div style="display:flex;gap:6px;align-items:center;">
                <input id="db-mysql_password" name="db_mysql_password" type="password" value="" placeholder="${dbStatus?.mysql_password_set ? "•••••••• (saved — leave blank to keep)" : "Enter MySQL password"}" autocomplete="current-password" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="done" aria-invalid="false" style="flex:1;" />
                <button type="button" id="btn-toggle-db-pass" class="btn-xs" aria-pressed="false" aria-controls="db-mysql_password" aria-label="Show MySQL password" aria-describedby="db-pass-toggle-warn">Show</button>
                <span id="db-pass-toggle-warn" class="visually-hidden">Warning: this will display your MySQL password on the screen.</span>
              </div>
            </div>
          </div>
          <div id="db-prefix-preview" class="db-prefix-preview" style="margin-top:6px;"></div>
          <div class="checkbox-row" style="margin-top:6px;">
            <input id="db-mysql_ssl" name="db_mysql_ssl" type="checkbox" ${dbStatus?.mysql_ssl ? "checked" : ""} />
            <label for="db-mysql_ssl" style="cursor:pointer;">Use TLS / SSL for MySQL Connection (optional; leave unchecked for internal cluster MariaDB)</label>
          </div>
          <div class="checkbox-row" style="margin-top:6px;">
            <input id="db-mysql_shared_vmail" name="db_mysql_shared_vmail" type="checkbox" ${dbStatus?.mysql_shared_vmail ? "checked" : ""} />
            <label for="db-mysql_shared_vmail" style="cursor:pointer;">Share Station VMail Mailbox Across All Radios (stores <code>vmail</code>, <code>vmail_attachment</code>, <code>vmail_folder</code>, and <code>vmail_delivery_job</code> unprefixed)</label>
          </div>
        </div>

        <fieldset class="db-fieldset" style="margin-top:10px;">
          <legend>Cutover Mode</legend>
          <div class="db-radio-row">
            <input type="radio" id="db-mode-migrate" name="db_migrate_mode" value="migrate" checked />
            <label for="db-mode-migrate"><strong>Migrate &amp; Copy All Data (Recommended)</strong> — Back up local SQLite, copy all 23 tables &amp; verify exact row parity before switching</label>
          </div>
          <div class="db-radio-row">
            <input type="radio" id="db-mode-attach" name="db_migrate_mode" value="attach" />
            <label for="db-mode-attach"><strong>Attach Without Overwriting</strong> — Switch directly to existing tables in the target database (runs pending schema upgrades only)</label>
          </div>
        </fieldset>

        <div class="db-action-bar">
          <button type="button" id="btn-db-test" class="btn-sm btn-accent">Test MySQL Connection</button>
          <button type="button" id="btn-db-migrate" class="btn-sm btn-primary">Migrate Storage</button>
        </div>
        <div id="db-test-result" class="muted" role="status" aria-live="polite" style="margin-top:6px;"></div>
        <div id="db-migrate-result" class="muted" role="status" aria-live="polite" style="margin-top:6px;"></div>
      </div>
    </div>

    <div class="modal-footer">
      <button type="button" class="btn-sm" onclick="initRadio()">Condition Radio Now (rigctld)</button>
      <button type="button" class="btn-sm btn-accent" onclick="saveSettingsForm(true)">Save &amp; Reconnect xara / rigctld</button>
      <button type="button" class="btn-primary" onclick="saveSettingsForm(false)">Save Settings</button>
    </div>
  </form>`;

  const cartoInput = document.getElementById("cfg-carto_api_key");
  const cartoToggle = document.getElementById("btn-toggle-carto-key");
  if (cartoInput && cartoToggle) {
    cartoToggle.addEventListener("click", () => {
      const reveal = cartoInput.type === "password";
      cartoInput.type = reveal ? "text" : "password";
      cartoToggle.setAttribute("aria-pressed", String(reveal));
      cartoToggle.setAttribute("aria-label", reveal ? "Hide CARTO API key" : "Show CARTO API key");
      cartoToggle.textContent = reveal ? "Hide" : "Show";
    });
  }
  const verifyTlsBtn = document.getElementById("btn-verify-tls");
  if (verifyTlsBtn) {
    verifyTlsBtn.addEventListener("click", verifyTlsCertSettings);
  }
  const testInterlockBtn = document.getElementById("btn-test-interlock");
  if (testInterlockBtn) {
    testInterlockBtn.addEventListener("click", testGridBusterInterlock);
  }
  const ttlEl = document.getElementById("cfg-grid_buster_interlock_lease_ttl_sec");
  if (ttlEl) {
    ttlEl.addEventListener("input", () => ttlEl.setAttribute("aria-invalid", "false"));
    ttlEl.addEventListener("blur", () => {
      const val = parseInt(ttlEl.value.trim(), 10);
      const valid = /^\d+$/.test(ttlEl.value.trim()) && val >= 15 && val <= 300;
      ttlEl.setAttribute("aria-invalid", String(!valid));
    });
  }
  ["cfg-tls_certfile", "cfg-tls_keyfile"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("input", () => el.setAttribute("aria-invalid", "false"));
    }
  });
  initDatabaseSettingsTab(dbStatus, cfg);
}

let currentDbStatusCache = null;
let pendingDbMigrationAction = null;

function normalizeDbPrefixPreview(raw) {
  const cleaned = String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!cleaned) return "";
  return `${cleaned}_`;
}

function setDbFieldInvalid(inputEl, isInvalid, customMsg = "") {
  if (!inputEl) return;
  const errId = inputEl.dataset?.error || "";
  const errEl = errId ? document.getElementById(errId) : null;
  if (isInvalid) {
    inputEl.setAttribute("aria-invalid", "true");
    inputEl.classList.add("db-input-invalid");
    if (errEl) {
      if (customMsg) errEl.textContent = customMsg;
      errEl.classList.add("visible");
      const existing = (inputEl.getAttribute("aria-describedby") || "")
        .split(/\s+/)
        .filter((id) => id && id !== errId);
      existing.push(errId);
      inputEl.setAttribute("aria-describedby", existing.join(" "));
    }
  } else {
    inputEl.setAttribute("aria-invalid", "false");
    inputEl.classList.remove("db-input-invalid");
    if (errEl) {
      errEl.classList.remove("visible");
      const remaining = (inputEl.getAttribute("aria-describedby") || "")
        .split(/\s+/)
        .filter((id) => id && id !== errId);
      if (remaining.length) inputEl.setAttribute("aria-describedby", remaining.join(" "));
      else inputEl.removeAttribute("aria-describedby");
    }
  }
}

function renderDbStatusSummaryCard(status) {
  const card = document.getElementById("db-status-summary");
  if (!card) return;
  if (!status) {
    card.innerHTML = `<div class="muted">Database diagnostics unavailable.</div>`;
    return;
  }
  currentDbStatusCache = status;
  const backend = status.active_backend || "sqlite";
  const counts = status.table_counts || {};
  const sharedVmailNote = backend === "mysql" && status.mysql_shared_vmail
    ? ` · <span class="badge badge-info">Shared VMail Mailbox</span>`
    : "";
  const locationHtml = backend === "mysql"
    ? `<strong>${escHtml(status.mysql_host)}:${Number(status.mysql_port || 3306)} / ${escHtml(status.mysql_database)}</strong> · Prefix: <code>${escHtml(status.active_prefix || "(none)")}</code> · User: <code>${escHtml(status.mysql_user || "")}</code>${sharedVmailNote}`
    : `<code>${escHtml(status.sqlite_path || "/data/xarac.db")}</code>`;
  const blockHtml = status.block_reason
    ? `<div style="color:var(--warn);font-size:12px;">⚠ ${escHtml(status.block_reason)}</div>`
    : "";
  const highlights = [
    ["QSOs", counts.qso || 0],
    ["Station Chat", counts.station_stream || 0],
    ["VMails", counts.vmail || 0],
    ["CQ / Beacons", counts.cqframe || 0],
    ["Broadcasts", counts.broadcast || 0],
    ["Contacts", counts.contact || 0],
    ["Raw Stream", counts.datastream || 0],
    ["Parameters", counts.parameter || 0],
  ];
  card.innerHTML = `
    <div style="font-size:12px;">
      <div>Location: ${locationHtml}</div>
      <div class="muted" style="margin-top:2px;">Engine: <strong>${escHtml(status.server_version || backend)}</strong> · Schema: <strong>v${Number(status.schema_version || 0)}</strong> · Total Rows: <strong>${Number(status.total_rows || 0).toLocaleString()}</strong> across ${Number(status.tables_total || 25)} tables</div>
    </div>
    ${blockHtml}
    <div class="db-stat-grid">
      ${highlights.map(([lbl, cnt]) => `<div class="db-stat-chip"><span>${escHtml(lbl)}</span><strong>${Number(cnt).toLocaleString()}</strong></div>`).join("")}
    </div>
  `;
}

function collectDbFormValues() {
  const backendEl = document.querySelector('input[name="db_target_backend"]:checked');
  const modeEl = document.querySelector('input[name="db_migrate_mode"]:checked');
  const hostEl = document.getElementById("db-mysql_host");
  const portEl = document.getElementById("db-mysql_port");
  const dbEl = document.getElementById("db-mysql_database");
  const prefixEl = document.getElementById("db-mysql_prefix");
  const userEl = document.getElementById("db-mysql_user");
  const passEl = document.getElementById("db-mysql_password");
  const sslEl = document.getElementById("db-mysql_ssl");
  const sharedVmailEl = document.getElementById("db-mysql_shared_vmail");
  return {
    target_backend: backendEl ? backendEl.value : "sqlite",
    mode: modeEl ? modeEl.value : "migrate",
    mysql_host: (hostEl?.value || "").trim(),
    mysql_port: parseInt((portEl?.value || "3306").trim(), 10),
    mysql_database: (dbEl?.value || "").trim(),
    mysql_prefix: (prefixEl?.value || "").trim(),
    mysql_user: (userEl?.value || "").trim(),
    mysql_password: passEl ? passEl.value : "",
    mysql_ssl: Boolean(sslEl?.checked),
    mysql_shared_vmail: Boolean(sharedVmailEl?.checked),
    use_saved_password: true,
  };
}

function validateMysqlFormInputs(focusFirst = true) {
  const hostEl = document.getElementById("db-mysql_host");
  const portEl = document.getElementById("db-mysql_port");
  const dbEl = document.getElementById("db-mysql_database");
  const prefixEl = document.getElementById("db-mysql_prefix");
  const userEl = document.getElementById("db-mysql_user");
  let firstInvalid = null;

  const host = (hostEl?.value || "").trim();
  const hostOk = /^[A-Za-z0-9._:\-\[\]]{1,255}$/.test(host);
  setDbFieldInvalid(hostEl, !hostOk, "Enter a valid MySQL hostname or IP address.");
  if (!hostOk && !firstInvalid) firstInvalid = hostEl;

  const rawPort = (portEl?.value || "").trim();
  const portNum = /^\d+$/.test(rawPort) ? parseInt(rawPort, 10) : NaN;
  const portOk = Number.isInteger(portNum) && portNum >= 1 && portNum <= 65535;
  setDbFieldInvalid(portEl, !portOk, "Port must be an integer between 1 and 65535.");
  if (!portOk && !firstInvalid) firstInvalid = portEl;

  const dbName = (dbEl?.value || "").trim();
  const dbOk = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$/.test(dbName);
  setDbFieldInvalid(dbEl, !dbOk, "Database name must be 1–64 chars (letters, digits, _, -).");
  if (!dbOk && !firstInvalid) firstInvalid = dbEl;

  const normPrefix = normalizeDbPrefixPreview(prefixEl?.value || "");
  const prefixOk = normPrefix.length <= 24;
  setDbFieldInvalid(prefixEl, !prefixOk, "Normalized prefix exceeds 24 characters.");
  if (!prefixOk && !firstInvalid) firstInvalid = prefixEl;

  const user = (userEl?.value || "").trim();
  const userOk = user.length > 0;
  setDbFieldInvalid(userEl, !userOk, "MySQL username is required.");
  if (!userOk && !firstInvalid) firstInvalid = userEl;

  if (firstInvalid && focusFirst) {
    firstInvalid.focus();
  }
  return !firstInvalid;
}

function updateDbTabControlStates() {
  const vals = collectDbFormValues();
  const activeBackend = String(currentDbStatusCache?.active_backend || "sqlite");
  const mysqlFields = document.getElementById("db-mysql-fields");
  const testBtn = document.getElementById("btn-db-test");
  const migrateBtn = document.getElementById("btn-db-migrate");
  const previewEl = document.getElementById("db-prefix-preview");

  if (mysqlFields) {
    mysqlFields.classList.toggle("hidden", vals.target_backend !== "mysql");
  }
  if (testBtn) {
    testBtn.classList.toggle("hidden", vals.target_backend !== "mysql");
  }
  if (previewEl) {
    const norm = normalizeDbPrefixPreview(vals.mysql_prefix);
    if (norm.length > 24) {
      previewEl.innerHTML = `<span style="color:var(--danger);">Prefix <code>${escHtml(norm)}</code> is too long (${norm.length}/24 chars max).</span>`;
    } else if (norm) {
      const vmailTbl = vals.mysql_shared_vmail ? "vmail (shared)" : `${escHtml(norm)}vmail`;
      previewEl.innerHTML = `Normalized prefix: <strong>${escHtml(norm)}</strong> &rarr; Tables: <code>${escHtml(norm)}qso</code>, <code>${escHtml(norm)}station_stream</code>, <code>${vmailTbl}</code>, <code>${escHtml(norm)}cqframe</code>, &hellip; (25 total)`;
    } else {
      previewEl.innerHTML = `No prefix &rarr; Tables: <code>qso</code>, <code>station_stream</code>, <code>vmail</code>, <code>cqframe</code>, &hellip; (25 total)`;
    }
  }
  if (migrateBtn) {
    const actionWord = vals.mode === "attach" ? "Attach" : "Migrate";
    if (vals.target_backend === "mysql" && activeBackend === "sqlite") {
      migrateBtn.textContent = `${actionWord}: SQLite → MySQL`;
      migrateBtn.disabled = false;
    } else if (vals.target_backend === "sqlite" && activeBackend === "mysql") {
      migrateBtn.textContent = `${actionWord}: MySQL → Local SQLite`;
      migrateBtn.disabled = false;
    } else if (vals.target_backend === "mysql" && activeBackend === "mysql") {
      migrateBtn.textContent = `${actionWord}: MySQL → New MySQL Target`;
      migrateBtn.disabled = false;
    } else {
      migrateBtn.textContent = "Already Using Local SQLite";
      migrateBtn.disabled = true;
    }
  }
}

function initDatabaseSettingsTab(dbStatus, cfg) {
  renderDbStatusSummaryCard(dbStatus);
  updateDbTabControlStates();

  document.querySelectorAll('input[name="db_target_backend"], input[name="db_migrate_mode"], #db-mysql_shared_vmail').forEach((el) => {
    el.addEventListener("change", updateDbTabControlStates);
  });

  const prefixEl = document.getElementById("db-mysql_prefix");
  if (prefixEl) {
    prefixEl.addEventListener("input", () => {
      setDbFieldInvalid(prefixEl, false);
      updateDbTabControlStates();
    });
  }

  ["db-mysql_host", "db-mysql_port", "db-mysql_database", "db-mysql_user"].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("input", () => setDbFieldInvalid(el, false));
    el.addEventListener("blur", () => {
      if (collectDbFormValues().target_backend === "mysql" && el.value.trim()) {
        validateMysqlFormInputs(false);
      }
    });
  });

  const useRigBtn = document.getElementById("btn-db-use-rig-prefix");
  if (useRigBtn && prefixEl) {
    useRigBtn.addEventListener("click", () => {
      const rigInput = document.getElementById("cfg-rig");
      const rawRig = (rigInput?.value || cfg?.rig || "").trim();
      const norm = normalizeDbPrefixPreview(rawRig);
      if (!norm) {
        showToast("Set a Transceiver (Rig) name in Tab 1 first.", "err");
        return;
      }
      prefixEl.value = norm;
      setDbFieldInvalid(prefixEl, false);
      updateDbTabControlStates();
      showToast(`Table prefix set to ${norm} from rig '${rawRig}'`);
    });
  }

  const passInput = document.getElementById("db-mysql_password");
  const passToggle = document.getElementById("btn-toggle-db-pass");
  if (passInput && passToggle) {
    passToggle.addEventListener("click", () => {
      const reveal = passInput.type === "password";
      passInput.type = reveal ? "text" : "password";
      passToggle.setAttribute("aria-pressed", String(reveal));
      passToggle.setAttribute("aria-label", reveal ? "Hide MySQL password" : "Show MySQL password");
      passToggle.textContent = reveal ? "Hide" : "Show";
    });
  }

  const refreshBtn = document.getElementById("btn-db-refresh");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      refreshBtn.disabled = true;
      try {
        const fresh = await apiCall("/api/database/status");
        renderDbStatusSummaryCard(fresh);
        updateDbTabControlStates();
        showToast("Database status refreshed.");
      } catch (err) {
        showToast(`Failed to refresh database status: ${err.message}`, "err");
      } finally {
        refreshBtn.disabled = false;
      }
    });
  }

  const testBtn = document.getElementById("btn-db-test");
  if (testBtn) {
    testBtn.addEventListener("click", runDatabaseConnectionTest);
  }

  const migrateBtn = document.getElementById("btn-db-migrate");
  if (migrateBtn) {
    migrateBtn.addEventListener("click", promptDatabaseMigration);
  }
}

async function runDatabaseConnectionTest() {
  const out = document.getElementById("db-test-result");
  const btn = document.getElementById("btn-db-test");
  if (!validateMysqlFormInputs(true)) {
    if (out) out.innerHTML = `<div class="db-report-box err">Please fix the highlighted MySQL fields before testing.</div>`;
    return;
  }
  const vals = collectDbFormValues();
  if (btn) btn.disabled = true;
  if (out) out.innerHTML = `<div class="db-report-box">Testing MySQL connection to ${escHtml(vals.mysql_host)}:${vals.mysql_port}/${escHtml(vals.mysql_database)}...</div>`;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  const timeoutId = controller ? setTimeout(() => controller.abort(), 15000) : null;
  try {
    const resp = await fetch("/api/database/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(vals),
      signal: controller ? controller.signal : undefined,
    });
    const res = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (!resp.ok && !res.error) {
      res.error = res.detail || `HTTP ${resp.status}`;
    }
    if (res.ok) {
      const existingNote = res.has_existing_data
        ? `<div style="color:var(--warn);margin-top:4px;">⚠ Found ${res.existing_tables.length} existing table(s) for prefix <code>${escHtml(res.normalized_prefix || "(none)")}</code> with <strong>${Number(res.existing_data_rows || 0).toLocaleString()}</strong> station data row(s). Use <em>Migrate &amp; Copy</em> to replace them or <em>Attach Without Overwriting</em> to keep them.</div>`
        : `<div style="color:var(--ok);margin-top:4px;">✓ Ready for clean setup (prefix <code>${escHtml(res.normalized_prefix || "(none)")}</code> — ${res.existing_tables.length} existing table(s), 0 station data rows).</div>`;
      if (out) {
        out.innerHTML = `<div class="db-report-box ${res.has_existing_data ? "warn" : "ok"}">
          <strong>MySQL Connection OK</strong> — ${escHtml(res.server_version)} (${escHtml(res.host)}:${res.port}/${escHtml(res.database)}) · DDL/DML privileges verified.
          ${existingNote}
        </div>`;
      }
      showToast(`MySQL reachable: ${res.server_version}`);
    } else {
      if (out) out.innerHTML = `<div class="db-report-box err"><strong>MySQL Test Failed:</strong> ${escHtml(res.error || "Unknown error")}</div>`;
      showToast(`MySQL test failed: ${res.error || "Unknown error"}`, "err");
    }
  } catch (err) {
    const msg = err && err.name === "AbortError"
      ? "Connection test timed out after 15 seconds. Verify hostname, port, and firewall."
      : String(err?.message || err);
    if (out) out.innerHTML = `<div class="db-report-box err"><strong>MySQL Test Failed:</strong> ${escHtml(msg)}</div>`;
    showToast(`MySQL test failed: ${msg}`, "err");
  } finally {
    if (timeoutId) clearTimeout(timeoutId);
    if (btn) btn.disabled = false;
  }
}

function promptDatabaseMigration() {
  const vals = collectDbFormValues();
  const out = document.getElementById("db-migrate-result");
  if (vals.target_backend === "mysql" && !validateMysqlFormInputs(true)) {
    if (out) out.innerHTML = `<div class="db-report-box err">Please fix the highlighted MySQL fields before migrating.</div>`;
    return;
  }
  const activeBackend = String(currentDbStatusCache?.active_backend || "sqlite");
  const totalRows = Number(currentDbStatusCache?.total_rows || 0);
  const normPrefix = normalizeDbPrefixPreview(vals.mysql_prefix);

  let title = "Confirm database storage migration?";
  let desc = "";
  let confirmLabel = "Confirm Migration";
  if (vals.target_backend === "mysql") {
    title = vals.mode === "attach" ? "Attach to MySQL database?" : "Migrate data to MySQL?";
    confirmLabel = vals.mode === "attach" ? "Attach to MySQL" : "Migrate to MySQL";
    desc = vals.mode === "attach"
      ? `Switch this station from ${activeBackend.toUpperCase()} to existing MySQL tables at ${vals.mysql_host}:${vals.mysql_port}/${vals.mysql_database} (prefix "${normPrefix || "(none)"}") without overwriting existing MySQL rows. Pending schema updates will run automatically.`
      : `Back up local SQLite automatically, create/refresh all 23 tables at ${vals.mysql_host}:${vals.mysql_port}/${vals.mysql_database} with prefix "${normPrefix || "(none)"}", copy all ${totalRows.toLocaleString()} row(s), verify exact row counts, and cut over live.`;
  } else {
    title = vals.mode === "attach" ? "Switch back to existing SQLite file?" : "Migrate MySQL data back to SQLite?";
    confirmLabel = vals.mode === "attach" ? "Switch to SQLite" : "Migrate to SQLite";
    desc = vals.mode === "attach"
      ? `Switch this station back to its existing local SQLite database without copying rows from MySQL.`
      : `Copy all ${totalRows.toLocaleString()} row(s) across 23 tables from MySQL into a staged local /data/xarac.db file, verify exact row-count parity, archive any prior local file as a backup, and cut over live.`;
  }

  const dialog = document.getElementById("confirm-db-migrate-dialog");
  const titleEl = document.getElementById("confirm-db-migrate-title");
  const descEl = document.getElementById("confirm-db-migrate-desc");
  const okBtn = document.getElementById("btn-confirm-db-migrate");
  if (!dialog || typeof dialog.showModal !== "function") {
    executeDatabaseMigration(vals);
    return;
  }
  pendingDbMigrationAction = vals;
  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.textContent = desc;
  if (okBtn) okBtn.textContent = confirmLabel;
  dialog.returnValue = "";
  dialog.showModal();
}

function initConfirmDbMigrateDialog() {
  const dialog = document.getElementById("confirm-db-migrate-dialog");
  if (!dialog) return;
  dialog.addEventListener("close", () => {
    const choice = dialog.returnValue;
    dialog.returnValue = "";
    const payload = pendingDbMigrationAction;
    pendingDbMigrationAction = null;
    if (choice === "confirm" && payload) {
      executeDatabaseMigration(payload);
    }
  });
}

async function executeDatabaseMigration(vals) {
  const out = document.getElementById("db-migrate-result");
  const migrateBtn = document.getElementById("btn-db-migrate");
  const testBtn = document.getElementById("btn-db-test");
  if (migrateBtn) migrateBtn.disabled = true;
  if (testBtn) testBtn.disabled = true;
  if (out) out.innerHTML = `<div class="db-report-box">Running database migration &amp; row-count verification... please keep this window open.</div>`;

  try {
    const res = await apiCall("/api/database/migrate", "POST", vals);
    const diag = res.diagnostics || {};
    const counts = res.verified_counts || diag.table_counts || {};
    const nonZero = Object.entries(counts)
      .filter(([, c]) => Number(c) > 0)
      .map(([t, c]) => `<code>${escHtml(t)}</code>: ${Number(c).toLocaleString()}`)
      .join(" · ");
    const backupNote = res.backup_path
      ? `<div class="muted" style="margin-top:4px;">Backup saved: <code>${escHtml(res.backup_path)}</code></div>`
      : "";
    if (out) {
      out.innerHTML = `<div class="db-report-box ok">
        <strong>✓ Database Migration Verified &amp; Active!</strong> (${escHtml(res.direction)}, mode: ${escHtml(res.mode)}, ${Number(res.total_rows || 0).toLocaleString()} verified rows)
        ${backupNote}
        ${nonZero ? `<div class="muted" style="margin-top:4px;">Verified tables: ${nonZero}</div>` : ""}
      </div>`;
    }
    const announcer = document.getElementById("sr-announcer");
    if (announcer) {
      announcer.textContent = `Database switched to ${diag.active_backend || vals.target_backend} with ${Number(res.total_rows || 0)} verified rows.`;
    }
    showToast(`Database switched to ${(diag.active_backend || vals.target_backend).toUpperCase()} (${Number(res.total_rows || 0).toLocaleString()} rows verified)!`);
    await refreshAll();
    const freshStatus = await apiCall("/api/database/status").catch(() => diag);
    renderDbStatusSummaryCard(freshStatus);
    // Clear password box after cutover and update placeholder
    const passEl = document.getElementById("db-mysql_password");
    if (passEl) {
      passEl.value = "";
      passEl.placeholder = freshStatus?.mysql_password_set
        ? "•••••••• (saved — leave blank to keep)"
        : "Enter MySQL password";
    }
    const heading = document.querySelector("#cfg-tab-database h4");
    if (heading) {
      const badgeHtml = freshStatus?.active_backend === "mysql"
        ? `<span class="badge badge-ok">MySQL / MariaDB</span>`
        : `<span class="badge badge-info">SQLite (Local)</span>`;
      heading.innerHTML = `ACTIVE DATABASE STORAGE ${badgeHtml}`;
    }
    updateDbTabControlStates();
  } catch (err) {
    if (out) {
      out.innerHTML = `<div class="db-report-box err"><strong>Migration Failed (active database unchanged):</strong> ${escHtml(err.message)}</div>`;
    }
    showToast(`Database migration failed: ${err.message}`, "err");
    updateDbTabControlStates();
  } finally {
    if (testBtn) testBtn.disabled = false;
  }
}

async function verifyTlsCertSettings() {
  const out = document.getElementById("tls-test-result");
  const certEl = document.getElementById("cfg-tls_certfile");
  const keyEl = document.getElementById("cfg-tls_keyfile");
  if (!out || !certEl || !keyEl) {
    showToast("TLS settings controls are unavailable — please reopen Settings.", "err");
    return;
  }
  const tls_certfile = certEl.value.trim();
  const tls_keyfile = keyEl.value.trim();
  out.textContent = "Validating TLS certificate and private key...";
  try {
    const res = await apiCall("/api/tls/validate", "POST", { tls_certfile, tls_keyfile });
    if (res.ok) {
      certEl.setAttribute("aria-invalid", "false");
      keyEl.setAttribute("aria-invalid", "false");
      const keyInfo = res.keyfile
        ? `${res.auto_key ? "auto-detected key " : "key "}${res.keyfile}`
        : "combined PEM";
      out.innerHTML = `<span style="color:var(--ok);">Certificate OK &mdash; ${escHtml(res.certfile)} (${escHtml(keyInfo)})</span>`;
      showToast("TLS certificate and private key verified!");
    } else {
      const targetEl = String(res.error || "").toLowerCase().includes("key") && tls_keyfile ? keyEl : certEl;
      targetEl.setAttribute("aria-invalid", "true");
      out.innerHTML = `<span style="color:var(--danger);">TLS Error: ${escHtml(res.error)}</span>`;
      showToast(`TLS verification failed: ${res.error}`, "err");
    }
  } catch (err) {
    out.innerHTML = `<span style="color:var(--danger);">TLS Error: ${escHtml(err.message)}</span>`;
    showToast(`TLS verification failed: ${err.message}`, "err");
  }
}

async function openInterlockSettings() {
  await openModal("modal-settings");
  switchModalTab("cfg", "cfg-tab-integrations");
  document.getElementById("cfg-grid_buster_interlock_enabled")?.focus();
}

async function retryInterlockCheck() {
  try {
    const status = await apiCall("/api/integrations/interlock?refresh=true");
    if (appState) {
      appState.interlock = status;
    }
    renderInterlockTelemetry(status);
    if (status && status.reachable) {
      showToast("Grid Buster TX Interlock connection restored.");
    } else {
      showToast(`Grid Buster TX Interlock still unreachable: ${status?.error || "connection failed"}`, "err");
    }
  } catch (err) {
    showToast(`Interlock check failed: ${err.message}`, "err");
  }
}

function renderInterlockTelemetry(il) {
  const pill = document.getElementById("interlock-status-pill");
  const banner = document.getElementById("interlock-warning-banner");
  if (!pill && !banner) return;

  const enabled = Boolean(il && il.enabled);
  const reachable = !il || il.reachable !== false;
  const failClosed = Boolean(il && il.fail_closed);
  const leaseHeld = Boolean(il && il.lease_held);
  const blocked = Boolean(il && il.blocked);

  if (pill) {
    pill.classList.remove("interlock-off", "interlock-clear", "interlock-held", "interlock-blocked", "interlock-warn");
    if (!enabled) {
      pill.classList.add("interlock-off");
      pill.textContent = "Interlock: OFF";
      pill.title = "Grid Buster multi-radio TX interlock is disabled — click to enable in Settings";
    } else if (!reachable) {
      if (failClosed) {
        pill.classList.add("interlock-blocked");
        pill.textContent = "🛑 Interlock: OFFLINE (TX BLOCKED)";
        pill.title = `Grid Buster unreachable (${il.error || "offline"}) — Fail-Closed active, TX blocked. Click to edit Settings.`;
      } else {
        pill.classList.add("interlock-warn");
        pill.textContent = "⚠ Interlock: OFFLINE (FAIL-OPEN)";
        pill.title = `Grid Buster unreachable (${il.error || "offline"}) — operating Fail-Open without cross-radio protection. Click to edit Settings.`;
      }
    } else if (leaseHeld) {
      const callSuffix = il.lease_callsign ? ` ${il.lease_callsign}` : "";
      pill.classList.add("interlock-held");
      pill.textContent = `🔒 Interlock: HELD${callSuffix}`;
      pill.title = `XarAC holds the Grid Buster TX interlock lease on Port ${il.radio_port || 2238} (TTL ${il.lease_ttl_sec || 60}s)`;
    } else if (blocked) {
      const proto = il.blocking_protocol ? String(il.blocking_protocol).toUpperCase() : "TX";
      const portTxt = il.blocking_port ? `Port ${il.blocking_port} ` : "";
      pill.classList.add("interlock-blocked");
      pill.textContent = `🛑 Interlock: BLOCKED (${portTxt}${proto})`;
      pill.title = il.reason || "Another shack radio holds the Grid Buster TX interlock";
    } else {
      pill.classList.add("interlock-clear");
      pill.textContent = "✓ Interlock: CLEAR";
      pill.title = `Grid Buster TX interlock connected (Port ${il.radio_port || 2238}) — clear to transmit`;
    }
  }

  if (banner) {
    if (enabled && !reachable) {
      const urlTxt = escHtml(il.url || "Grid Buster");
      const errTxt = escHtml(il.error || "unreachable");
      banner.classList.remove("hidden");
      banner.classList.toggle("interlock-warning-danger", failClosed);
      const summaryHtml = failClosed
        ? `<span><strong>🛑 TX INTERLOCK UNREACHABLE (FAIL-CLOSED):</strong> Grid Buster at <code>${urlTxt}</code> could not be reached (${errTxt}). Outbound RF TX is blocked until Grid Buster responds.</span>`
        : `<span><strong>⚠ TX INTERLOCK UNREACHABLE (FAIL-OPEN):</strong> Grid Buster at <code>${urlTxt}</code> could not be reached (${errTxt}). Outbound TX is currently allowed <strong>without</strong> multi-radio collision protection.</span>`;
      banner.innerHTML = `${summaryHtml}<div class="interlock-banner-actions"><button type="button" id="btn-interlock-banner-retry" class="btn-xs">Retry Now</button><button type="button" id="btn-interlock-banner-settings" class="btn-xs btn-accent">Interlock Settings</button></div>`;
      const retryBtn = document.getElementById("btn-interlock-banner-retry");
      if (retryBtn) retryBtn.addEventListener("click", retryInterlockCheck);
      const cfgBtn = document.getElementById("btn-interlock-banner-settings");
      if (cfgBtn) cfgBtn.addEventListener("click", openInterlockSettings);
    } else {
      banner.classList.add("hidden");
      banner.classList.remove("interlock-warning-danger");
      banner.innerHTML = "";
    }
  }
}

async function testGridBusterInterlock() {
  const out = document.getElementById("interlock-test-result");
  const ttlEl = document.getElementById("cfg-grid_buster_interlock_lease_ttl_sec");
  const rawTtl = (ttlEl?.value || "60").trim();
  const parsedTtl = /^\d+$/.test(rawTtl) ? parseInt(rawTtl, 10) : NaN;
  if (!Number.isInteger(parsedTtl) || parsedTtl < 15 || parsedTtl > 300) {
    if (ttlEl) {
      ttlEl.setAttribute("aria-invalid", "true");
      ttlEl.focus();
    }
    if (out) out.innerHTML = `<span style="color:var(--danger);">Lease TTL must be an integer between 15 and 300 seconds.</span>`;
    return;
  }
  if (out) out.textContent = "Testing Grid Buster TX Interlock endpoint...";
  try {
    const urlEl = document.getElementById("cfg-grid_buster_url");
    const portEl = document.getElementById("cfg-grid_buster_radio_port");
    const sslEl = document.getElementById("cfg-grid_buster_verify_ssl");
    const enabledEl = document.getElementById("cfg-grid_buster_interlock_enabled");
    const failClosedEl = document.getElementById("cfg-grid_buster_interlock_fail_closed");
    await apiCall("/api/config", "PUT", {
      grid_buster_url: (urlEl?.value || "").trim(),
      grid_buster_radio_port: parseInt(portEl?.value || "2238", 10) || 2238,
      grid_buster_verify_ssl: Boolean(sslEl?.checked),
      grid_buster_interlock_enabled: Boolean(enabledEl?.checked),
      grid_buster_interlock_fail_closed: Boolean(failClosedEl?.checked),
      grid_buster_interlock_lease_ttl_sec: parsedTtl,
    });
    const res = await apiCall("/api/integrations/test-interlock", "POST");
    if (res.reachable) {
      const legacyTag = res.legacy_fallback ? " (read-only /status fallback)" : "";
      if (res.allowed) {
        if (out) {
          out.innerHTML = `<span style="color:var(--ok);">✓ Interlock OK — CLEAR TO TX on Port ${Number(res.radio_port || 2238)}${escHtml(legacyTag)}</span>`;
        }
        showToast("Grid Buster TX Interlock reachable — clear to TX");
      } else {
        if (out) {
          out.innerHTML = `<span style="color:var(--warn);">⚠ Interlock Reachable — CURRENTLY ACTIVE: ${escHtml(res.reason || "Another radio is transmitting")}${escHtml(legacyTag)}</span>`;
        }
        showToast(`Grid Buster TX Interlock active: ${res.reason || "busy"}`);
      }
    } else {
      const modeTxt = res.fail_closed ? "Fail-Closed (TX blocked)" : "Fail-Open (TX allowed with warning banner)";
      if (out) {
        out.innerHTML = `<span style="color:var(--danger);">✗ Unreachable (${escHtml(res.error || "connection failed")}) &mdash; ${escHtml(modeTxt)}</span>`;
      }
      showToast(`Grid Buster TX Interlock unreachable: ${res.error || "failed"}`, "err");
    }
    await refreshAll();
  } catch (err) {
    if (out) out.innerHTML = `<span style="color:var(--danger);">Interlock test error: ${escHtml(err.message)}</span>`;
    showToast(`Interlock test failed: ${err.message}`, "err");
  }
}

async function saveSettingsForm(reconnect) {
  const form = document.getElementById("settings-form");
  if (!form) {
    showToast("Settings form container not found", "err");
    return;
  }
  const elements = form.querySelectorAll('input[id^="cfg-"], select[id^="cfg-"], textarea[id^="cfg-"]');
  const payload = { reconnect: Boolean(reconnect) };
  for (const el of elements) {
    const key = el.id.slice(4);
    if (!key || key.startsWith("tab-")) continue;
    if (el.type === "checkbox") {
      payload[key] = Boolean(el.checked);
    } else if (el.type === "number" || el.inputMode === "numeric") {
      const raw = el.value.trim();
      const num = el.step && el.step !== "1" ? parseFloat(raw) : parseInt(raw, 10);
      if (Number.isNaN(num) || (el.inputMode === "numeric" && !/^\d+$/.test(raw))) {
        el.setAttribute("aria-invalid", "true");
        el.focus();
        showToast(`Invalid numeric value for ${key}`, "err");
        return;
      }
      if (key === "grid_buster_interlock_lease_ttl_sec" && (num < 15 || num > 300)) {
        switchModalTab("cfg", "cfg-tab-integrations");
        el.setAttribute("aria-invalid", "true");
        el.focus();
        showToast("Interlock Lease TTL must be between 15 and 300 seconds", "err");
        return;
      }
      el.setAttribute("aria-invalid", "false");
      payload[key] = num;
    } else {
      const trimmed = el.value.trim();
      if (key === "carto_api_key" && trimmed === (el.dataset.initialValue || "")) {
        continue;
      }
      payload[key] = trimmed;
    }
  }

  const prevTls = {
    enabled: Boolean(appState.station?.tls_enabled),
    cert: String(appState.station?.tls_certfile || ""),
    key: String(appState.station?.tls_keyfile || ""),
  };
  const tlsChanged =
    Boolean(payload.tls_enabled) !== prevTls.enabled ||
    String(payload.tls_certfile || "") !== prevTls.cert ||
    String(payload.tls_keyfile || "") !== prevTls.key;

  try {
    await apiCall("/api/config", "PUT", payload);
    if (tlsChanged) {
      showToast("Settings saved! Restart XarAC (e.g. pm2 restart) to apply Local HTTPS/TLS changes.");
    } else {
      const activeDbLabel = appState.database?.active_backend === "mysql" ? "MySQL" : "SQLite";
      showToast(reconnect ? "Settings saved & backends reconnected!" : `Settings saved to ${activeDbLabel}!`);
    }
    await refreshAll();
    closeAllModals();
  } catch (err) {
    const errMsg = String(err.message || "");
    if (/tls|certificate|private key/i.test(errMsg)) {
      switchModalTab("cfg", "cfg-tab-integrations");
      const keyField = document.getElementById("cfg-tls_keyfile");
      const certField = document.getElementById("cfg-tls_certfile");
      const targetField = /key/i.test(errMsg) && keyField && keyField.value.trim() ? keyField : certField;
      if (targetField) {
        targetField.setAttribute("aria-invalid", "true");
        targetField.focus();
      }
      const tlsOut = document.getElementById("tls-test-result");
      if (tlsOut) tlsOut.innerHTML = `<span style="color:var(--danger);">${escHtml(errMsg)}</span>`;
    }
    showToast(`Failed to save settings: ${errMsg}`, "err");
  }
}

async function testSmtpRelay() {
  const out = document.getElementById("smtp-test-result");
  if (out) out.textContent = "Testing Postfix SMTP relay (EHLO + NOOP)...";
  try {
    // Save current SMTP inputs first so test reflects typed values
    const hostEl = document.getElementById("cfg-smtp_host");
    const portEl = document.getElementById("cfg-smtp_port");
    const tlsEl = document.getElementById("cfg-smtp_use_tls");
    if (hostEl && portEl) {
      await apiCall("/api/config", "PUT", {
        smtp_host: hostEl.value.trim(),
        smtp_port: parseInt(portEl.value, 10) || 25,
        smtp_use_tls: Boolean(tlsEl?.checked),
      });
    }
    const res = await apiCall("/api/integrations/test-smtp", "POST");
    if (res.ok) {
      if (out) out.innerHTML = `<span style="color:var(--ok);">SMTP OK (${escHtml(res.host)}:${res.port}) &mdash; ${escHtml(res.banner)}</span>`;
      showToast(`Postfix SMTP reachable at ${res.host}:${res.port}`);
    } else {
      if (out) out.innerHTML = `<span style="color:var(--danger);">SMTP Error: ${escHtml(res.error)}</span>`;
      showToast(`SMTP test failed: ${res.error}`, "err");
    }
  } catch (err) {
    if (out) out.innerHTML = `<span style="color:var(--danger);">SMTP Error: ${escHtml(err.message)}</span>`;
    showToast(`SMTP test failed: ${err.message}`, "err");
  }
}

async function testAiGateway() {
  const out = document.getElementById("ai-test-result");
  if (out) out.textContent = "Querying ai-gateway...";
  try {
    const urlEl = document.getElementById("cfg-ai_gateway_url");
    const modelEl = document.getElementById("cfg-ai_model_name");
    const charsEl = document.getElementById("cfg-ai_max_response_chars");
    if (urlEl && modelEl) {
      await apiCall("/api/config", "PUT", {
        ai_gateway_url: urlEl.value.trim(),
        ai_model_name: modelEl.value.trim() || "qwen3.5:0.8b",
        ai_max_response_chars: parseInt(charsEl?.value, 10) || 380,
      });
    }
    const res = await apiCall("/api/integrations/test-ai", "POST", {
      prompt: "Say hello to an HF amateur radio operator in one short sentence.",
    });
    if (res.ok) {
      if (out) out.innerHTML = `<span style="color:var(--ok);">Model <code>${escHtml(res.model)}</code> replied:</span> ${escHtml(res.reply)}`;
      showToast(`AI Gateway OK (${res.model})`);
    } else {
      if (out) out.innerHTML = `<span style="color:var(--danger);">AI Gateway Error: ${escHtml(res.error)}</span>`;
      showToast(`AI test failed: ${res.error}`, "err");
    }
  } catch (err) {
    if (out) out.innerHTML = `<span style="color:var(--danger);">AI Gateway Error: ${escHtml(err.message)}</span>`;
    showToast(`AI test failed: ${err.message}`, "err");
  }
}

// ============================================================================
// 2. CALL CQ MODAL (`modal-cq`)
// ============================================================================
function renderCqModal(body) {
  let slotOptions = `<option value="0">CF (Slot 0 — No QSY)</option>`;
  for (let s = 1; s <= 10; s++) slotOptions += `<option value="${s}" ${s === 1 ? "selected" : ""}>Slot +${s}</option>`;
  for (let s = -1; s >= -5; s--) slotOptions += `<option value="${s}">Slot ${s}</option>`;

  body.innerHTML = `
    <div class="section-box">
      <h4>TRANSMIT CQ ON CALLING FREQUENCY &amp; AUTO-QSY TO SLOT</h4>
      <div class="form-grid">
        <div class="form-group">
          <label>CQ Type</label>
          <select id="cq-type">
            <option value="CQ">Standard CQ</option>
            <option value="EMCOMM">CQ EMCOMM</option>
            <option value="POTA">CQ POTA</option>
            <option value="SOTA">CQ SOTA</option>
            <option value="DX">CQ DX</option>
          </select>
        </div>
        <div class="form-group">
          <label>Target QSO Bandwidth</label>
          <select id="cq-bw">
            <option value="500">500 Hz</option>
            <option value="2300" selected>2300 Hz</option>
            <option value="2750">2750 Hz</option>
          </select>
        </div>
        <div class="form-group">
          <label>Listening Slot</label>
          <select id="cq-slot">${slotOptions}</select>
        </div>
        <div class="form-group">
          <label>Optional Free Text (Max 20 chars)</label>
          <input id="cq-freetext" type="text" maxlength="20" placeholder="e.g. K-1234 POTA" />
        </div>
      </div>
      <label class="checkbox-row"><input id="cq-autoslot" type="checkbox" checked /> Auto-Select Clear Slot if Slot 0 is selected</label>
    </div>
    <div class="modal-footer">
      <button class="btn-primary" onclick="submitCqModal()">Transmit CQ Frame (:8100)</button>
    </div>
  `;
}

async function submitCqModal() {
  const cq_type = document.getElementById("cq-type").value;
  const bandwidth = parseInt(document.getElementById("cq-bw").value, 10) || 2300;
  const slot = parseInt(document.getElementById("cq-slot").value, 10) || 0;
  const free_text = document.getElementById("cq-freetext").value.trim();
  const auto_select_slot = document.getElementById("cq-autoslot").checked;
  const res = await apiCall("/api/kiss/cq", "POST", { cq_type, bandwidth, slot, auto_select_slot, free_text });
  showToast(`Transmitted ${res.cq_type} on CF; listening on Slot ${res.slot}`);
  await refreshAll();
  closeAllModals();
}

// ============================================================================
// 3. BROADCAST MODAL (`modal-broadcast`)
// ============================================================================
async function renderBroadcastModal(body, prefillTo = "ALL") {
  const heard = await apiCall("/api/kiss/heard?limit=30");
  const targetCall = String(prefillTo || "ALL").trim().toUpperCase() || "ALL";
  const rows = (heard.broadcasts || [])
    .map(
      (b) => `<tr>
        <td>${renderUtcTimeEl(b.broadcast_time || b.creation_time, { includeSeconds: true })}</td>
        <td><strong>${escHtml(b.from_callsign)}</strong></td>
        <td>${escHtml(b.to_callsign)}</td>
        <td>${escHtml(b.via_callsign || "-")}</td>
        <td>${escHtml(b.broadcast_message)}</td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <h4 id="bcast-form-heading">SEND UNCONNECTED BROADCAST</h4>
      <form id="bcast-form" aria-labelledby="bcast-form-heading" onsubmit="event.preventDefault(); submitBroadcastModal();">
        <div class="form-grid">
          <div class="form-group">
            <label for="bcast-to">To Callsign (or ALL / QST)</label>
            <input id="bcast-to" name="to_callsign" type="text" value="${escHtml(targetCall)}" autocorrect="off" autocapitalize="characters" spellcheck="false" enterkeyhint="next" />
          </div>
          <div class="form-group">
            <label for="bcast-via">Via Digipeater (Optional)</label>
            <input id="bcast-via" name="via_callsign" type="text" placeholder="Optional" autocorrect="off" autocapitalize="characters" spellcheck="false" enterkeyhint="next" />
          </div>
          <div class="form-group full-width">
            <label for="bcast-msg">Broadcast Message <span aria-hidden="true">*</span></label>
            <input id="bcast-msg" name="message" type="text" placeholder="Enter broadcast message..." enterkeyhint="send" required />
          </div>
        </div>
        <div class="modal-footer">
          <button type="submit" class="btn-primary">Transmit Broadcast</button>
        </div>
      </form>
    </div>
    <div class="section-box">
      <h4>RECENT BROADCAST LOG</h4>
      <table class="modal-table">
        <thead><tr><th scope="col">UTC Date/Time</th><th scope="col">From</th><th scope="col">To</th><th scope="col">Via</th><th scope="col">Message</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="5" class="muted">No broadcasts yet.</td></tr>`}</tbody>
      </table>
    </div>
  `;
  const msgEl = document.getElementById("bcast-msg");
  if (msgEl) {
    msgEl.addEventListener("input", () => msgEl.removeAttribute("aria-invalid"));
    msgEl.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        if (ev.isComposing || ev.keyCode === 229) {
          ev.preventDefault();
        }
      }
    });
    if (targetCall !== "ALL") {
      msgEl.focus();
    }
  }
}

async function submitBroadcastModal() {
  const toEl = document.getElementById("bcast-to");
  const viaEl = document.getElementById("bcast-via");
  const msgEl = document.getElementById("bcast-msg");
  const to_callsign = toEl.value.trim() || "ALL";
  const via_callsign = viaEl.value.trim();
  const message = msgEl.value.trim();
  if (!message) {
    msgEl.setAttribute("aria-invalid", "true");
    msgEl.focus();
    return showToast("Please enter a broadcast message", "err");
  }
  msgEl.removeAttribute("aria-invalid");
  await apiCall("/api/kiss/broadcast", "POST", { to_callsign, via_callsign, message });
  showToast(`Broadcast sent to ${to_callsign.toUpperCase()}`);
  await refreshAll();
  await renderBroadcastModal(document.getElementById("modal-body"), to_callsign);
}

// ============================================================================
// 4. VMAIL MAILBOX & COMPOSER MODAL (`modal-vmail`)
// ============================================================================
function formatVmailDisplayTime(isoStr, includeSeconds = false) {
  return formatUtcDateTime(isoStr, { includeSeconds, emptyFallback: "—" });
}

async function renderVmailModal(body, folderId = 1, openGuid = null) {
  const prevFolderId = activeVmailFolderId;
  activeVmailFolderId = Number(folderId);
  if (prevFolderId !== activeVmailFolderId && !openGuid) {
    activeVmailReadGuid = null;
  }
  editingVmailGuid = null;
  const [freshStatus, freshHeard, vmails, templates, relayNotifs, vmailAuto] = await Promise.all([
    apiCall("/api/status"),
    apiCall("/api/kiss/heard?limit=100"),
    apiCall(`/api/vmail?folder_id=${folderId}`),
    apiCall("/api/vmail/templates"),
    apiCall("/api/vmail/relay-notifications"),
    apiCall("/api/vmail/auto-deliver/status").catch(() => null),
  ]);
  if (freshStatus) {
    appState = freshStatus;
    if (vmailAuto) appState.vmail_auto = vmailAuto;
    renderStatus(appState);
  }
  const vaStatus = vmailAuto || appState.vmail_auto || {};
  const jobsByVmail = new Map((vaStatus.jobs || []).map((j) => [String(j.vmail_guid || ""), j]));
  if (freshHeard) {
    lastHeardCache = freshHeard;
  }
  vmailTemplatesCache = templates || [];
  vmailFolderListCache = Array.isArray(vmails) ? vmails.slice() : [];
  vmailFolderCache = new Map(vmailFolderListCache.map((v) => [String(v.guid), v]));

  if (Number(folderId) === 1) {
    const liveUnread = vmailFolderListCache.filter((v) => !Number(v.read_status)).length;
    appState.vmail_counts = {
      ...(appState.vmail_counts || {}),
      inbox: vmailFolderListCache.length,
      unread_inbox: liveUnread,
    };
    renderStatus(appState);
  }
  const counts = appState.vmail_counts || {};
  const unreadInbox = Math.max(0, Number(counts.unread_inbox || 0));

  const folderNames = { 1: "Inbox", 2: "Sent", 3: "Outbox", 4: "Parking", 5: "Drafts" };
  const folderBtns = Object.entries(folderNames)
    .map(([fid, name]) => {
      const fnum = Number(fid);
      let badgeHtml = "";
      if (fnum === 1 && unreadInbox > 0) {
        badgeHtml = `<span id="vmail-tab-unread-badge" class="tab-count-badge">${unreadInbox} new</span>`;
      } else if (fnum === 3 && Number(counts.outbox || 0) > 0) {
        badgeHtml = ` (${Number(counts.outbox)})`;
      } else if (fnum === 4 && Number(counts.parking || 0) > 0) {
        badgeHtml = ` (${Number(counts.parking)})`;
      } else if (fnum === 5 && Number(counts.drafts || 0) > 0) {
        badgeHtml = ` (${Number(counts.drafts)})`;
      }
      return `<button type="button" class="tab-btn ${fnum === Number(folderId) ? "active" : ""}" onclick="renderVmailModal(document.getElementById('modal-body'), ${fid})">${name}${badgeHtml}</button>`;
    })
    .join("");

  const isConnected = appState.modem?.link_state === "CONNECTED";
  const partnerCall = String(appState.session?.partner?.callsign || appState.modem?.connected_callsign || "").trim().toUpperCase();
  const partnerBase = partnerCall.split("/")[0].split("-")[0];
  const partnerServices = String(appState.session?.partner?.services || "").toUpperCase();
  const partnerIsEmailGw = partnerServices.includes("E") || !partnerServices;
  const myCall = String(appState.station?.callsign || "").trim().toUpperCase();
  const showConnectUnderCall = Number(folderId) === 3 || Number(folderId) === 4;
  const canEditFolder = Number(folderId) === 3 || Number(folderId) === 5;

  // Build deduplicated list of heard Email Gateways (<S:E>) & VMail Relays (<S:V>).
  // `/api/kiss/heard` returns rows newest-first, so keep each station's MOST RECENT beacon SNR
  // (never let an older historical peak override a faded signal) and prioritize current-band + recent (<=60m).
  const activeBand = String(appState.rig?.band || "").trim().toLowerCase();
  const RECENT_GW_MAX_AGE_MIN = 60;
  const parseHeardAgeMin = (isoStr) => {
    const clean = String(isoStr || "").trim();
    if (!clean) return Number.POSITIVE_INFINITY;
    try {
      if (typeof Temporal !== "undefined" && Temporal.Now && Temporal.Instant) {
        const diff = Temporal.Now.instant().since(Temporal.Instant.from(clean), { largestUnit: "minute" });
        return Math.max(0, diff.total({ unit: "minute" }));
      }
    } catch {
      // Fallback to Date.parse for non-Z timestamps
    }
    const ms = Date.parse(clean);
    if (!Number.isFinite(ms)) return Number.POSITIVE_INFINITY;
    return Math.max(0, (Date.now() - ms) / 60000);
  };
  const formatCompactAge = (ageMin) => {
    if (!Number.isFinite(ageMin)) return "";
    const wholeMin = Math.max(0, Math.round(ageMin));
    const hours = Math.floor(wholeMin / 60);
    const mins = wholeMin % 60;
    if (typeof Intl !== "undefined" && typeof Intl.DurationFormat === "function") {
      try {
        const fmt = new Intl.DurationFormat(undefined, { style: "narrow" });
        const dur = hours > 0 ? (mins > 0 ? { hours, minutes: mins } : { hours }) : { minutes: wholeMin };
        return `${fmt.format(dur)} ago`;
      } catch {
        // Fallback below
      }
    }
    return hours > 0 ? `${hours}h ${mins}m ago` : `${wholeMin}m ago`;
  };
  const heardByBase = new Map();
  for (const c of lastHeardCache?.cqframes || []) {
    const rawCall = String(c.from_callsign || "").trim().toUpperCase();
    const baseCall = rawCall.split("/")[0].split("-")[0];
    if (!baseCall || baseCall === myCall) continue;
    const isEg = Boolean(c.is_email_gateway);
    const isVm = Boolean(c.vmail_parking_allowed);
    if (!isEg && !isVm) continue;
    if (heardByBase.has(baseCall)) continue;
    const snrNum = Number.isFinite(Number(c.snr)) ? Number(c.snr) : -99;
    const band = String(c.band || "");
    const ageMin = parseHeardAgeMin(c.cqframe_time || c.creation_time);
    const sameBand = Boolean(activeBand) && band.toLowerCase() === activeBand;
    const isRecent = ageMin <= RECENT_GW_MAX_AGE_MIN;
    const tier = sameBand && isRecent ? 0 : sameBand ? 1 : isRecent ? 2 : 3;
    heardByBase.set(baseCall, {
      callsign: baseCall,
      snr: snrNum,
      band,
      ageMin,
      ageLabel: formatCompactAge(ageMin),
      tier,
      isEmailGw: isEg,
      isVmail: isVm,
    });
  }
  const heardGateways = Array.from(heardByBase.values()).toSorted(
    (a, b) => a.tier - b.tier || b.snr - a.snr || a.ageMin - b.ageMin
  );
  const topEmailGwObj = heardGateways.find((g) => g.isEmailGw) || null;
  const topEmailGw = topEmailGwObj?.callsign || "";
  const gwDatalistOpts = heardGateways
    .map((g) => {
      const caps = [g.isEmailGw ? "Email GW" : "", g.isVmail ? "VMail" : ""].filter(Boolean).join(" / ");
      const snrStr = g.snr > -99 ? `${g.snr >= 0 ? "+" : ""}${g.snr} dB` : "";
      const label = [caps, snrStr, g.band, g.ageLabel].filter(Boolean).join(", ");
      return `<option value="${escHtml(g.callsign)}">${escHtml(label)}</option>`;
    })
    .join("");

  const requestedGuid = openGuid && vmailFolderCache.has(String(openGuid))
    ? String(openGuid)
    : activeVmailReadGuid && vmailFolderCache.has(String(activeVmailReadGuid))
      ? String(activeVmailReadGuid)
      : null;

  const rows = vmailFolderListCache
    .map((v) => {
      const guidStr = String(v.guid || "");
      const safeGuid = escHtml(guidStr);
      const fromCall = String(v.from_callsign || "").trim().toUpperCase();
      const toCall = String(v.to_callsign || "").trim().toUpperCase();
      const viaCall = String(v.via_callsign || "").trim().toUpperCase();
      const recipEmail = String(v.recipient_email || "").trim();
      const destLabel = toCall || recipEmail || "Email Gateway";
      const subjText = String(v.subject || "(No Subject)");
      const safeSubj = escHtml(subjText);
      const dialCall = viaCall || toCall;
      const dialBase = dialCall.split("/")[0].split("-")[0];
      const fullMsg = String(v.msg || "");
      const compactPreview = fullMsg.replace(/\s+/g, " ").trim();
      const previewText = compactPreview.length > 90
        ? `${compactPreview.slice(0, 90)}…`
        : compactPreview || "(Empty message)";
      const isUnreadInbox = Number(folderId) === 1 && !Number(v.read_status);
      const isSelected = requestedGuid === guidStr;
      const displayTime = formatVmailDisplayTime(v.sent_received_time || v.creation_time);

      let connectBtn = "";
      if (showConnectUnderCall) {
        if (dialCall) {
          connectBtn =
            isConnected && partnerBase && partnerBase === dialBase
              ? `<button type="button" class="btn-xs btn-accent vmail-cell-connect" onclick="pushActiveVmailsNow()" title="Already connected to ${escHtml(dialCall)} — push waiting VMails now" aria-label="Push Now to ${escHtml(dialCall)}">Push Now</button>`
              : `<div class="vmail-call-actions">
                  <button type="button" class="btn-xs btn-primary vmail-cell-connect" data-vmail-call="${escHtml(dialCall)}" onclick="connectForVmail(this.dataset.vmailCall)" title="Connect to ${escHtml(dialCall)} on RF to deliver this VMail" aria-label="Connect to ${escHtml(dialCall)} for VMail ${safeSubj}">Connect</button>
                  <button type="button" class="btn-xs btn-accent" data-ale-call="${escHtml(dialCall)}" onclick="openAleForCall(this.dataset.aleCall)" title="Multi-Band ALE Hunt for ${escHtml(dialCall)} across Allowed Bands" aria-label="ALE Hunt for ${escHtml(dialCall)}">ALE</button>
                </div>`;
        } else if (recipEmail) {
          if (isConnected && partnerIsEmailGw) {
            connectBtn = `<button type="button" class="btn-xs btn-accent vmail-cell-connect" onclick="pushActiveVmailsNow()" title="Connected to Email Gateway ${escHtml(partnerCall)} — push email VMail now" aria-label="Push email VMail ${safeSubj} via ${escHtml(partnerCall)}">Push Now</button>`;
          } else if (topEmailGwObj) {
            const gwSnrTxt = topEmailGwObj.snr > -99 ? ` (${topEmailGwObj.snr >= 0 ? "+" : ""}${topEmailGwObj.snr} dB)` : "";
            const gwMeta = [topEmailGwObj.band, topEmailGwObj.ageLabel].filter(Boolean).join(", ");
            const gwTitle = `Connect to best recent Email Gateway ${topEmailGw}${gwSnrTxt}${gwMeta ? ` — ${gwMeta}` : ""} (<S:E>) to deliver this email`;
            connectBtn = `<button type="button" class="btn-xs btn-primary vmail-cell-connect" onclick="connectForVmail('${escHtml(topEmailGw)}')" title="${escHtml(gwTitle)}" aria-label="Connect to Email Gateway ${escHtml(topEmailGw)} for ${escHtml(recipEmail)}">Connect ${escHtml(topEmailGw)}${escHtml(gwSnrTxt)}</button>`;
          } else {
            connectBtn = `<span class="muted" style="font-size:10.5px;">Connect to any Email GW (&lt;S:E&gt;)</span>`;
          }
        }
      }
      let toDisplay = "";
      if (toCall) {
        toDisplay = `<span><strong>${escHtml(toCall)}</strong>${viaCall ? ` <span class="muted">(via ${escHtml(viaCall)})</span>` : ""}</span>`;
        if (recipEmail) {
          toDisplay += `<span class="muted" style="font-size:11px;">✉ ${escHtml(recipEmail)}</span>`;
        }
      } else if (recipEmail) {
        toDisplay = `<span><strong>✉ ${escHtml(recipEmail)}</strong>${viaCall ? ` <span class="muted">(via ${escHtml(viaCall)})</span>` : ` <span class="muted">(Any Email GW)</span>`}</span>`;
      } else {
        toDisplay = `<span class="muted">(Unaddressed)</span>`;
      }
      const canReply = fromCall && (Number(folderId) === 1 || fromCall !== myCall);
      const newBadge = isUnreadInbox
        ? `<span class="badge badge-warn vmail-new-badge">NEW</span>`
        : "";
      const subjCell = `<button type="button" class="vmail-subj-btn" data-vmail-action="read" data-vmail-guid="${safeGuid}" aria-expanded="${isSelected ? "true" : "false"}" aria-controls="vmail-reader-panel" title="Open full VMail in reader below">${newBadge}<span class="vmail-subj-text">${safeSubj}</span></button>`;
      const msgCell = `<button type="button" class="vmail-preview-btn" data-vmail-action="read" data-vmail-guid="${safeGuid}" title="Open full VMail in reader below">${escHtml(previewText)}</button>`;
      const readBtn = `<button type="button" class="btn-xs ${isSelected ? "btn-accent" : "btn-secondary"} vmail-btn-read" data-vmail-action="read" data-vmail-guid="${safeGuid}" aria-pressed="${isSelected ? "true" : "false"}" aria-controls="vmail-reader-panel" title="Read full VMail ${safeSubj}" aria-label="${isSelected ? "Reading" : "Read"} VMail ${safeSubj} from ${escHtml(fromCall)}">${isSelected ? "Reading" : "Read"}</button> `;
      const markReadBtn = isUnreadInbox
        ? `<button type="button" class="btn-xs btn-secondary vmail-btn-mark-read" onclick="markVmailRead('${safeGuid}', false)" title="Mark this VMail as read" aria-label="Mark Read VMail ${safeSubj} from ${escHtml(fromCall)}">Mark Read</button> `
        : "";
      const editBtn = canEditFolder
        ? `<button type="button" class="btn-xs btn-secondary" onclick="editVmailItem('${safeGuid}')" title="Edit this VMail in the composer below" aria-label="Edit VMail ${safeSubj} to ${escHtml(destLabel)}">Edit</button> `
        : "";
      const moveOutboxBtn = Number(folderId) === 5
        ? `<button type="button" class="btn-xs btn-primary" onclick="moveVmailToOutbox('${safeGuid}')" title="Move this Draft into Outbox for delivery" aria-label="Move to Outbox VMail ${safeSubj} to ${escHtml(destLabel)}">Move to Outbox</button> `
        : "";
      const job = jobsByVmail.get(guidStr) || null;
      let jobStatusHtml = "";
      let jobActionBtns = "";
      if (Number(folderId) === 3) {
        const jState = String(job?.state || "").toLowerCase();
        const isJobActive = ["pending", "direct_trying", "gathering_path", "watching", "relay_trying"].includes(jState);
        if (job && jState && !["delivered", "parked", "cancelled"].includes(jState)) {
          const stateLabels = {
            pending: ["Auto Queued", "badge-info"],
            direct_trying: [`Direct #${Number(job.direct_attempts || 1)}`, "badge-warn"],
            gathering_path: ["Gathering Path", "badge-info"],
            watching: [`Watching ${job.watch_band || ""} · ${formatWatchCountdown(job.watch_remaining_sec)}`, "badge-ok"],
            relay_ready: ["Relays Ready", "badge-warn"],
            relay_trying: [`Parking${job.chosen_relay ? ` via ${job.chosen_relay}` : ""}`, "badge-warn"],
            failed: ["Auto Failed", "badge-danger"],
          };
          const [lbl, cls] = stateLabels[jState] || [jState, ""];
          const tipTxt = job.last_event || job.last_error || "";
          jobStatusHtml = `<div class="vmail-job-status"><span class="badge ${cls}" title="${escHtml(tipTxt)}">${escHtml(lbl)}</span></div>`;
        }
        if (isJobActive) {
          if (toCall && jState !== "relay_trying") {
            jobActionBtns += `<button type="button" class="btn-xs btn-accent" onclick="parkVmailNow('${safeGuid}')" title="Skip watch timer and park on best scored two-hop relay now">Park Now</button> `;
          }
          jobActionBtns += `<button type="button" class="btn-xs btn-warn" onclick="cancelVmailAutoDeliver('${safeGuid}')" title="Stop hands-off auto-delivery (VMail stays in Outbox)">Stop Auto</button> `;
        } else {
          jobActionBtns += `<button type="button" class="btn-xs btn-primary" onclick="startVmailAutoDeliver('${safeGuid}')" title="Start hands-off delivery (direct try -> path data -> watch -> scored relay park)">Auto-Deliver</button> `;
        }
        if (toCall) {
          jobActionBtns += `<button type="button" class="btn-xs btn-secondary" onclick="inspectVmailRelays('${escHtml(toCall)}', '${safeGuid}')" title="Rank two-hop &lt;S:V&gt; relays for ${escHtml(toCall)} using cqframe + Path Finder + PSKReporter + VOACAP">Best Relays</button> `;
        }
      }
      const rowClasses = [
        "vmail-row",
        isUnreadInbox ? "vmail-row-unread" : "",
        isSelected ? "vmail-row-selected" : "",
      ].filter(Boolean).join(" ");
      return `<tr class="${rowClasses}" data-vmail-guid="${safeGuid}">
        <td style="white-space:nowrap;">${escHtml(displayTime)}</td>
        <td><strong>${escHtml(v.from_callsign)}</strong></td>
        <td>
          <div class="vmail-call-cell">
            ${toDisplay}
            ${connectBtn}
            ${jobStatusHtml}
          </div>
        </td>
        <td class="vmail-subj-cell">${subjCell}</td>
        <td>${msgCell}</td>
        <td class="vmail-action-cell" style="white-space:nowrap;">
          ${readBtn}${markReadBtn}${jobActionBtns}${canReply ? `<button type="button" class="btn-xs btn-primary" onclick="replyToVmail('${safeGuid}')" title="Reply to ${escHtml(fromCall)} in the VMail composer below" aria-label="Reply to ${escHtml(fromCall)} about ${safeSubj}">Reply</button> ` : ""}${editBtn}${moveOutboxBtn}${recipEmail ? `<button type="button" class="btn-xs btn-accent" onclick="relayVmailEmail('${safeGuid}', ${folderId})" title="Relay this VMail to ${escHtml(recipEmail)} via Postfix SMTP" aria-label="SMTP relay VMail ${safeSubj}">SMTP</button> ` : ""}<button type="button" class="btn-xs btn-danger" onclick="deleteVmailItem('${safeGuid}', ${folderId})" aria-label="Delete VMail ${safeSubj}">Delete</button>
        </td>
      </tr>`;
    })
    .join("");

  const relayRows = (relayNotifs || [])
    .slice(0, 10)
    .map(
      (n) => `<tr>
        <td>${renderUtcTimeEl(n.notification_time, { includeSeconds: true })}</td>
        <td><strong>${escHtml(n.from_callsign)}</strong></td>
        <td><strong>${escHtml(n.to_callsign)}</strong></td>
        <td>${escHtml(n.band)}</td>
        <td>${n.snr} dB</td>
        <td>${n.vmail_count} waiting</td>
      </tr>`
    )
    .join("");

  const tplOpts = `<option value="">-- Optional Radiogram / IARU Template --</option>` +
    vmailTemplatesCache.map((t, i) => `<option value="${i}">${escHtml(t.name)}</option>`).join("");

  const autoDeliverOn = vaStatus.enabled !== false;
  const autoPickupOn = vaStatus.pickup_enabled !== false;
  const txUsed = Number(vaStatus.tx_budget_used_1h || 0);
  const txMax = Number(vaStatus.tx_budget_max_1h || 8);
  const nextTxWait = Number(vaStatus.next_tx_allowed_in_sec || 0);

  body.innerHTML = `
    <div class="tab-bar">${folderBtns}</div>
    <div class="vmail-auto-bar" id="vmail-auto-controls">
      <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
        <button type="button" id="btn-toggle-vmail-auto-deliver" class="btn-xs ${autoDeliverOn ? "btn-ok" : "btn-secondary"}" onclick="toggleVmailAutoSetting('vmail_auto_deliver_enabled', ${!autoDeliverOn})" title="Toggle automatic Outbox direct try -> 2h watch -> two-hop relay parking">Auto-Deliver: ${autoDeliverOn ? "ON" : "OFF"}</button>
        <button type="button" id="btn-toggle-vmail-auto-pickup" class="btn-xs ${autoPickupOn ? "btn-ok" : "btn-secondary"}" onclick="toggleVmailAutoSetting('vmail_auto_pickup_enabled', ${!autoPickupOn})" title="Toggle automatic VMail pickup when a relay sends &lt;SMP&gt;/&lt;SMU&gt; addressed to you">Auto-Pickup (&lt;SMP&gt;): ${autoPickupOn ? "ON" : "OFF"}</button>
      </div>
      <div class="muted" style="font-size:11px;">
        RF Pacing: <strong>${txUsed}/${txMax}</strong> auto TX/hr${nextTxWait > 0 ? ` · Next slot in ${nextTxWait}s` : " · Ready"} · Watch: ${Number(vaStatus.watch_minutes || 120)}m
      </div>
    </div>
    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
        <h4 id="vmail-folder-heading" style="margin:0;">${folderNames[folderId] || "Mailbox"} (${vmailFolderListCache.length} messages${Number(folderId) === 1 && unreadInbox > 0 ? `, ${unreadInbox} unread` : ""})</h4>
        <div style="display:flex;gap:6px;align-items:center;">
          ${Number(folderId) === 1 && unreadInbox > 0 ? `<button type="button" id="btn-vmail-mark-all-read" class="btn-xs btn-secondary" onclick="markAllVmailsRead()">Mark All Read</button>` : ""}
          ${isConnected ? `<button type="button" class="btn-xs btn-accent" onclick="pushActiveVmailsNow()">Push Outbox/Parked VMails to ${escHtml(partnerCall)} Now</button>` : ""}
        </div>
      </div>
      ${vmailFolderListCache.length ? `<div class="muted" style="font-size:11px;margin-bottom:6px;">Click any message row, subject, or <strong>Read</strong> button to view the full VMail in the reader below.</div>` : ""}
      <div tabindex="0" role="region" aria-labelledby="vmail-folder-heading" class="table-wrapper">
        <table class="modal-table vmail-table">
          <thead><tr><th scope="col">Date/Time</th><th scope="col">From</th><th scope="col">To</th><th scope="col">Subject</th><th scope="col">Preview</th><th scope="col">Action</th></tr></thead>
          <tbody id="vmail-table-body">${rows || `<tr><td colspan="6" class="muted">No messages in this folder.</td></tr>`}</tbody>
        </table>
      </div>
    </div>

    <article id="vmail-reader-panel" class="section-box vmail-reader-panel" aria-labelledby="vmail-reader-subject" hidden></article>

    <div id="vmail-relays-panel" class="section-box vmail-relay-panel hidden"></div>

    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <h4 id="vmail-compose-heading" style="margin:0;">COMPOSE NEW VMAIL / RADIOGRAM</h4>
        <button type="button" id="btn-vmail-cancel-edit" class="btn-xs btn-secondary hidden" onclick="cancelVmailEdit()">Cancel Edit</button>
      </div>
      <form id="vmail-compose-form" aria-labelledby="vmail-compose-heading" novalidate>
        <div class="form-grid">
          <div class="form-group">
            <label for="vm-to">To Callsign (Optional if sending to Email Gateway)</label>
            <input id="vm-to" name="to_callsign" type="text" placeholder="W1AW (leave blank for email-only)" value="${escHtml(partnerCall)}" autocorrect="off" autocapitalize="characters" spellcheck="false" enterkeyhint="next" aria-invalid="false" data-error="vm-to-error" />
            <div id="vm-to-error" class="field-error-msg" hidden><span role="img" aria-label="Error">⚠</span> Enter either a Destination Callsign or a Recipient Email address.</div>
          </div>
          <div class="form-group">
            <label for="vm-via">Via Relay / Email Gateway (Optional — leave blank for any &lt;S:V&gt;/&lt;S:E&gt; station)</label>
            <input id="vm-via" name="via_callsign" type="text" list="vmail-gw-datalist" placeholder="${topEmailGw ? `e.g. ${escHtml(topEmailGw)}` : "e.g. KL7QR"}" autocorrect="off" autocapitalize="characters" spellcheck="false" enterkeyhint="next" />
            <datalist id="vmail-gw-datalist">${gwDatalistOpts}</datalist>
          </div>
          <div class="form-group">
            <label for="vm-email">Recipient Email (For Email Gateway — no callsign required)</label>
            <input id="vm-email" name="recipient_email" type="email" autocomplete="email" autocorrect="off" autocapitalize="none" spellcheck="false" placeholder="you@example.org" enterkeyhint="next" aria-invalid="false" data-error="vm-email-error" />
            <div id="vm-email-error" class="field-error-msg" hidden><span role="img" aria-label="Error">⚠</span> Enter a valid email address (e.g. name@example.com).</div>
          </div>
          <div class="form-group">
            <label for="vm-tpl">Load Template</label>
            <select id="vm-tpl" name="template" onchange="applyVmailTemplate(this.value)">${tplOpts}</select>
          </div>
          <div class="form-group full-width">
            <label for="vm-subj">Subject</label>
            <input id="vm-subj" name="subject" type="text" placeholder="Subject line..." enterkeyhint="next" />
          </div>
          <div class="form-group full-width">
            <label for="vm-body">Message Body <span aria-hidden="true">*</span></label>
            <textarea id="vm-body" name="msg" rows="3" placeholder="Type VMail content..." aria-invalid="false" data-error="vm-body-error"></textarea>
            <div id="vm-body-error" class="field-error-msg" hidden><span role="img" aria-label="Error">⚠</span> Message Body is required.</div>
          </div>
        </div>
        <div class="btn-row">
          <button type="button" id="btn-vmail-save-draft" class="btn-sm" onclick="submitVmailCompose(5)">Save to Drafts</button>
          <button type="submit" id="btn-vmail-submit-outbox" class="btn-primary">Queue in Outbox</button>
        </div>
      </form>
    </div>

    <div class="section-box">
      <h4 id="vmail-relay-heading">OVER-THE-AIR VMAIL RELAY NOTIFICATIONS (&lt;VM&gt;)</h4>
      <div tabindex="0" role="region" aria-labelledby="vmail-relay-heading" class="table-wrapper">
        <table class="modal-table">
          <thead><tr><th scope="col">UTC Date/Time</th><th scope="col">Relay</th><th scope="col">For</th><th scope="col">Band</th><th scope="col">SNR</th><th scope="col">Count</th></tr></thead>
          <tbody>${relayRows || `<tr><td colspan="6" class="muted">No VMail relay notifications received yet.</td></tr>`}</tbody>
        </table>
      </div>
    </div>
  `;

  const tableBody = document.getElementById("vmail-table-body");
  if (tableBody) {
    tableBody.addEventListener("click", (ev) => {
      const readTrigger = ev.target.closest("[data-vmail-action='read']");
      if (readTrigger) {
        ev.preventDefault();
        openVmailReader(readTrigger.dataset.vmailGuid, { focusReader: true, scrollIntoView: true });
        return;
      }
      if (ev.target.closest("button, a, input, select, textarea, summary, details")) return;
      if (window.getSelection && String(window.getSelection()).trim()) return;
      const row = ev.target.closest("tr.vmail-row[data-vmail-guid]");
      if (row) {
        openVmailReader(row.dataset.vmailGuid, { focusReader: true, scrollIntoView: true });
      }
    });
  }

  const readerPanel = document.getElementById("vmail-reader-panel");
  if (readerPanel) {
    readerPanel.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-reader-action]");
      if (!btn) return;
      const action = btn.dataset.readerAction;
      const guid = btn.dataset.vmailGuid || activeVmailReadGuid || "";
      if (action === "prev") {
        stepVmailReader(-1);
      } else if (action === "next") {
        stepVmailReader(1);
      } else if (action === "close") {
        closeVmailReader({ restoreFocus: true });
      } else if (action === "reply" && guid) {
        replyToVmail(guid);
      } else if (action === "mark-unread" && guid) {
        setVmailReadStatus(guid, false, false);
      } else if (action === "mark-read" && guid) {
        setVmailReadStatus(guid, true, false);
      } else if (action === "edit" && guid) {
        editVmailItem(guid);
      } else if (action === "move-outbox" && guid) {
        moveVmailToOutbox(guid);
      } else if (action === "smtp" && guid) {
        relayVmailEmail(guid, activeVmailFolderId);
      } else if (action === "delete" && guid) {
        deleteVmailItem(guid, activeVmailFolderId);
      }
    });
  }

  const composeForm = document.getElementById("vmail-compose-form");
  const vmToEl = document.getElementById("vm-to");
  const vmEmailEl = document.getElementById("vm-email");
  const vmBodyEl = document.getElementById("vm-body");
  if (composeForm) {
    composeForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      submitVmailCompose(3);
    });
  }
  if (vmToEl) {
    vmToEl.addEventListener("input", () => setVmailFieldError(vmToEl, ""));
  }
  if (vmEmailEl) {
    vmEmailEl.addEventListener("input", () => {
      setVmailFieldError(vmEmailEl, "");
      if (vmToEl && vmEmailEl.value.trim()) setVmailFieldError(vmToEl, "");
    });
    vmEmailEl.addEventListener("blur", () => {
      const val = vmEmailEl.value.trim();
      if (val && !isValidVmailEmail(val)) {
        setVmailFieldError(vmEmailEl, "Enter a valid email address (e.g. name@example.com).");
      }
    });
  }
  if (vmBodyEl) {
    vmBodyEl.addEventListener("input", () => setVmailFieldError(vmBodyEl, ""));
  }

  if (requestedGuid) {
    openVmailReader(requestedGuid, {
      focusReader: Boolean(openGuid),
      scrollIntoView: Boolean(openGuid),
    });
  } else {
    activeVmailReadGuid = null;
  }
}

function renderVmailReaderPane(v) {
  const panel = document.getElementById("vmail-reader-panel");
  if (!panel || !v) return;
  const key = String(v.guid || "");
  const safeGuid = escHtml(key);
  const idx = vmailFolderListCache.findIndex((item) => String(item.guid || "") === key);
  const total = vmailFolderListCache.length;
  const hasPrev = idx > 0;
  const hasNext = idx >= 0 && idx < total - 1;

  const folderNames = { 1: "Inbox", 2: "Sent", 3: "Outbox", 4: "Parking", 5: "Drafts" };
  const timeLabels = { 1: "Received", 2: "Sent", 3: "Queued", 4: "Parked", 5: "Saved" };
  const fId = Number(v.folder_id || activeVmailFolderId || 1);
  const folderLabel = folderNames[fId] || "Mailbox";
  const timeLabel = timeLabels[fId] || "Date / Time";

  const fromCall = String(v.from_callsign || "").trim().toUpperCase() || "—";
  const toCall = String(v.to_callsign || "").trim().toUpperCase();
  const viaCall = String(v.via_callsign || "").trim().toUpperCase();
  const recipEmail = String(v.recipient_email || "").trim();
  const myCall = String(appState.station?.callsign || "").trim().toUpperCase();
  const canReply = Boolean(fromCall && fromCall !== "—" && (fId === 1 || fromCall !== myCall));
  const canEdit = fId === 3 || fId === 5;
  const isInbox = fId === 1;
  const isUnread = !Number(v.read_status);

  const primaryRaw = String(v.sent_received_time || v.creation_time || "").trim();
  const createdRaw = String(v.creation_time || "").trim();
  const showComposed = Boolean(
    v.sent_received_time &&
    createdRaw &&
    formatVmailDisplayTime(v.sent_received_time, false) !== formatVmailDisplayTime(createdRaw, false)
  );

  const toParts = [];
  if (toCall) toParts.push(`<strong>${escHtml(toCall)}</strong>`);
  if (viaCall) toParts.push(`<span class="muted">via ${escHtml(viaCall)}</span>`);
  if (recipEmail) toParts.push(`<span>✉ ${escHtml(recipEmail)}</span>`);
  const toHtml = toParts.length ? toParts.join(" · ") : `<span class="muted">(Unaddressed)</span>`;

  const linkBits = [];
  if (v.snr !== null && v.snr !== undefined && String(v.snr).trim() !== "") {
    linkBits.push(`SNR ${escHtml(String(v.snr))} dB`);
  }
  if (v.bandwidth) linkBits.push(`${escHtml(String(v.bandwidth))} Hz`);
  if (v.modem_type) linkBits.push(escHtml(String(v.modem_type)));
  if (Number(v.has_attachment)) {
    const attBytes = Number(v.attachment_size || 0);
    linkBits.push(`Attachment${attBytes > 0 ? ` (${attBytes} B)` : ""}`);
  }

  const subjText = String(v.subject || "(No Subject)");
  const fullMsg = String(v.msg || "");
  const statusText = isInbox ? `${folderLabel} · ${isUnread ? "Unread" : "Read"}` : folderLabel;
  const unreadBadge = isInbox && isUnread
    ? `<span id="vmail-reader-unread-badge" class="badge badge-warn">UNREAD</span>`
    : "";

  const toggleReadBtn = isInbox
    ? (isUnread
      ? `<button type="button" id="btn-vmail-reader-toggle-read" class="btn-xs btn-secondary" data-reader-action="mark-read" data-vmail-guid="${safeGuid}">Mark Read</button>`
      : `<button type="button" id="btn-vmail-reader-toggle-read" class="btn-xs btn-secondary" data-reader-action="mark-unread" data-vmail-guid="${safeGuid}">Mark Unread</button>`)
    : "";

  panel.innerHTML = `
    <div class="vmail-reader-header">
      <div class="vmail-reader-title-wrap">
        ${unreadBadge}
        <h4 id="vmail-reader-subject" class="vmail-reader-subject" tabindex="-1">${escHtml(subjText)}</h4>
        ${idx >= 0 ? `<span class="muted" style="font-size:11px;">Message ${idx + 1} of ${total}</span>` : ""}
      </div>
      <div class="vmail-reader-nav">
        <button type="button" id="btn-vmail-reader-prev" class="btn-xs btn-secondary" data-reader-action="prev" ${hasPrev ? "" : "disabled"} title="Previous message in folder">◀ Prev</button>
        <button type="button" id="btn-vmail-reader-next" class="btn-xs btn-secondary" data-reader-action="next" ${hasNext ? "" : "disabled"} title="Next message in folder">Next ▶</button>
        <button type="button" id="btn-vmail-reader-close" class="btn-xs btn-secondary" data-reader-action="close" aria-label="Close message reader">✕ Close</button>
      </div>
    </div>
    <dl class="vmail-reader-meta">
      <div class="vmail-reader-meta-item">
        <dt>From</dt>
        <dd><strong>${escHtml(fromCall)}</strong></dd>
      </div>
      <div class="vmail-reader-meta-item">
        <dt>To</dt>
        <dd>${toHtml}</dd>
      </div>
      <div class="vmail-reader-meta-item">
        <dt>${escHtml(timeLabel)}</dt>
        <dd>${escHtml(formatVmailDisplayTime(primaryRaw, true))}${primaryRaw ? " UTC" : ""}</dd>
      </div>
      ${showComposed ? `
      <div class="vmail-reader-meta-item">
        <dt>Composed</dt>
        <dd>${escHtml(formatVmailDisplayTime(createdRaw, true))} UTC</dd>
      </div>` : ""}
      <div class="vmail-reader-meta-item">
        <dt>Folder / Status</dt>
        <dd id="vmail-reader-status-text">${escHtml(statusText)}</dd>
      </div>
      ${linkBits.length ? `
      <div class="vmail-reader-meta-item">
        <dt>RF / Metadata</dt>
        <dd>${linkBits.join(" · ")}</dd>
      </div>` : ""}
    </dl>
    <div id="vmail-reader-body" class="vmail-reader-body" tabindex="0" role="region" aria-label="VMail message body">${fullMsg ? escHtml(fullMsg) : `<span class="vmail-reader-empty">(Empty message body)</span>`}</div>
    <div class="vmail-reader-actions">
      <div class="vmail-reader-actions-group">
        ${canReply ? `<button type="button" id="btn-vmail-reader-reply" class="btn-xs btn-primary" data-reader-action="reply" data-vmail-guid="${safeGuid}">Reply to ${escHtml(fromCall)}</button>` : ""}
        ${toggleReadBtn}
        ${canEdit ? `<button type="button" class="btn-xs btn-secondary" data-reader-action="edit" data-vmail-guid="${safeGuid}">Edit</button>` : ""}
        ${fId === 5 ? `<button type="button" class="btn-xs btn-primary" data-reader-action="move-outbox" data-vmail-guid="${safeGuid}">Move to Outbox</button>` : ""}
        ${recipEmail ? `<button type="button" class="btn-xs btn-accent" data-reader-action="smtp" data-vmail-guid="${safeGuid}">SMTP Relay</button>` : ""}
      </div>
      <div class="vmail-reader-actions-group">
        <button type="button" class="btn-xs btn-danger" data-reader-action="delete" data-vmail-guid="${safeGuid}">Delete</button>
      </div>
    </div>
  `;
  panel.hidden = false;
}

function syncVmailTableSelection(selectedGuid) {
  const tbody = document.getElementById("vmail-table-body");
  if (!tbody) return;
  for (const row of tbody.querySelectorAll("tr.vmail-row[data-vmail-guid]")) {
    const rowGuid = row.dataset.vmailGuid || "";
    const isSel = Boolean(selectedGuid) && rowGuid === selectedGuid;
    row.classList.toggle("vmail-row-selected", isSel);
    const subjBtn = row.querySelector(".vmail-subj-btn");
    if (subjBtn) subjBtn.setAttribute("aria-expanded", isSel ? "true" : "false");
    const readBtn = row.querySelector(".vmail-btn-read");
    if (readBtn) {
      readBtn.textContent = isSel ? "Reading" : "Read";
      readBtn.classList.toggle("btn-accent", isSel);
      readBtn.classList.toggle("btn-secondary", !isSel);
      readBtn.setAttribute("aria-pressed", isSel ? "true" : "false");
    }
  }
}

function openVmailReader(guid, { focusReader = true, scrollIntoView = true } = {}) {
  const key = String(guid || "");
  const v = vmailFolderCache.get(key);
  if (!v) {
    closeVmailReader({ restoreFocus: false });
    return;
  }
  activeVmailReadGuid = key;
  syncVmailTableSelection(key);
  renderVmailReaderPane(v);

  if (activeVmailFolderId === 1 && !Number(v.read_status)) {
    setVmailReadStatus(key, true, false);
  }

  const panel = document.getElementById("vmail-reader-panel");
  if (scrollIntoView && panel && typeof panel.scrollIntoView === "function") {
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  if (focusReader) {
    const subjHeading = document.getElementById("vmail-reader-subject");
    if (subjHeading && typeof subjHeading.focus === "function") {
      subjHeading.focus();
    }
  }
}

function closeVmailReader({ restoreFocus = true } = {}) {
  const prevGuid = activeVmailReadGuid;
  activeVmailReadGuid = null;
  syncVmailTableSelection(null);
  const panel = document.getElementById("vmail-reader-panel");
  if (panel) {
    panel.hidden = true;
    panel.innerHTML = "";
  }
  if (restoreFocus && prevGuid) {
    const subjBtn = document.querySelector(
      `tr[data-vmail-guid="${escapeSelector(prevGuid)}"] .vmail-subj-btn`
    );
    if (subjBtn && typeof subjBtn.focus === "function") {
      subjBtn.focus();
    }
  }
}

function stepVmailReader(delta) {
  if (!vmailFolderListCache.length) return;
  const idx = vmailFolderListCache.findIndex((item) => String(item.guid || "") === String(activeVmailReadGuid || ""));
  const nextIdx = idx < 0 ? 0 : idx + delta;
  if (nextIdx < 0 || nextIdx >= vmailFolderListCache.length) return;
  const target = vmailFolderListCache[nextIdx];
  if (target?.guid) {
    openVmailReader(String(target.guid), { focusReader: true, scrollIntoView: true });
  }
}

const VMAIL_EMAIL_RE = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$/;

function isValidVmailEmail(val) {
  return VMAIL_EMAIL_RE.test(String(val || "").trim());
}

function setVmailFieldError(el, message) {
  if (!el) return;
  const errId = el.dataset?.error || "";
  const errEl = errId ? document.getElementById(errId) : null;
  const hasErr = Boolean(message);
  el.setAttribute("aria-invalid", hasErr ? "true" : "false");
  if (errEl) {
    if (hasErr) {
      errEl.innerHTML = `<span role="img" aria-label="Error">⚠</span> ${escHtml(message)}`;
      errEl.hidden = false;
    } else {
      errEl.hidden = true;
    }
  }
  if (errId) {
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errId);
    if (hasErr) ids.push(errId);
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
  }
}

async function setVmailReadStatus(guid, isRead, rerender = false) {
  const key = String(guid || "");
  if (!key) return;
  const wantRead = Boolean(isRead);
  const cached = vmailFolderCache.get(key);
  if (cached && Boolean(Number(cached.read_status)) === wantRead) return;
  try {
    const res = await apiCall(`/api/vmail/${encodeURIComponent(key)}/read`, "POST", { is_read: wantRead });
    if (cached) cached.read_status = wantRead ? 1 : 0;
    if (res?.vmail_counts) {
      appState.vmail_counts = res.vmail_counts;
      renderStatus(appState);
    }
    if (rerender && activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId, activeVmailReadGuid);
      return;
    }
    const rowEl = document.querySelector(`tr[data-vmail-guid="${escapeSelector(key)}"]`);
    if (rowEl && activeVmailFolderId === 1) {
      rowEl.classList.toggle("vmail-row-unread", !wantRead);
      const subjBtn = rowEl.querySelector(".vmail-subj-btn");
      const existingBadge = rowEl.querySelector(".vmail-new-badge");
      if (wantRead) {
        existingBadge?.remove();
        rowEl.querySelector(".vmail-btn-mark-read")?.remove();
      } else {
        if (subjBtn && !existingBadge) {
          const badge = document.createElement("span");
          badge.className = "badge badge-warn vmail-new-badge";
          badge.textContent = "NEW";
          subjBtn.prepend(badge);
        }
        const actionCell = rowEl.querySelector(".vmail-action-cell");
        if (actionCell && !rowEl.querySelector(".vmail-btn-mark-read")) {
          const markBtn = document.createElement("button");
          markBtn.type = "button";
          markBtn.className = "btn-xs btn-secondary vmail-btn-mark-read";
          markBtn.textContent = "Mark Read";
          markBtn.title = "Mark this VMail as read";
          markBtn.addEventListener("click", () => setVmailReadStatus(key, true, false));
          const readBtn = actionCell.querySelector(".vmail-btn-read");
          if (readBtn) {
            readBtn.insertAdjacentElement("afterend", markBtn);
            markBtn.insertAdjacentText("beforebegin", " ");
          } else {
            actionCell.prepend(markBtn);
          }
        }
      }
    }
    if (activeVmailReadGuid === key && cached && activeVmailFolderId === 1) {
      const readerPanel = document.getElementById("vmail-reader-panel");
      if (readerPanel && !readerPanel.hidden) {
        const titleWrap = readerPanel.querySelector(".vmail-reader-title-wrap");
        const existingReaderBadge = document.getElementById("vmail-reader-unread-badge");
        if (wantRead) {
          existingReaderBadge?.remove();
        } else if (titleWrap && !existingReaderBadge) {
          const b = document.createElement("span");
          b.id = "vmail-reader-unread-badge";
          b.className = "badge badge-warn";
          b.textContent = "UNREAD";
          titleWrap.prepend(b);
        }
        const statusDd = document.getElementById("vmail-reader-status-text");
        if (statusDd) statusDd.textContent = `Inbox · ${wantRead ? "Read" : "Unread"}`;
        const toggleBtn = document.getElementById("btn-vmail-reader-toggle-read");
        if (toggleBtn) {
          toggleBtn.dataset.readerAction = wantRead ? "mark-unread" : "mark-read";
          toggleBtn.textContent = wantRead ? "Mark Unread" : "Mark Read";
        }
      }
    }
    const unreadNow = Math.max(0, Number(appState.vmail_counts?.unread_inbox || 0));
    const inboxTabBtn = document.querySelector("#modal-body .tab-bar .tab-btn");
    let tabBadge = document.getElementById("vmail-tab-unread-badge");
    if (unreadNow > 0) {
      if (tabBadge) {
        tabBadge.textContent = `${unreadNow} new`;
      } else if (inboxTabBtn) {
        tabBadge = document.createElement("span");
        tabBadge.id = "vmail-tab-unread-badge";
        tabBadge.className = "tab-count-badge";
        tabBadge.textContent = `${unreadNow} new`;
        inboxTabBtn.appendChild(tabBadge);
      }
    } else if (tabBadge) {
      tabBadge.remove();
    }
    if (unreadNow === 0) {
      document.getElementById("btn-vmail-mark-all-read")?.remove();
    }
    const hdr = document.getElementById("vmail-folder-heading");
    if (hdr && activeVmailFolderId === 1) {
      const total = vmailFolderCache.size;
      hdr.textContent = `Inbox (${total} messages${unreadNow > 0 ? `, ${unreadNow} unread` : ""})`;
    }
  } catch (err) {
    console.warn("Failed to update VMail read status:", err.message || err);
    showToast(`Failed to update VMail read status: ${err.message || "Unknown error"}`, "err");
  }
}

async function markVmailRead(guid, rerender = false) {
  return setVmailReadStatus(guid, true, rerender);
}

async function markAllVmailsRead() {
  try {
    const res = await apiCall("/api/vmail/mark-all-read", "POST");
    if (res?.vmail_counts) {
      appState.vmail_counts = res.vmail_counts;
      renderStatus(appState);
    }
    showToast(`Marked ${res?.updated ?? 0} Inbox VMail(s) as read`);
    if (activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
    }
  } catch (err) {
    showToast(`Failed to mark all read: ${err.message}`, "err");
  }
}

function editVmailItem(guid) {
  const v = vmailFolderCache.get(String(guid));
  if (!v) return;
  editingVmailGuid = String(v.guid);
  const toEl = document.getElementById("vm-to");
  const viaEl = document.getElementById("vm-via");
  const emailEl = document.getElementById("vm-email");
  const subjEl = document.getElementById("vm-subj");
  const bodyEl = document.getElementById("vm-body");
  if (toEl) {
    toEl.value = String(v.to_callsign || "").trim().toUpperCase();
    setVmailFieldError(toEl, "");
  }
  if (viaEl) viaEl.value = String(v.via_callsign || "").trim().toUpperCase();
  if (emailEl) {
    emailEl.value = String(v.recipient_email || "").trim();
    setVmailFieldError(emailEl, "");
  }
  if (subjEl) subjEl.value = String(v.subject || "");
  if (bodyEl) {
    bodyEl.value = String(v.msg || "");
    setVmailFieldError(bodyEl, "");
  }
  const heading = document.getElementById("vmail-compose-heading");
  const destLabel = String(v.to_callsign || "").trim().toUpperCase() || String(v.recipient_email || "").trim() || "EMAIL GATEWAY";
  if (heading) heading.textContent = `EDITING VMAIL FOR ${destLabel}`;
  document.getElementById("btn-vmail-cancel-edit")?.classList.remove("hidden");
  const draftBtn = document.getElementById("btn-vmail-save-draft");
  if (draftBtn) draftBtn.textContent = "Update as Draft";
  const outboxBtn = document.getElementById("btn-vmail-submit-outbox");
  if (outboxBtn) outboxBtn.textContent = "Update in Outbox";
  document.getElementById("vmail-compose-form")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  bodyEl?.focus();
  showToast(`Loaded VMail for editing`);
}

function cancelVmailEdit() {
  editingVmailGuid = null;
  const heading = document.getElementById("vmail-compose-heading");
  if (heading) heading.textContent = "COMPOSE NEW VMAIL / RADIOGRAM";
  document.getElementById("btn-vmail-cancel-edit")?.classList.add("hidden");
  const draftBtn = document.getElementById("btn-vmail-save-draft");
  if (draftBtn) draftBtn.textContent = "Save to Drafts";
  const outboxBtn = document.getElementById("btn-vmail-submit-outbox");
  if (outboxBtn) outboxBtn.textContent = "Queue in Outbox";
  const subjEl = document.getElementById("vm-subj");
  const bodyEl = document.getElementById("vm-body");
  if (subjEl) subjEl.value = "";
  if (bodyEl) bodyEl.value = "";
}

async function moveVmailToOutbox(guid) {
  try {
    await apiCall(`/api/vmail/${encodeURIComponent(guid)}`, "PUT", { folder_id: 3 });
    showToast("Moved Draft VMail to Outbox");
    await refreshAll();
    await renderVmailModal(document.getElementById("modal-body"), 3);
  } catch (err) {
    showToast(`Failed to move VMail: ${err.message}`, "err");
  }
}

async function pushActiveVmailsNow() {
  try {
    const res = await apiCall("/api/vmail/push-active", "POST");
    showToast(`Queued ${res?.queued ?? 0} VMail(s) for delivery to ${res?.partner || "partner"}`);
    await refreshAll();
  } catch (error) {
    console.error("Failed to push VMail:", error);
    showToast("Failed to push VMail: " + (error.message || "Unknown error"), "err");
  }
}

function applyVmailTemplate(idxStr) {
  if (idxStr === "") return;
  const tpl = vmailTemplatesCache[parseInt(idxStr, 10)];
  if (!tpl) return;
  document.getElementById("vm-subj").value = tpl.subject || "";
  document.getElementById("vm-body").value = tpl.body || "";
}

function replyToVmail(guid) {
  const v = vmailFolderCache.get(String(guid));
  if (!v) return;
  if (activeVmailFolderId === 1 && !Number(v.read_status)) {
    markVmailRead(guid, false);
  }
  cancelVmailEdit();
  const fromCall = String(v.from_callsign || "").trim().toUpperCase();
  const rawSubj = String(v.subject || "").trim();
  const replySubj = /^re:/i.test(rawSubj) ? rawSubj : `Re: ${rawSubj || "(No Subject)"}`;
  const toEl = document.getElementById("vm-to");
  const viaEl = document.getElementById("vm-via");
  const emailEl = document.getElementById("vm-email");
  const subjEl = document.getElementById("vm-subj");
  const bodyEl = document.getElementById("vm-body");
  if (toEl) {
    toEl.value = fromCall;
    setVmailFieldError(toEl, "");
  }
  if (viaEl) viaEl.value = "";
  if (emailEl) {
    emailEl.value = "";
    setVmailFieldError(emailEl, "");
  }
  if (subjEl) subjEl.value = replySubj;
  const formEl = document.getElementById("vmail-compose-form");
  if (formEl) formEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
  if (bodyEl) {
    setVmailFieldError(bodyEl, "");
    bodyEl.focus();
  }
  showToast(`Replying to ${fromCall} — type your message and click Queue in Outbox`);
}

async function connectForVmail(callsign) {
  const target = String(callsign || "").trim().toUpperCase().replace(/-\d+$/, "");
  if (!target) return;
  const targetInput = document.getElementById("input-target-call");
  const viaInput = document.getElementById("input-via-call");
  if (targetInput) targetInput.value = target;
  if (viaInput) viaInput.value = "";
  closeAllModals();
  try {
    await connectStation(false);
  } catch (err) {
    showToast(`Connect to ${target} failed: ${err.message || "Unknown error"}`, "err");
  }
}

async function submitVmailCompose(folder_id) {
  const toEl = document.getElementById("vm-to");
  const emailEl = document.getElementById("vm-email");
  const bodyEl = document.getElementById("vm-body");
  const draftBtn = document.getElementById("btn-vmail-save-draft");
  const outboxBtn = document.getElementById("btn-vmail-submit-outbox");
  const to_callsign = (toEl?.value || "").trim().toUpperCase();
  const via_callsign = (document.getElementById("vm-via")?.value || "").trim().toUpperCase();
  const recipient_email = (emailEl?.value || "").trim();
  const subject = (document.getElementById("vm-subj")?.value || "").trim() || "(No Subject)";
  const msg = (bodyEl?.value || "").trim();

  setVmailFieldError(toEl, "");
  setVmailFieldError(emailEl, "");
  setVmailFieldError(bodyEl, "");

  if (!to_callsign && !recipient_email) {
    setVmailFieldError(toEl, "Enter either a Destination Callsign or a Recipient Email address.");
    toEl?.focus();
    return showToast("Enter a Destination Callsign or a Recipient Email address", "err");
  }
  if (recipient_email && !isValidVmailEmail(recipient_email)) {
    setVmailFieldError(emailEl, "Enter a valid email address (e.g. name@example.com).");
    emailEl?.focus();
    return showToast("Please enter a valid Recipient Email address", "err");
  }
  if (!msg) {
    setVmailFieldError(bodyEl, "Message Body is required.");
    bodyEl?.focus();
    return showToast("Message Body is required", "err");
  }

  const destLabel = to_callsign || recipient_email;
  if (draftBtn) draftBtn.disabled = true;
  if (outboxBtn) outboxBtn.disabled = true;
  try {
    if (editingVmailGuid) {
      const targetGuid = editingVmailGuid;
      await apiCall(`/api/vmail/${encodeURIComponent(targetGuid)}`, "PUT", {
        to_callsign,
        via_callsign,
        recipient_email,
        subject,
        msg,
        folder_id,
      });
      editingVmailGuid = null;
      showToast(folder_id === 5 ? "Updated Draft VMail" : `Updated VMail for ${destLabel} in Outbox`);
    } else {
      await apiCall("/api/vmail", "POST", { to_callsign, via_callsign, recipient_email, subject, msg, folder_id });
      showToast(folder_id === 5 ? "Saved VMail to Drafts" : `Queued VMail for ${destLabel} in Outbox`);
    }
    await refreshAll();
    await renderVmailModal(document.getElementById("modal-body"), folder_id);
  } catch (err) {
    showToast(`Failed to save VMail: ${err.message}`, "err");
  } finally {
    if (draftBtn) draftBtn.disabled = false;
    if (outboxBtn) outboxBtn.disabled = false;
  }
}

async function deleteVmailItem(guid, folderId) {
  await apiCall(`/api/vmail/${encodeURIComponent(guid)}`, "DELETE");
  if (activeVmailReadGuid === String(guid || "")) {
    activeVmailReadGuid = null;
  }
  showToast("Deleted VMail");
  await refreshAll();
  await renderVmailModal(document.getElementById("modal-body"), folderId);
}

async function relayVmailEmail(guid, folderId) {
  try {
    const res = await apiCall("/api/vmail/relay-email", "POST", { guid });
    if (res.sent) {
      showToast(`Relayed VMail to ${res.recipient} via ${res.host}`);
    } else {
      showToast(`SMTP relay failed: ${res.error}`, "err");
    }
    await refreshAll();
    await renderVmailModal(document.getElementById("modal-body"), folderId);
  } catch (err) {
    showToast(`SMTP relay failed: ${err.message}`, "err");
  }
}

function formatWatchCountdown(totalSec) {
  const sec = Math.max(0, Number(totalSec || 0));
  const hrs = Math.floor(sec / 3600);
  const mins = Math.floor((sec % 3600) / 60);
  const remSec = sec % 60;
  if (hrs > 0) return `${hrs}h ${String(mins).padStart(2, "0")}m`;
  if (mins > 0) return `${mins}m ${String(remSec).padStart(2, "0")}s`;
  return `${remSec}s`;
}

function renderVmailAutoBanner(va) {
  const el = document.getElementById("vmail-auto-banner");
  if (!el) return;
  const primary = va?.primary_job || null;
  const pickupRelay = String(va?.pickup_active_relay || "").trim();
  const pickupQueued = Array.isArray(va?.pickup_queue) ? va.pickup_queue.length : 0;

  if (!primary && !pickupRelay && !pickupQueued) {
    if (el.dataset.renderKey !== "hidden") {
      el.dataset.renderKey = "hidden";
      el.classList.add("hidden");
      el.innerHTML = "";
    }
    return;
  }

  let headline = "";
  let detail = "";
  let actionsHtml = "";
  if (pickupRelay) {
    headline = `VMail Auto-Pickup: ${pickupRelay}`;
    detail = "Connecting to collect waiting parked VMail(s) (<SMP>)";
    actionsHtml = `<button type="button" class="btn-xs btn-secondary" onclick="openModal('modal-vmail')">Open VMail</button>`;
  } else if (pickupQueued > 0 && !primary) {
    const nxt = va.pickup_queue[0]?.relay_callsign || "relay";
    headline = `VMail Auto-Pickup Queued (${pickupQueued})`;
    detail = `Waiting for clear channel to collect mail from ${nxt}`;
    actionsHtml = `<button type="button" class="btn-xs btn-secondary" onclick="openModal('modal-vmail')">Open VMail</button>`;
  } else if (primary) {
    const st = String(primary.state || "").toLowerCase();
    const tgt = primary.target_callsign || primary.recipient_email || "VMail";
    const guid = String(primary.vmail_guid || "");
    const safeGuid = escHtml(guid);
    if (st === "watching") {
      headline = `VMail Watch: ${tgt} (${primary.watch_band || ""})`;
      detail = `${formatWatchCountdown(primary.watch_remaining_sec)} left before relay parking · ${Number(va.tx_budget_used_1h || 0)}/${Number(va.tx_budget_max_1h || 8)} TX/hr`;
    } else if (st === "direct_trying") {
      headline = `VMail Auto-Deliver: Calling ${tgt}`;
      detail = primary.last_event || `Direct attempt #${Number(primary.direct_attempts || 1)}`;
    } else if (st === "gathering_path") {
      headline = `VMail Path Intel: ${tgt}`;
      detail = primary.last_event || "Collecting Path Finder & PSKReporter reports";
    } else if (st === "relay_trying") {
      headline = `VMail Auto-Park: ${tgt}`;
      detail = primary.last_event || `Parking via ${primary.chosen_relay || "best relay"}`;
    } else if (st === "relay_ready") {
      headline = `VMail Relays Ready: ${tgt}`;
      detail = `${(primary.relay_candidates || []).length} scored relay(s) ready — pick one in VMail`;
    } else {
      headline = `VMail Auto-Deliver: ${tgt}`;
      detail = primary.last_event || "Queued";
    }
    const parkBtn =
      primary.target_callsign && st !== "relay_trying"
        ? `<button type="button" class="btn-xs btn-accent" onclick="parkVmailNow('${safeGuid}')">Park Now</button>`
        : "";
    const relaysBtn = primary.target_callsign
      ? `<button type="button" class="btn-xs btn-secondary" onclick="openVmailAndInspectRelays('${escHtml(primary.target_callsign)}', '${safeGuid}')">Relays</button>`
      : "";
    actionsHtml = `${parkBtn}${relaysBtn}<button type="button" class="btn-xs btn-danger" onclick="cancelVmailAutoDeliver('${safeGuid}')">Stop</button>`;
  }

  const nextKey = `${headline}|${detail}|${pickupRelay}|${pickupQueued}|${primary?.vmail_guid || ""}|${primary?.state || ""}`;
  if (el.dataset.renderKey === nextKey) return;
  el.dataset.renderKey = nextKey;
  el.innerHTML = `
    <div class="ale-banner-main">
      <span class="vmail-auto-dot" aria-hidden="true"></span>
      <strong>${escHtml(headline)}</strong>
      <span>${escHtml(detail)}</span>
    </div>
    <div class="ale-banner-actions">${actionsHtml}</div>`;
  el.classList.remove("hidden");
}

async function toggleVmailAutoSetting(key, enabled) {
  try {
    await apiCall("/api/config", "PUT", { [key]: Boolean(enabled), reconnect: false });
    showToast(`${key === "vmail_auto_pickup_enabled" ? "Auto-Pickup (<SMP>)" : "Hands-Off Auto-Deliver"} ${enabled ? "enabled" : "disabled"}`);
    await refreshAll();
    if (activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
    }
  } catch (err) {
    showToast(`Failed updating VMail automation setting: ${err.message}`, "err");
  }
}

async function startVmailAutoDeliver(guid) {
  try {
    const res = await apiCall(`/api/vmail/auto-deliver/${encodeURIComponent(guid)}/start`, "POST", {});
    if (res?.status) {
      appState.vmail_auto = res.status;
      renderVmailAutoBanner(res.status);
    }
    showToast("Started hands-off VMail auto-delivery");
    if (activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
    }
  } catch (err) {
    showToast(`Failed to start Auto-Deliver: ${err.message}`, "err");
  }
}

async function parkVmailNow(guid, relayCallsign = "") {
  try {
    const res = await apiCall(`/api/vmail/auto-deliver/${encodeURIComponent(guid)}/park-now`, "POST", {
      relay_callsign: relayCallsign || "",
    });
    if (res?.status) {
      appState.vmail_auto = res.status;
      renderVmailAutoBanner(res.status);
    }
    showToast(relayCallsign ? `Parking VMail via ${relayCallsign}...` : "Running two-hop relay parking now...");
    if (activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
    }
  } catch (err) {
    showToast(`Park Now failed: ${err.message}`, "err");
  }
}

async function cancelVmailAutoDeliver(guid) {
  try {
    const res = await apiCall(`/api/vmail/auto-deliver/${encodeURIComponent(guid)}/cancel`, "POST");
    if (res?.status) {
      appState.vmail_auto = res.status;
      renderVmailAutoBanner(res.status);
    }
    showToast("Stopped VMail auto-delivery (message remains in Outbox)");
    if (activeModalId === "modal-vmail") {
      await renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
    }
  } catch (err) {
    showToast(`Failed to stop Auto-Deliver: ${err.message}`, "err");
  }
}

async function openVmailAndInspectRelays(targetCallsign, vmailGuid = "") {
  await openModal("modal-vmail");
  await renderVmailModal(document.getElementById("modal-body"), 3);
  await inspectVmailRelays(targetCallsign, vmailGuid);
}

async function inspectVmailRelays(targetCallsign, vmailGuid = "") {
  const panel = document.getElementById("vmail-relays-panel");
  if (!panel) return;
  panel.classList.remove("hidden");
  panel.innerHTML = `<div class="muted">Scoring two-hop &lt;S:V&gt; relays for <strong>${escHtml(targetCallsign)}</strong> (cqframe + Path Finder + PSKReporter + VOACAP)...</div>`;
  try {
    const data = await apiCall(`/api/vmail/relay-candidates/${encodeURIComponent(targetCallsign)}?refresh_psk=1`);
    const cands = data?.candidates || [];
    const locTxt = data?.target_locator ? ` · Grid ${escHtml(data.target_locator)}` : " · Grid unknown";
    const voaTxt = data?.voacap_used ? ` · VOACAP live (SSN ${Math.round(Number(data.solar_ssn || 0))})` : "";
    const candRows = cands
      .map((c) => {
        const hop1 = `${Number(c.my_snr) >= 0 ? "+" : ""}${c.my_snr} dB (${escHtml(c.my_age_label || "")}) · ${Number(c.distinct_utc_hours || 0)}/24h`;
        const hop2Bits = [];
        if (c.pf_snr !== null && c.pf_snr !== undefined) {
          hop2Bits.push(`<span class="badge badge-ok">RF PF ${c.pf_snr >= 0 ? "+" : ""}${c.pf_snr} dB</span>`);
        }
        if (c.psk_snr !== null && c.psk_snr !== undefined) {
          hop2Bits.push(`<span class="badge badge-info">PSK ${c.psk_snr >= 0 ? "+" : ""}${c.psk_snr} dB</span>`);
        }
        if (c.voacap_snr_db !== null && c.voacap_snr_db !== undefined) {
          const vCls = c.in_skip_zone ? "badge-danger" : "badge-secondary";
          const vLbl = c.in_skip_zone
            ? `Skip Zone (${Math.round(c.target_distance_km || 0)} km)`
            : `VOACAP ${c.voacap_mode || "hf"} ${c.voacap_snr_db >= 0 ? "+" : ""}${c.voacap_snr_db} dB`;
          hop2Bits.push(`<span class="badge ${vCls}">${escHtml(vLbl)}</span>`);
        }
        const hop2Html = hop2Bits.length ? hop2Bits.join(" ") : `<span class="muted">No direct hop-2 intel</span>`;
        const parkBtn = vmailGuid
          ? `<button type="button" class="btn-xs btn-primary" onclick="parkVmailNow('${escHtml(vmailGuid)}', '${escHtml(c.callsign)}')">Park Here</button>`
          : `<button type="button" class="btn-xs btn-accent" onclick="applyRelayToComposer('${escHtml(c.callsign)}')">Use Relay</button>`;
        return `<tr>
          <td><strong>${escHtml(c.callsign)}</strong>${c.verified_two_hop ? ' <span class="badge badge-ok" title="Verified two-hop relay (heard target via RF PF or PSKReporter)">2-Hop</span>' : ""}</td>
          <td>${escHtml(c.band)}</td>
          <td><strong>${Number(c.total_score || 0).toFixed(1)}</strong></td>
          <td>${hop1}</td>
          <td>${hop2Html}</td>
          <td>${parkBtn}</td>
        </tr>`;
      })
      .join("");
    panel.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
        <h4 id="vmail-relays-heading" style="margin:0;">RECOMMENDED TWO-HOP &lt;S:V&gt; RELAYS FOR ${escHtml(targetCallsign)}${locTxt}${voaTxt}</h4>
        <button type="button" class="btn-xs btn-secondary" onclick="document.getElementById('vmail-relays-panel').classList.add('hidden')">Close</button>
      </div>
      <div tabindex="0" role="region" aria-labelledby="vmail-relays-heading" class="table-wrapper">
        <table class="modal-table">
          <thead><tr><th scope="col">Relay</th><th scope="col">Band</th><th scope="col">Score</th><th scope="col">Hop 1 (Your RX &amp; Uptime)</th><th scope="col">Hop 2 (Path to Target)</th><th scope="col">Action</th></tr></thead>
          <tbody>${candRows || `<tr><td colspan="6" class="muted">No eligible &lt;S:V&gt; relays heard on Allowed Bands yet.</td></tr>`}</tbody>
        </table>
      </div>`;
  } catch (err) {
    panel.innerHTML = `<div class="muted" style="color:var(--danger);">Failed scoring relays: ${escHtml(err.message || "Unknown error")}</div>`;
  }
}

function applyRelayToComposer(relayCall) {
  const viaEl = document.getElementById("vm-via");
  if (viaEl) {
    viaEl.value = String(relayCall || "").toUpperCase();
    viaEl.focus();
  }
  showToast(`Selected ${relayCall} as Via Relay`);
}

// ============================================================================
// 5. FILE TRANSFER MODAL (`modal-files`)
// ============================================================================
async function renderFilesModal(body) {
  const gal = await apiCall("/api/files/gallery");
  const rows = (gal.history || [])
    .map(
      (f) => `<tr>
        <td>${escHtml(f.direction || "TX/RX")}</td>
        <td><strong>${escHtml(f.filename)}</strong></td>
        <td>${f.size || 0} B</td>
        <td>${escHtml(f.status || "OK")}</td>
        <td>${f.direction === "RX" ? `<a href="/api/files/download/${encodeURIComponent(f.filename)}" target="_blank" style="color:var(--accent);">Download</a>` : "-"}</td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <h4>SEND FILE OVER VARA DATA STREAM (&lt;SFS&gt; / &lt;SFB&gt;)</h4>
      <div class="form-grid">
        <div class="form-group">
          <label>Select File</label>
          <input id="file-upload-input" type="file" onclick="apiCall('/api/files/selecting', 'POST')" />
        </div>
        <div class="form-group">
          <label>Byte Offset (Resume Transfer)</label>
          <input id="file-offset-input" type="number" value="0" min="0" />
        </div>
      </div>
      <label class="checkbox-row"><input id="file-inline-img" type="checkbox" /> Send as Inline Chat Image</label>
      <div class="modal-footer">
        <button class="btn-danger" onclick="abortFileTransfer()">Abort Active Transfer (&lt;SFA&gt;)</button>
        <button class="btn-primary" onclick="submitFileSend()">Start File Transfer</button>
      </div>
    </div>
    <div class="section-box">
      <h4>FILE TRANSFER HISTORY &amp; RECEIVED FILES</h4>
      <table class="modal-table">
        <thead><tr><th>Direction</th><th>Filename</th><th>Size</th><th>Status</th><th>Download</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="5" class="muted">No file transfers in this session yet.</td></tr>`}</tbody>
      </table>
    </div>
  `;
}

async function submitFileSend() {
  const inp = document.getElementById("file-upload-input");
  if (!inp.files || !inp.files[0]) return showToast("Please select a file first", "err");
  const file = inp.files[0];
  const content_base64 = await readFileAsBase64(file);
  const offset = parseInt(document.getElementById("file-offset-input").value, 10) || 0;
  const is_inline_image = document.getElementById("file-inline-img").checked;
  try {
    const res = await apiCall("/api/files/send", "POST", { filename: file.name, content_base64, offset, is_inline_image });
    showToast(`Offered ${res.filename} (${res.size} B) via ${res.wire_header}`);
    await renderFilesModal(document.getElementById("modal-body"));
  } catch (err) {
    showToast(err.message || "Failed to start file transfer", "err");
  }
}

async function abortFileTransfer() {
  await apiCall("/api/files/abort", "POST");
  showToast("Aborted file transfer (<SFA>)", "err");
  await renderFilesModal(document.getElementById("modal-body"));
}

// ============================================================================
// 6. IMAGE SHRINKER MODAL (`modal-shrinker`)
// ============================================================================
function renderShrinkerModal(body) {
  shrunkPreviewCache = null;
  body.innerHTML = `
    <div class="section-box">
      <h4>COMPRESS IMAGE FOR HF TRANSMISSION</h4>
      <div class="form-grid">
        <div class="form-group">
          <label>Select Image</label>
          <input id="shrink-file" type="file" accept="image/*" />
        </div>
        <div class="form-group">
          <label>Max Width (px)</label>
          <input id="shrink-w" type="number" value="320" />
        </div>
        <div class="form-group">
          <label>Max Height (px)</label>
          <input id="shrink-h" type="number" value="240" />
        </div>
        <div class="form-group">
          <label>Quality (10 – 95%)</label>
          <input id="shrink-q" type="number" value="45" min="10" max="95" />
        </div>
      </div>
      <div class="modal-footer">
        <button class="btn-sm btn-accent" onclick="previewShrunkImage()">Preview Size &amp; TX Duration</button>
        <button class="btn-primary" onclick="sendShrunkImageNow()">Send Shrunk Image</button>
      </div>
    </div>
    <div id="shrink-preview-box" class="section-box hidden"></div>
  `;
}

async function previewShrunkImage() {
  const inp = document.getElementById("shrink-file");
  if (!inp.files || !inp.files[0]) return showToast("Select an image file first", "err");
  const file = inp.files[0];
  const max_width = parseInt(document.getElementById("shrink-w").value, 10) || 320;
  const max_height = parseInt(document.getElementById("shrink-h").value, 10) || 240;
  const quality = parseInt(document.getElementById("shrink-q").value, 10) || 45;
  const box = document.getElementById("shrink-preview-box");

  try {
    const shrunk = await resizeImageFileToJpeg(file, max_width, max_height, quality / 100);
    const origSize = file.size || 0;
    const shrunkSize = shrunk.sizeBytes;
    const redPct = origSize > 0 ? Math.round(((origSize - shrunkSize) / origSize) * 1000) / 10 : 0;
    const estSec = estimateHfTxSeconds(shrunkSize, appState.modem?.bitrate_bps || 365);
    shrunkPreviewCache = {
      mode: "canvas_jpeg",
      filename: shrunk.filename,
      content_base64: shrunk.base64,
      sizeBytes: shrunkSize,
      is_inline_image: true,
    };
    box.innerHTML = `
      <h4>COMPRESSION ESTIMATE (${shrunk.width}×${shrunk.height} JPEG)</h4>
      <img src="${shrunk.dataUrl}" alt="Shrunk preview" class="chat-img-thumb" width="${shrunk.width}" height="${shrunk.height}" />
      <p>Original: <strong>${origSize.toLocaleString()} B</strong> &rarr; Shrunk JPEG: <strong>${shrunkSize.toLocaleString()} B</strong> (${redPct}% smaller)</p>
      <p>Estimated TX Time at Current Speed: <strong>${formatDurationCompact(estSec)}</strong></p>
    `;
    box.classList.remove("hidden");
    return;
  } catch (_canvasErr) {
    // Non-decodable binary fixture fallback (e.g., offline synthetic tests)
  }

  const content_base64 = await readFileAsBase64(file);
  const res = await apiCall("/api/images/preview-shrink", "POST", { filename: file.name, content_base64, max_width, max_height, quality });
  shrunkPreviewCache = { mode: "server_fallback", filename: file.name, content_base64, max_width, max_height, quality };
  const origSize = res.original_size ?? res.original_size_bytes ?? 0;
  const shrunkSize = res.shrunk_size ?? res.shrunk_size_bytes ?? 0;
  const redPct = res.reduction_pct ?? (origSize > 0 ? Math.round(((origSize - shrunkSize) / origSize) * 1000) / 10 : 0);
  box.innerHTML = `
    <h4>COMPRESSION ESTIMATE</h4>
    <p>Original: <strong>${origSize} B</strong> &rarr; Shrunk: <strong>${shrunkSize} B</strong> (${redPct}% smaller)</p>
    <p>Estimated TX Time at Current Speed: <strong>${res.estimated_tx_seconds} seconds</strong></p>
  `;
  box.classList.remove("hidden");
}

async function sendShrunkImageNow() {
  if (!shrunkPreviewCache) await previewShrunkImage();
  if (!shrunkPreviewCache) return;
  try {
    let res;
    if (shrunkPreviewCache.mode === "canvas_jpeg") {
      res = await apiCall("/api/files/send", "POST", {
        filename: shrunkPreviewCache.filename,
        content_base64: shrunkPreviewCache.content_base64,
        offset: 0,
        is_inline_image: true,
      });
    } else {
      res = await apiCall("/api/images/send-shrunk", "POST", shrunkPreviewCache);
    }
    showToast(`Queued shrunk image ${res.filename} (${res.size} B) — waiting for partner <SFRD>`);
    closeAllModals();
  } catch (err) {
    showToast(err.message || "Failed to send shrunk image", "err");
  }
}

// ============================================================================
// 7. BBS MODAL (`modal-bbs`) — WITH WEB UPLOAD, DOWNLOAD & DELETE
// ============================================================================
async function renderBbsModal(body) {
  const bbs = await apiCall("/api/bbs/local");
  const enabled = Boolean(bbs.bbs_enabled ?? appState.station?.bbs_enabled ?? true);
  const localFiles = bbs.local_files || [];
  const totalBytes = localFiles.reduce((acc, f) => acc + (Number(f.size) || 0), 0);

  const localRows = localFiles
    .map((f) => {
      const sz = Number(f.size) || 0;
      const txSec = f.estimated_tx_sec_365bps ?? Math.round(((sz * 8) / 365) * 10) / 10;
      const warnBadge = sz > 50000 ? ` <span class="badge badge-warn" title="Large file for HF VARA speeds">&gt;50KB</span>` : "";
      return `<tr>
        <td><strong>${escHtml(f.filename)}</strong>${warnBadge}</td>
        <td>${sz.toLocaleString()} B</td>
        <td class="muted">~${txSec}s @365bps</td>
        <td class="muted">${escHtml(f.modified || "")}</td>
        <td style="white-space:nowrap;">
          <a href="/api/bbs/local/download/${encodeURIComponent(f.filename)}" target="_blank" class="btn-xs btn-accent" style="text-decoration:none;display:inline-block;" title="Download local BBS file">DL</a>
          <button class="btn-xs btn-danger" onclick="deleteLocalBbsFile('${escHtml(f.filename)}')" title="Delete file from local BBS folder">Del</button>
        </td>
      </tr>`;
    })
    .join("");

  const remoteRows = (bbs.remote_catalog || [])
    .map(
      (f) => `<tr>
        <td><strong>${escHtml(f.filename)}</strong></td>
        <td>${f.size} B</td>
        <td><button class="btn-xs btn-primary" onclick="downloadRemoteBbsFile('${escHtml(f.filename)}')">Download (&lt;BG&gt;)</button></td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="form-grid-2">
      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <h4 style="border:none;padding:0;">LOCAL STATION BBS (${localFiles.length} files · ${totalBytes.toLocaleString()} B)</h4>
          <button class="btn-xs ${enabled ? "btn-primary" : "btn-warn"}" onclick="toggleBbsEnabled(${!enabled})" title="Toggle whether connected RF stations can browse (&lt;BLR&gt;) and download (&lt;BG:&gt;) these files">BBS: ${enabled ? "ENABLED" : "DISABLED"}</button>
        </div>
        <div id="bbs-dropzone" class="bbs-dropzone" ondragover="handleBbsDragOver(event)" ondragleave="handleBbsDragLeave(event)" ondrop="handleBbsDrop(event)">
          <div class="muted">Drop files here or select files to host in your station BBS folder (<code>${escHtml(bbs.bbs_dir || "/data/bbs")}</code>, max 5 MB per file):</div>
          <div class="btn-row">
            <input id="bbs-upload-input" type="file" multiple style="flex:2;" title="Choose one or more files to upload to your station BBS folder" />
            <button id="btn-bbs-upload" class="btn-primary" onclick="uploadSelectedBbsFiles()" title="Upload selected files into local BBS folder">Upload to BBS</button>
          </div>
        </div>
        <table class="modal-table">
          <thead><tr><th>Filename</th><th>Size</th><th>Est. HF TX</th><th>Modified</th><th>Action</th></tr></thead>
          <tbody>${localRows || `<tr><td colspan="5" class="muted">No local files hosted in BBS yet — upload a file above.</td></tr>`}</tbody>
        </table>
      </div>
      <div class="section-box">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <h4 style="border:none;padding:0;">REMOTE PARTNER BBS CATALOG</h4>
          <button class="btn-xs btn-accent" onclick="queryRemoteBbs()" title="Send &lt;BLR&gt; to request the connected partner's BBS file listing">Query Remote BBS (&lt;BLR&gt;)</button>
        </div>
        <table class="modal-table">
          <thead><tr><th>Filename</th><th>Size</th><th>Action</th></tr></thead>
          <tbody>${remoteRows || `<tr><td colspan="3" class="muted">Click "Query Remote BBS" while connected.</td></tr>`}</tbody>
        </table>
      </div>
    </div>
  `;
}

function handleBbsDragOver(ev) {
  ev.preventDefault();
  document.getElementById("bbs-dropzone")?.classList.add("dragover");
}

function handleBbsDragLeave(ev) {
  ev.preventDefault();
  document.getElementById("bbs-dropzone")?.classList.remove("dragover");
}

async function handleBbsDrop(ev) {
  ev.preventDefault();
  document.getElementById("bbs-dropzone")?.classList.remove("dragover");
  const files = ev.dataTransfer?.files;
  if (files && files.length) {
    await uploadBbsFileList(files);
  }
}

async function uploadSelectedBbsFiles() {
  const inp = document.getElementById("bbs-upload-input");
  if (!inp?.files || !inp.files.length) {
    showToast("Select one or more files to upload to BBS", "err");
    return;
  }
  await uploadBbsFileList(inp.files);
}

async function uploadBbsFileList(fileList) {
  let okCount = 0;
  for (const file of Array.from(fileList)) {
    try {
      const rawB64 = await readFileAsBase64(file);
      const content_base64 = String(rawB64 || "").replace(/^data:[^;]+;base64,/, "");
      await apiCall("/api/bbs/local/upload", "POST", {
        filename: file.name,
        content_base64,
        overwrite: true,
      });
      okCount++;
    } catch (err) {
      showToast(`Failed to upload ${file.name}: ${err.message}`, "err");
    }
  }
  if (okCount > 0) {
    showToast(`Uploaded ${okCount} file${okCount === 1 ? "" : "s"} to Station BBS`);
    await renderBbsModal(document.getElementById("modal-body"));
  }
}

async function deleteLocalBbsFile(filename) {
  try {
    await apiCall(`/api/bbs/local/${encodeURIComponent(filename)}`, "DELETE");
    showToast(`Removed ${filename} from Station BBS`);
    await renderBbsModal(document.getElementById("modal-body"));
  } catch (err) {
    showToast(`Delete failed: ${err.message}`, "err");
  }
}

async function toggleBbsEnabled(nextVal) {
  await apiCall("/api/config", "PUT", { bbs_enabled: Boolean(nextVal) });
  showToast(`Station BBS ${nextVal ? "ENABLED" : "DISABLED"}`);
  await refreshAll();
  await renderBbsModal(document.getElementById("modal-body"));
}

async function queryRemoteBbs() {
  try {
    await apiCall("/api/bbs/remote-list", "POST");
    showToast("Requested remote BBS catalog (<BLR>)");
  } catch (err) {
    showToast(err.message || "Failed to query remote BBS", "err");
  }
}

async function downloadRemoteBbsFile(filename) {
  try {
    await apiCall("/api/bbs/remote-get", "POST", { filename });
    showToast(`Requested BBS file ${filename} (<BG:${filename}>)`);
  } catch (err) {
    showToast(err.message || "Failed to request BBS file", "err");
  }
}

// ============================================================================
// 8. REMOTE INQUIRE / PEEKING MODAL (`modal-inquire`)
// ============================================================================
function renderInquireModal(body) {
  body.innerHTML = `
    <div class="section-box">
      <h4>P2P REMOTE STATION INQUIRIES &amp; PEEKING COMMANDS</h4>
      <div class="tool-grid">
        <button onclick="sendInquiry('snr')">Request Signal Report (&lt;SR&gt;)</button>
        <button onclick="sendInquiry('verbose_snr_start')">Start Verbose SNR (&lt;VSI&gt;)</button>
        <button onclick="sendInquiry('verbose_snr_stop')">Stop Verbose SNR (&lt;VSS&gt;)</button>
        <button onclick="sendInquiry('info')">Request Station Info (&lt;INFO&gt;)</button>
        <button onclick="sendInquiry('locator')">Request Grid Locator (&lt;LOCR&gt;)</button>
        <button onclick="sendInquiry('gps')">Request GPS Coordinates (&lt;GPSR&gt;)</button>
        <button onclick="sendInquiry('version')">Request Client/Modem Version (&lt;VER&gt;)</button>
        <button onclick="sendInquiry('peek_lh_all')">Peek All Last Heard (&lt;LHR&gt;)</button>
        <button onclick="sendInquiry('peek_schedule')">Peek Frequency Schedule (&lt;FSR&gt;)</button>
        <button onclick="sendInquiry('peek_vmail')">Peek Parked VMail (&lt;VRP&gt;)</button>
        <button onclick="sendInquiry('peek_emcomm_conns')">Peek EmComm Connections (&lt;LCR&gt;)</button>
        <button onclick="sendInquiry('email_gw_addr')">Request Email Gateway Addr (&lt;EGA&gt;)</button>
      </div>
    </div>
    <div class="section-box">
      <h4>PEEK SPECIFIC CALLSIGN IN PARTNER'S LAST HEARD LOG (&lt;LHC:CALL&gt;)</h4>
      <div class="btn-row">
        <input id="inq-target-call" type="text" placeholder="Enter Callsign (e.g. K1ABC)" />
        <button class="btn-primary" onclick="sendSpecificCallPeek()">Peek Callsign (&lt;LHC&gt;)</button>
      </div>
    </div>
  `;
}

async function sendInquiry(inquiryType) {
  try {
    const res = await apiCall("/api/inquire/send", "POST", { inquiry_type: inquiryType });
    showToast(`Queued inquiry ${res.wire_tag}`);
    await refreshAll();
    closeAllModals();
  } catch (err) {
    showToast(err.message || "Failed to send inquiry", "err");
  }
}

async function sendSpecificCallPeek() {
  const target_callsign = document.getElementById("inq-target-call").value.trim();
  if (!target_callsign) return showToast("Enter a callsign to peek", "err");
  try {
    const res = await apiCall("/api/inquire/send", "POST", { inquiry_type: "peek_lh_call", target_callsign });
    showToast(`Queued ${res.wire_tag}`);
    await refreshAll();
    closeAllModals();
  } catch (err) {
    showToast(err.message || "Failed to send callsign peek", "err");
  }
}

// ============================================================================
// 9. ALERT CENTER MODAL (`modal-alerts`)
// ============================================================================
async function renderAlertsModal(body) {
  const [cfg, alerts] = await Promise.all([apiCall("/api/config"), apiCall("/api/alerts?archived=0")]);
  const rows = (alerts || [])
    .map(
      (a) => `<tr>
        <td>${renderUtcTimeEl(a.creation_time, { includeSeconds: true })}</td>
        <td><span class="badge badge-warn">${escHtml(a.matched_tag)}</span></td>
        <td><strong>${escHtml(a.from_callsign)}</strong> &rarr; ${escHtml(a.to_callsign)}</td>
        <td>${escHtml(a.band)} (${a.snr} dB)</td>
        <td>${escHtml(a.message)}</td>
        <td><button class="btn-xs" onclick="archiveAlertItem('${escHtml(a.guid)}')">Archive</button></td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <h4>WATCHED @TAGS &amp; CALLSIGNS (COMMA-SEPARATED)</h4>
      <div class="btn-row">
        <input id="alert-tags-input" type="text" value="${escHtml((cfg.alert_tags || []).join(", "))}" style="flex:2;" />
        <button class="btn-primary" onclick="saveAlertTags()">Save Alert Tags</button>
      </div>
    </div>
    <div class="section-box">
      <h4>ACTIVE TRIGGERED ALERTS (${alerts.length})</h4>
      <table class="modal-table">
        <thead><tr><th>Time</th><th>Tag</th><th>Stations</th><th>Band / SNR</th><th>Message</th><th>Action</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="6" class="muted">No active unarchived alerts.</td></tr>`}</tbody>
      </table>
    </div>
  `;
}

async function saveAlertTags() {
  const raw = document.getElementById("alert-tags-input").value;
  const alert_tags = raw.split(",").map((s) => s.trim()).filter(Boolean);
  await apiCall("/api/config", "PUT", { alert_tags });
  showToast("Updated watched Alert Tags");
  await renderAlertsModal(document.getElementById("modal-body"));
}

async function archiveAlertItem(guid) {
  await apiCall(`/api/alerts/${guid}/archive`, "POST");
  showToast("Alert archived");
  await renderAlertsModal(document.getElementById("modal-body"));
}

// ============================================================================
// 10. 5-TAB CALLSIGN HISTORY DOSSIER (`modal-history`)
// ============================================================================
async function renderHistoryModal(body, callsign) {
  const cleanCall = (callsign || "W1AW").toUpperCase().trim();
  const d = await apiCall(`/api/history/${encodeURIComponent(cleanCall)}`);
  const c = d.contact || {};

  const qsoRows = (d.qsos || [])
    .map(
      (q) => `<tr>
        <td>${renderUtcTimeEl(q.starttime, { includeSeconds: false })}</td>
        <td>${escHtml(q.band)} (${((q.frequency || 0) / 1e6).toFixed(4)} MHz)</td>
        <td>Sent: ${escHtml(q.snr_sent)} / Rcvd: ${escHtml(q.snr_received)}</td>
        <td>${escHtml(q.name || "")} ${escHtml(q.qth || "")}</td>
      </tr>`
    )
    .join("");

  const cqRows = (d.cqframes || [])
    .map(
      (f) => `<tr>
        <td>${renderUtcTimeEl(f.cqframe_time, { includeSeconds: false })}</td>
        <td>${f.cqframe_type_id === 1 ? "BEACON" : "CQ"}</td>
        <td>${escHtml(f.band)}</td>
        <td>${f.snr} dB</td>
        <td>${escHtml(f.locator || "")}</td>
      </tr>`
    )
    .join("");

  const bcastRows = (d.broadcasts || [])
    .map(
      (b) => `<tr>
        <td>${renderUtcTimeEl(b.broadcast_time, { includeSeconds: false })}</td>
        <td>${escHtml(b.from_callsign)} &rarr; ${escHtml(b.to_callsign)}</td>
        <td>${escHtml(b.broadcast_message)}</td>
      </tr>`
    )
    .join("");

  const chatRows = (d.chats || [])
    .map(
      (m) => `<tr>
        <td>${renderUtcTimeEl(m.creation_time, { includeSeconds: true })}</td>
        <td><strong>${escHtml(m.callsign)}</strong></td>
        <td>${escHtml(m.entry)}</td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="btn-row">
      <input id="hist-search-call" type="text" value="${escHtml(cleanCall)}" placeholder="Callsign..." />
      <button class="btn-primary" onclick="renderHistoryModal(document.getElementById('modal-body'), document.getElementById('hist-search-call').value)">Lookup Callsign</button>
    </div>

    <div class="tab-bar">
      <button class="tab-btn active" data-tabgroup="hist" data-tabtarget="hist-tab-summary" onclick="switchModalTab('hist', 'hist-tab-summary')">1. Summary &amp; Contact (${escHtml(cleanCall)})</button>
      <button class="tab-btn" data-tabgroup="hist" data-tabtarget="hist-tab-qsos" onclick="switchModalTab('hist', 'hist-tab-qsos')">2. QSOs (${(d.qsos || []).length})</button>
      <button class="tab-btn" data-tabgroup="hist" data-tabtarget="hist-tab-cqs" onclick="switchModalTab('hist', 'hist-tab-cqs')">3. CQs &amp; Beacons (${(d.cqframes || []).length})</button>
      <button class="tab-btn" data-tabgroup="hist" data-tabtarget="hist-tab-bcasts" onclick="switchModalTab('hist', 'hist-tab-bcasts')">4. Broadcasts (${(d.broadcasts || []).length})</button>
      <button class="tab-btn" data-tabgroup="hist" data-tabtarget="hist-tab-chats" onclick="switchModalTab('hist', 'hist-tab-chats')">5. Chat Transcript (${(d.chats || []).length})</button>
    </div>

    <div id="hist-tab-summary" class="tab-pane active" data-panegroup="hist">
      <div class="section-box">
        <h4>CONTACT RECORD &amp; OPERATOR NOTES FOR ${escHtml(cleanCall)}</h4>
        <div class="form-grid">
          <div class="form-group"><label>Name</label><input id="contact-name" type="text" value="${escHtml(c.name)}" /></div>
          <div class="form-group"><label>QTH</label><input id="contact-qth" type="text" value="${escHtml(c.qth)}" /></div>
          <div class="form-group"><label>Grid Locator</label><input id="contact-locator" type="text" value="${escHtml(c.locator)}" /></div>
          <div class="form-group"><label>Rig</label><input id="contact-rig" type="text" value="${escHtml(c.rig)}" /></div>
          <div class="form-group"><label>Power</label><input id="contact-power" type="text" value="${escHtml(c.power)}" /></div>
          <div class="form-group"><label>Antenna</label><input id="contact-antenna" type="text" value="${escHtml(c.antenna)}" /></div>
          <div class="form-group full-width"><label>Operator Notes</label><input id="contact-notes" type="text" value="${escHtml(c.notes)}" /></div>
        </div>
        <div class="form-grid">
          <label class="checkbox-row"><input id="contact-fav" type="checkbox" ${c.favorite ? "checked" : ""} /> Favorite Station</label>
          <label class="checkbox-row"><input id="contact-block" type="checkbox" ${c.is_blocked ? "checked" : ""} /> Block Callsign (Auto-Disconnect Incoming)</label>
        </div>
        <div class="modal-footer">
          <button class="btn-primary" onclick="saveContactRecord('${escHtml(cleanCall)}')">Save Contact Record</button>
        </div>
      </div>
    </div>

    <div id="hist-tab-qsos" class="tab-pane" data-panegroup="hist">
      <table class="modal-table">
        <thead><tr><th>Date/Time</th><th>Band / Freq</th><th>SNR</th><th>Partner Info</th></tr></thead>
        <tbody>${qsoRows || `<tr><td colspan="4" class="muted">No QSOs logged with ${escHtml(cleanCall)}.</td></tr>`}</tbody>
      </table>
    </div>

    <div id="hist-tab-cqs" class="tab-pane" data-panegroup="hist">
      <table class="modal-table">
        <thead><tr><th>Date/Time</th><th>Type</th><th>Band</th><th>SNR</th><th>Grid</th></tr></thead>
        <tbody>${cqRows || `<tr><td colspan="5" class="muted">No CQs or Beacons heard from ${escHtml(cleanCall)}.</td></tr>`}</tbody>
      </table>
    </div>

    <div id="hist-tab-bcasts" class="tab-pane" data-panegroup="hist">
      <table class="modal-table">
        <thead><tr><th>Date/Time</th><th>Direction</th><th>Message</th></tr></thead>
        <tbody>${bcastRows || `<tr><td colspan="3" class="muted">No Broadcasts involving ${escHtml(cleanCall)}.</td></tr>`}</tbody>
      </table>
    </div>

    <div id="hist-tab-chats" class="tab-pane" data-panegroup="hist">
      <table class="modal-table">
        <thead><tr><th>Date/Time</th><th>Callsign</th><th>Message</th></tr></thead>
        <tbody>${chatRows || `<tr><td colspan="3" class="muted">No chat lines recorded for ${escHtml(cleanCall)}.</td></tr>`}</tbody>
      </table>
    </div>
  `;
}

async function saveContactRecord(callsign) {
  const payload = {
    name: document.getElementById("contact-name").value.trim(),
    qth: document.getElementById("contact-qth").value.trim(),
    locator: document.getElementById("contact-locator").value.trim(),
    rig: document.getElementById("contact-rig").value.trim(),
    power: document.getElementById("contact-power").value.trim(),
    antenna: document.getElementById("contact-antenna").value.trim(),
    notes: document.getElementById("contact-notes").value.trim(),
    favorite: document.getElementById("contact-fav").checked ? 1 : 0,
    is_blocked: document.getElementById("contact-block").checked ? 1 : 0,
  };
  await apiCall(`/api/contact/${encodeURIComponent(callsign)}`, "PUT", payload);
  showToast(`Saved Contact Record for ${callsign}`);
}

// ============================================================================
// 11. PROPAGATION PATH ANALYZER & LIVE RF PATH FINDER (`modal-path`)
// ============================================================================
function buildPathFinderRowsHtml(results) {
  const list = results || [];
  if (!list.length) {
    return `<tr><td colspan="6" class="muted">No Path Finder or PSKReporter hearing reports stored yet.</td></tr>`;
  }
  const srcBadges = {
    rf_pathfinder: ["RF PF", "badge-ok"],
    rf_pathfinder_passive: ["Passive PF", "badge-info"],
    psk_varac: ["PSK VARAC", "badge-info"],
    psk_other: ["PSK", "badge-secondary"],
  };
  return list
    .map((r) => {
      const src = String(r.source || "rf_pathfinder").toLowerCase();
      const [srcLbl, srcCls] = srcBadges[src] || [src.toUpperCase(), ""];
      const whenTxt = String(r.observed_time || r.last_seen || "").slice(0, 19);
      const snrNum = Number(r.snr || 0);
      return `<tr>
        <td><strong>${escHtml(r.target_callsign)}</strong></td>
        <td><strong>${escHtml(r.relay_callsign)}</strong>${r.direct ? ' <span class="badge badge-ok">DIRECT</span>' : ""}</td>
        <td><span class="badge ${srcCls}">${escHtml(srcLbl)}</span></td>
        <td>${snrNum >= 0 ? "+" : ""}${snrNum} dB</td>
        <td>${escHtml(r.band)}</td>
        <td>${escHtml(whenTxt)}</td>
      </tr>`;
    })
    .join("");
}

async function refreshPathFinderTable() {
  const tbody = document.getElementById("pathfinder-reports-tbody");
  if (!tbody) return;
  try {
    const target = (document.getElementById("pf-target")?.value || "").trim().toUpperCase();
    const qs = target ? `?target=${encodeURIComponent(target)}&limit=100` : "?limit=100";
    const hist = await apiCall(`/api/vmail/pathfinder/history${qs}`);
    tbody.innerHTML = buildPathFinderRowsHtml(hist?.reports || []);
  } catch {
    // Keep current rows on transient poll error
  }
}

async function runPathFinder() {
  const inputEl = document.getElementById("pf-target");
  const target_callsign = (inputEl?.value || "").trim().toUpperCase();
  if (!target_callsign) {
    inputEl?.focus();
    return showToast("Enter a target callsign for Path Finder", "err");
  }
  try {
    await apiCall("/api/vmail/pathfinder", "POST", { target_callsign });
    showToast(`Transmitted Path Finder (<PF>) query for ${target_callsign}`);
    await refreshPathFinderTable();
  } catch (err) {
    showToast(`Path Finder query failed: ${err.message || "Unknown error"}`, "err");
  }
}

async function renderPathModal(body, callsign = "", band = "", locator_prefix = "") {
  const q = new URLSearchParams({ callsign, band, locator_prefix }).toString();
  const pfQ = callsign ? `?target=${encodeURIComponent(callsign.trim().toUpperCase())}&limit=100` : "?limit=100";
  const [matrix, pfHist] = await Promise.all([
    apiCall(`/api/analytics/path-analyzer?${q}`),
    apiCall(`/api/vmail/pathfinder/history${pfQ}`),
  ]);

  const pfRows = buildPathFinderRowsHtml(pfHist?.reports || []);

  const rows = (matrix || [])
    .map((h) => {
      const hourLbl = h.utc_hour || `${String(h.hour_utc ?? 0).padStart(2, "0")}:00`;
      const summary =
        h.frame_count > 0
          ? `<span class="badge badge-info" style="margin-right:4px;">Frames: ${h.frame_count}</span>` +
            `<span class="badge badge-info" style="margin-right:4px;">Callsigns: ${h.callsign_count}</span>` +
            `<span class="badge badge-ok" style="margin-right:4px;">Avg SNR: ${h.avg_snr} dB (Max ${h.max_snr} dB)</span>`
          : `<span class="muted">No openings recorded</span>`;
      return `<tr>
        <td><strong>${escHtml(hourLbl)} UTC</strong></td>
        <td>${summary}</td>
      </tr>`;
    })
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <h4 id="pathfinder-heading">LIVE RF PATH FINDER (^TARGET / &lt;PFR&gt;)</h4>
      <div class="btn-row" style="margin-bottom:8px;">
        <label for="pf-target" class="visually-hidden">Path Finder Target Callsign</label>
        <input id="pf-target" name="pf_target" type="text" placeholder="Target Callsign (e.g. KL7QR)" value="${escHtml(callsign)}" autocorrect="off" autocapitalize="characters" spellcheck="false" style="max-width:240px;" />
        <button type="button" class="btn-primary" onclick="runPathFinder()">Broadcast Path Finder (&lt;PF&gt;)</button>
        <button type="button" class="btn-sm" onclick="refreshPathFinderTable()">↻ Refresh</button>
      </div>
      <div tabindex="0" role="region" aria-labelledby="pathfinder-heading" class="table-wrapper">
        <table class="modal-table">
          <thead><tr><th scope="col">Target</th><th scope="col">Heard By</th><th scope="col">Source</th><th scope="col">SNR</th><th scope="col">Band</th><th scope="col">Observed (UTC)</th></tr></thead>
          <tbody id="pathfinder-reports-tbody">${pfRows}</tbody>
        </table>
      </div>
    </div>
    <div class="section-box">
      <h4>FILTER 24-HOUR UTC PROPAGATION MATRIX</h4>
      <div class="form-grid">
        <div class="form-group"><label for="pa-call">Callsign Filter</label><input id="pa-call" type="text" value="${escHtml(callsign)}" placeholder="Optional Callsign" /></div>
        <div class="form-group"><label for="pa-band">Band Filter</label><input id="pa-band" type="text" value="${escHtml(band)}" placeholder="e.g. 20m" /></div>
        <div class="form-group"><label for="pa-grid">Grid Prefix (4-char)</label><input id="pa-grid" type="text" value="${escHtml(locator_prefix)}" placeholder="e.g. FN31" /></div>
      </div>
      <div class="modal-footer">
        <button type="button" class="btn-primary" onclick="renderPathModal(document.getElementById('modal-body'), document.getElementById('pa-call').value, document.getElementById('pa-band').value, document.getElementById('pa-grid').value)">Run Path Analysis</button>
      </div>
    </div>
    <div class="section-box">
      <h4 id="path-heatmap-heading">24-HOUR UTC BAND OPENING HEATMAP</h4>
      <div tabindex="0" role="region" aria-labelledby="path-heatmap-heading" class="table-wrapper">
        <table class="modal-table">
          <thead><tr><th scope="col" style="width:130px;">UTC Hour</th><th scope="col">Heard Bands, Decode Count &amp; Mean SNR</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>
  `;
}

// ============================================================================
// 12. INTERACTIVE LEAFLET STATION & PROPAGATION MAP (`modal-map`)
// ============================================================================
async function renderMapModal(body, band = "") {
  const data = await apiCall(`/api/map/data?band=${encodeURIComponent(band)}`);
  const prefs = window.XaracMap ? window.XaracMap.getPrefs() : { basemapLabel: "Dark + Labels", showGrid: true, showGreyline: true, showAllPaths: false, showRf: true, showQso: true, showPsk: true };
  const allRows = [...(data.stations || []), ...(data.psk_spots || [])];
  const bands = ["", "160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "2m"];
  const bandOpts = bands
    .map((b) => `<option value="${b}" ${b === band ? "selected" : ""}>${b ? b : "All Bands"}</option>`)
    .join("");

  const tableRows = allRows
    .map(
      (s) => `<tr>
        <td><strong style="cursor:pointer;color:var(--accent);" onclick="openHistoryForCall('${escHtml(s.callsign)}')">${escHtml(s.callsign)}</strong></td>
        <td><span class="badge ${s.source === "PSK" ? "badge-info" : s.source === "QSO" ? "badge-ok" : ""}">${escHtml(s.source || s.type)}</span></td>
        <td>${escHtml(s.locator)}</td>
        <td>${escHtml(s.band)}</td>
        <td>${Number(s.snr) >= 0 ? "+" : ""}${s.snr} dB</td>
        <td>${s.distance_km} km (${s.distance_miles || 0} mi)</td>
        <td>${s.bearing_deg}&deg;</td>
        <td style="white-space:nowrap;">
          <button class="btn-xs btn-primary" onclick="mapQuickConnect('${escHtml(s.callsign)}', ${Number(s.slot) || 0})">Connect</button>
          <button class="btn-xs" onclick="mapQuickPing('${escHtml(s.callsign)}', ${Number(s.slot) || 0})">Ping</button>
        </td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box" style="gap:8px;">
      <div class="xarac-map-toolbar">
        <select id="map-band-filter" onchange="renderMapModal(document.getElementById('modal-body'), this.value)" title="Filter map markers by amateur band">${bandOpts}</select>
        <button id="map-btn-basemap" class="btn-xs btn-accent" onclick="window.XaracMap && window.XaracMap.cycleBasemap()" title="Cycle CARTO basemap: Dark + Labels / Clean Dark / Light Map">Map: ${escHtml(prefs.basemapLabel)}</button>
        <button id="map-btn-grid" class="btn-xs ${prefs.showGrid ? "btn-primary" : ""}" onclick="toggleMapControl('grid')" title="Toggle Maidenhead Grid Field/Square overlay">Grid</button>
        <button id="map-btn-greyline" class="btn-xs ${prefs.showGreyline ? "btn-primary" : ""}" onclick="toggleMapControl('greyline')" title="Toggle real-time UTC Solar Day/Night Greyline terminator">Greyline</button>
        <button id="map-btn-paths" class="btn-xs ${prefs.showAllPaths ? "btn-primary" : ""}" onclick="toggleMapControl('paths')" title="Toggle spherical great-circle paths from Home QTH to all plotted stations">All Paths</button>
        <button id="map-btn-rf" class="btn-xs ${prefs.showRf ? "btn-primary" : ""}" onclick="toggleMapLayerBtn('rf')" title="Show/hide locally heard RF Beacons &amp; CQs">RF Heard</button>
        <button id="map-btn-qso" class="btn-xs ${prefs.showQso ? "btn-primary" : ""}" onclick="toggleMapLayerBtn('qso')" title="Show/hide logged QSOs">QSOs</button>
        <button id="map-btn-psk" class="btn-xs ${prefs.showPsk ? "btn-primary" : ""}" onclick="toggleMapLayerBtn('psk')" title="Show/hide live Grid Buster PSKReporter corridor spots">PSK Corridor</button>
        <button class="btn-xs" onclick="window.XaracMap && window.XaracMap.fitAll()" title="Zoom map to fit Home QTH and all visible stations">Fit All</button>
        <button class="btn-xs" onclick="window.XaracMap && window.XaracMap.resetView()" title="Reset map panorama view">Reset</button>
        <button class="btn-xs btn-accent" onclick="refreshMapPsk('${escHtml(band)}')" title="Refresh live corridor spots from Grid Buster PSKReporter">↻ PSK</button>
      </div>
      ${
        !data.carto_api_key
          ? `<div id="map-carto-key-notice" class="banner banner-info" style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <span>No CARTO API key configured &mdash; set one in Settings to remove basemap tile watermarks.</span>
              <button type="button" id="btn-map-set-carto-key" class="btn-xs btn-accent">Configure CARTO Key</button>
            </div>`
          : ""
      }
      <div id="xarac-map-stage" class="xarac-map-stage">
        <div id="xarac-leaflet-map" style="height:100%;width:100%;"></div>
      </div>
      <div class="xarac-map-legend">
        <span id="map-visible-summary" style="color:var(--text-main);font-weight:600;">Loading map...</span>
        <span><span class="xarac-legend-dot" style="background:#10b981;"></span>&ge;0 dB</span>
        <span><span class="xarac-legend-dot" style="background:#84cc16;"></span>-6..0</span>
        <span><span class="xarac-legend-dot" style="background:#38bdf8;"></span>-12..-6</span>
        <span><span class="xarac-legend-dot" style="background:#f59e0b;"></span>-18..-12</span>
        <span><span class="xarac-legend-dot" style="background:#ec4899;"></span>&lt;-18 dB</span>
        <span><span class="xarac-legend-dot" style="background:transparent;border:2px solid #fbbf24;"></span>QSO</span>
        <span><span class="xarac-legend-dot" style="background:rgba(56,189,248,0.35);border:2px solid #38bdf8;"></span>PSK Corridor</span>
      </div>
    </div>
    <details class="help-section">
      <summary>Station Directory Table (${allRows.length} entries — click to expand)</summary>
      <table class="modal-table">
        <thead><tr><th>Callsign</th><th>Source</th><th>Grid</th><th>Band</th><th>SNR</th><th>Distance</th><th>Azimuth</th><th>Action</th></tr></thead>
        <tbody>${tableRows || `<tr><td colspan="8" class="muted">No stations with valid Maidenhead grid locators heard yet.</td></tr>`}</tbody>
      </table>
    </details>
  `;

  const setCartoBtn = document.getElementById("btn-map-set-carto-key");
  if (setCartoBtn) {
    setCartoBtn.addEventListener("click", async () => {
      await openModal("modal-settings");
      switchModalTab("cfg", "cfg-tab-integrations");
      const keyInput = document.getElementById("cfg-carto_api_key");
      if (keyInput) keyInput.focus();
    });
  }

  if (window.XaracMap) {
    window.XaracMap.render("xarac-leaflet-map", data);
  }
}

function toggleMapControl(kind) {
  if (!window.XaracMap) return;
  if (kind === "grid") {
    const on = window.XaracMap.toggleGrid();
    document.getElementById("map-btn-grid")?.classList.toggle("btn-primary", on);
  } else if (kind === "greyline") {
    const on = window.XaracMap.toggleGreyline();
    document.getElementById("map-btn-greyline")?.classList.toggle("btn-primary", on);
  } else if (kind === "paths") {
    const on = window.XaracMap.toggleAllPaths();
    document.getElementById("map-btn-paths")?.classList.toggle("btn-primary", on);
  }
}

function toggleMapLayerBtn(layerKey) {
  if (!window.XaracMap) return;
  const p = window.XaracMap.toggleLayer(layerKey);
  document.getElementById("map-btn-rf")?.classList.toggle("btn-primary", p.showRf);
  document.getElementById("map-btn-qso")?.classList.toggle("btn-primary", p.showQso);
  document.getElementById("map-btn-psk")?.classList.toggle("btn-primary", p.showPsk);
}

async function refreshMapPsk(band) {
  await apiCall("/api/psk/spots?refresh=1");
  showToast("Refreshed Grid Buster PSKReporter corridor spots");
  await renderMapModal(document.getElementById("modal-body"), band);
}

async function mapQuickConnect(callsign, slot) {
  closeAllModals();
  await quickConnect(callsign, slot);
}

async function mapQuickPing(callsign, slot) {
  closeAllModals();
  await quickPing(callsign, slot);
}

async function mapTuneBand(band) {
  closeAllModals();
  await changeBand(band);
}

// ============================================================================
// 13. STATISTICS DASHBOARD (`modal-stats`)
// ============================================================================
async function renderStatsModal(body) {
  const st = await apiCall("/api/analytics/stats");
  const rawBands = st.qsos_by_band || [];
  const bandRows = (Array.isArray(rawBands)
    ? rawBands.map((row) => [row.band, row.count])
    : Object.entries(rawBands)
  )
    .map(([b, cnt]) => `<tr><td><strong>${escHtml(b)}</strong></td><td>${cnt} QSOs</td></tr>`)
    .join("");
  const cqBeaconTotal = st.total_cq_beacon_frames ?? ((st.total_beacons || 0) + (st.total_cqs || 0));

  body.innerHTML = `
    <div class="kpi-grid">
      <div class="kpi-card"><div class="kpi-value">${st.total_qsos || 0}</div><div class="kpi-label">Total Logged QSOs</div></div>
      <div class="kpi-card"><div class="kpi-value">${st.unique_callsigns || 0}</div><div class="kpi-label">Unique Callsigns</div></div>
      <div class="kpi-card"><div class="kpi-value">${cqBeaconTotal}</div><div class="kpi-label">CQs &amp; Beacons Heard</div></div>
      <div class="kpi-card"><div class="kpi-value">${st.total_broadcasts || 0}</div><div class="kpi-label">Broadcasts</div></div>
      <div class="kpi-card"><div class="kpi-value">${st.total_vmails || 0}</div><div class="kpi-label">VMails Stored</div></div>
      <div class="kpi-card"><div class="kpi-value">${st.total_alerts || 0}</div><div class="kpi-label">Alerts Logged</div></div>
    </div>
    <div class="section-box">
      <h4>QSO BREAKDOWN BY AMATEUR BAND</h4>
      <table class="modal-table">
        <thead><tr><th>Band</th><th>Completed QSOs</th></tr></thead>
        <tbody>${bandRows || `<tr><td colspan="2" class="muted">No QSOs recorded yet.</td></tr>`}</tbody>
      </table>
    </div>
  `;
}

// ============================================================================
// 14. AUTO-BAND (PSKREPORTER), ALLOWED BANDS & SCANNER (`modal-scheduler`)
// ============================================================================
const ALL_XARAC_BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "2m"];

async function renderSchedulerModal(body) {
  const [sch, psk] = await Promise.all([apiCall("/api/scheduler"), apiCall("/api/psk/spots")]);
  const freqsStr = (sch.scanner_frequencies_hz || []).join(", ");
  const entriesJson = JSON.stringify(sch.schedule_entries || [], null, 2);
  const allowedSet = new Set((sch.auto_band_allowed || []).map((b) => String(b).toLowerCase()));
  const abEnabled = Boolean(sch.auto_band_enabled);
  const decision = sch.last_autoband_decision || {};

  const bandChips = ALL_XARAC_BANDS.map((b) => {
    const active = allowedSet.has(b);
    return `<label class="band-chip ${active ? "active" : ""}" title="Allow Auto-Band &amp; Scanner to tune to ${b}">
      <input type="checkbox" class="sch-allowed-band" value="${b}" ${active ? "checked" : ""} onchange="this.parentElement.classList.toggle('active', this.checked)" />
      <span>${b}</span>
    </label>`;
  }).join("");

  const scoreMap = psk.band_scores || sch.band_scores || {};
  const scoreRows = Object.values(scoreMap)
    .sort((a, b) => (b.score || 0) - (a.score || 0))
    .map(
      (s) => `<tr>
        <td><strong>${escHtml(s.band)}</strong> <span class="muted">(${((s.calling_freq_hz || 0) / 1e6).toFixed(3)} MHz)</span></td>
        <td><span class="badge ${s.allowed ? "badge-ok" : "badge-warn"}">${s.allowed ? "ALLOWED" : "LOCKED"}</span></td>
        <td>${s.count || 0} <span class="muted">(home ${s.home_count || 0})</span></td>
        <td>${s.avg_distance || 0} km</td>
        <td>${s.avg_snr || 0} dB</td>
        <td>${s.wanted_count || 0}</td>
        <td>${s.local_rx_count || 0}</td>
        <td><strong>${s.score || 0}</strong></td>
        <td><button class="btn-xs btn-accent" onclick="mapTuneBand('${escHtml(s.band)}')">Tune CF</button></td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <h4 style="border:none;padding:0;">AUTO-BAND ENGINE: <span style="color:${abEnabled ? "var(--ok)" : "var(--warn)"};">${abEnabled ? "ENABLED" : "DISABLED (HOLDING BAND)"}</span></h4>
        <div class="btn-row" style="flex:0 0 auto;">
          <button class="btn-xs btn-accent" onclick="refreshPskInScheduler()" title="Pull fresh corridor spots from Grid Buster PSKReporter">↻ Refresh PSK Spots</button>
          <button class="btn-sm ${abEnabled ? "btn-danger" : "btn-primary"}" onclick="toggleAutoBandFromModal(${!abEnabled})">${abEnabled ? "Disable Auto-Band" : "Enable Auto-Band"}</button>
        </div>
      </div>
      <p class="muted">Only <strong>checked</strong> bands below may be tuned by Auto-Band or the Multi-Band Scanner (uncheck bands that require manual amplifier or antenna switching). Last decision: <strong>${escHtml(decision.reason || "Idle")}</strong></p>
      <div class="band-chip-grid">${bandChips}</div>
      <div class="form-grid" style="margin-top:4px;">
        <div class="form-group">
          <label title="Minimum idle seconds after a QSO or manual band tune before Auto-Band can switch bands">Post-QSO / Manual Tune Cooldown (Sec)</label>
          <input id="sch-cooldown" type="number" min="30" value="${sch.auto_band_cooldown_sec || 120}" />
        </div>
      </div>
    </div>

    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h4 style="border:none;padding:0;">GRID BUSTER PSKREPORTER CORRIDOR BAND SCORES (${psk.spots_count || 0} spots · Grid ${escHtml(psk.my_grid || "")})</h4>
        <span class="muted">${psk.updated_at ? `Updated ${renderUtcTimeEl(psk.updated_at, { includeSeconds: true, suffixUtc: true })}` : psk.error ? `Offline: ${escHtml(psk.error)}` : "Not polled yet"}</span>
      </div>
      <table class="modal-table">
        <thead><tr><th>Band</th><th>Safety</th><th>PSK Spots</th><th>Avg Dist</th><th>Avg SNR</th><th>Wanted</th><th>Local RX</th><th>Score</th><th>Action</th></tr></thead>
        <tbody>${scoreRows || `<tr><td colspan="9" class="muted">No band score data yet — click Refresh PSK Spots.</td></tr>`}</tbody>
      </table>
    </div>

    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h4 style="border:none;padding:0;">MULTI-BAND SCANNER: <span style="color:${sch.scanner_active ? "var(--ok)" : "var(--warn)"};">${sch.scanner_active ? "SCANNING ACTIVE" : "IDLE"}</span></h4>
        <button class="btn-sm ${sch.scanner_active ? "btn-danger" : "btn-primary"}" onclick="toggleScannerState(${!sch.scanner_active})">${sch.scanner_active ? "Stop Scanner" : "Start Multi-Band Scanner"}</button>
      </div>
      <div class="form-grid">
        <div class="form-group full-width">
          <label>Scanner Frequencies in Hz (Comma-separated — filtered by Allowed Bands)</label>
          <input id="sch-freqs" type="text" value="${escHtml(freqsStr)}" />
        </div>
        <div class="form-group">
          <label>Dwell Interval per Frequency (Sec)</label>
          <input id="sch-dwell" type="number" value="${sch.scan_interval_sec || 15}" />
        </div>
        <div class="form-group">
          <label>Busy Hold Duration on Decode/DCD (Sec)</label>
          <input id="sch-hold" type="number" value="${sch.busy_hold_sec || 30}" />
        </div>
      </div>
      <label class="checkbox-row"><input id="sch-beacon" type="checkbox" ${sch.send_beacon_on_step ? "checked" : ""} /> Transmit Beacon on Each Scanner Step</label>
    </div>

    <div class="section-box">
      <h4>UTC FALLBACK SCHEDULE ENTRIES (JSON ARRAY: [{"utc_time": "14:00", "band": "20m", "frequency_hz": 14105000, "send_beacon": true}])</h4>
      <textarea id="sch-entries" rows="4" style="font-family:monospace;">${escHtml(entriesJson)}</textarea>
      <div class="modal-footer">
        <button class="btn-primary" onclick="saveSchedulerSettings()">Save Allowed Bands, Auto-Band &amp; Scanner</button>
      </div>
    </div>
  `;
}

async function toggleAutoBandFromModal(nextVal) {
  await toggleAutoBand(nextVal);
  await renderSchedulerModal(document.getElementById("modal-body"));
}

async function refreshPskInScheduler() {
  await apiCall("/api/psk/spots?refresh=1");
  showToast("Refreshed PSKReporter corridor spots from Grid Buster");
  await refreshAll();
  await renderSchedulerModal(document.getElementById("modal-body"));
}

async function toggleScannerState(active) {
  await apiCall("/api/scanner/control", "POST", { active });
  showToast(`Multi-Band Scanner ${active ? "STARTED" : "STOPPED"}`);
  await renderSchedulerModal(document.getElementById("modal-body"));
}

async function saveSchedulerSettings() {
  const rawFreqs = document.getElementById("sch-freqs").value;
  const scanner_frequencies_hz = rawFreqs.split(",").map((s) => parseInt(s.trim(), 10)).filter((n) => !isNaN(n) && n > 0);
  const scan_interval_sec = parseInt(document.getElementById("sch-dwell").value, 10) || 15;
  const busy_hold_sec = parseInt(document.getElementById("sch-hold").value, 10) || 30;
  const send_beacon_on_step = document.getElementById("sch-beacon").checked;
  const auto_band_cooldown_sec = parseInt(document.getElementById("sch-cooldown")?.value, 10) || 120;
  const auto_band_allowed = Array.from(document.querySelectorAll(".sch-allowed-band:checked")).map((el) => el.value);
  let schedule_entries = [];
  try {
    schedule_entries = JSON.parse(document.getElementById("sch-entries").value || "[]");
  } catch (e) {
    return showToast("Invalid JSON in Schedule Entries", "err");
  }
  await apiCall("/api/scheduler", "PUT", {
    schedule_entries,
    scanner_frequencies_hz,
    scan_interval_sec,
    busy_hold_sec,
    send_beacon_on_step,
    auto_band_allowed,
    auto_band_cooldown_sec,
  });
  showToast(`Saved Allowed Bands (${auto_band_allowed.join(", ") || "none"}) & Scheduler`);
  await refreshAll();
  await renderSchedulerModal(document.getElementById("modal-body"));
}

// ============================================================================
// 15. AUTOMATIC LINK ESTABLISHMENT (`modal-ale` & Live Cockpit Banner)
// ============================================================================
function openAleForCall(callsign) {
  const clean = String(callsign || "").trim().toUpperCase();
  if (clean) {
    const targetInput = document.getElementById("input-target-call");
    if (targetInput) targetInput.value = clean;
  }
  openModal("modal-ale", clean);
}

function formatAleStatusBadge(status, detail) {
  const st = String(status || "pending").toLowerCase();
  const labels = {
    pending: ["Pending", ""],
    listening: ["Listening", "badge-info"],
    calling: ["Calling", "badge-warn"],
    beacon_heard: ["Beacon Heard!", "badge-ok"],
    connected: ["Connected!", "badge-ok"],
    scanned: ["Quiet", ""],
    no_response: ["No Response", "badge-warn"],
    skipped: ["Skipped", ""],
    locked: ["Locked", "badge-warn"],
  };
  const [text, cls] = labels[st] || [st, ""];
  const tip = detail ? ` title="${escHtml(detail)}"` : "";
  return `<span class="badge ${cls}"${tip}>${escHtml(detail || text)}</span>`;
}

function renderAleBanner(ale) {
  const el = document.getElementById("ale-banner");
  if (!el) return;
  if (!ale || !ale.active) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const freqMhz = ((Number(ale.current_freq_hz) || 14105000) / 1e6).toFixed(6);
  const stepTxt = `${Math.min(Number(ale.attempt_index || 0) + 1, Math.max(1, Number(ale.total_attempts || 1)))}/${Math.max(1, Number(ale.total_attempts || 1))}`;
  const modeLbl = ale.mode === "passive_only" ? "Passive Watch" : ale.mode === "call_direct" ? "Direct Call" : "Smart Scan→Call";
  const phaseLbl = ale.phase === "scanning" ? "SCANNING" : ale.phase === "calling" ? "CALLING" : String(ale.phase || "HUNTING").toUpperCase();
  const dwellTotal = Number(ale.dwell_total_sec || 0);
  const dwellRem = Number(ale.dwell_remaining_sec || 0);
  const isDeterminate = ale.phase === "scanning" && dwellTotal > 0;
  const progVal = isDeterminate ? Math.max(0, Math.min(dwellTotal, dwellTotal - dwellRem)) : null;
  const progHtml = isDeterminate
    ? `<progress class="ale-progress" max="${dwellTotal}" value="${progVal}" aria-label="Passive beacon dwell progress on ${escHtml(ale.current_band || "")}"></progress><span>${dwellRem}s</span>`
    : `<progress class="ale-progress" aria-label="ALE ${escHtml(phaseLbl)} progress"></progress>`;

  el.innerHTML = `
    <div class="ale-banner-main">
      <span class="ale-pulse-dot" aria-hidden="true"></span>
      <strong>ALE ${escHtml(phaseLbl)} ${escHtml(ale.target_callsign || "")}</strong>
      <span>${escHtml(ale.current_band || "")} (${escHtml(freqMhz)} MHz) · Band ${escHtml(stepTxt)} · ${escHtml(modeLbl)}</span>
      ${progHtml}
    </div>
    <div class="ale-banner-actions">
      <button type="button" class="btn-xs btn-accent" data-ale-call="${escHtml(ale.target_callsign || "")}" onclick="openAleForCall(this.dataset.aleCall)">Details</button>
      <button type="button" class="btn-xs btn-warn" onclick="skipAleBand()">Skip Band</button>
      <button type="button" class="btn-xs btn-danger" onclick="stopAleSession()">Stop ALE</button>
    </div>`;
  el.classList.remove("hidden");
}

function updateAleModalLiveState(ale) {
  if (activeModalId !== "modal-ale" || !ale) return;
  const statusEl = document.getElementById("ale-live-status");
  if (statusEl) {
    const activeBadge = ale.active
      ? `<span class="badge badge-info">${escHtml(String(ale.phase || "active").toUpperCase())}</span>`
      : `<span class="badge ${ale.phase === "connected" || ale.phase === "beacon_found" ? "badge-ok" : ""}">${escHtml(String(ale.phase || "idle").toUpperCase())}</span>`;
    statusEl.innerHTML = `${activeBadge} <span>${escHtml(ale.message || "Ready")}</span>`;
  }
  const skipBtn = document.getElementById("btn-ale-skip");
  if (skipBtn) skipBtn.classList.toggle("hidden", !ale.active);
  if (Array.isArray(ale.plan)) {
    ale.plan.forEach((c) => {
      const cell = document.querySelector(`[data-ale-status-band="${CSS.escape(String(c.band || "").toLowerCase())}"]`);
      if (cell) cell.innerHTML = formatAleStatusBadge(c.status, c.detail);
    });
  }
}

function handleAleModeChange(mode) {
  const dwellEl = document.getElementById("ale-dwell");
  if (!dwellEl) return;
  if (mode === "passive_only") {
    dwellEl.value = "60";
    dwellEl.disabled = false;
  } else if (mode === "call_direct") {
    dwellEl.value = "5";
    dwellEl.disabled = true;
  } else {
    dwellEl.value = "20";
    dwellEl.disabled = false;
  }
}

async function renderAleModal(body, targetCall = "", refreshPsk = false) {
  const liveAle = appState.scheduler?.ale || {};
  const call = (
    targetCall ||
    (liveAle.active ? liveAle.target_callsign : "") ||
    document.getElementById("input-target-call")?.value.trim() ||
    "W1AW"
  ).toUpperCase();
  const daysVal = Number(document.getElementById("ale-days")?.value || 14) || 14;
  const data = await apiCall(
    `/api/ale/candidates/${encodeURIComponent(call)}?lookback_days=${encodeURIComponent(daysVal)}&refresh=${refreshPsk ? 1 : 0}`
  );
  const activePlanMap = new Map(
    (liveAle.active && liveAle.target_callsign === call && Array.isArray(liveAle.plan) ? liveAle.plan : []).map((c) => [
      String(c.band || "").toLowerCase(),
      c,
    ])
  );
  const candidates = data.candidates || [];
  const rows = candidates
    .map((c, i) => {
      const bn = String(c.band || "").toLowerCase();
      const liveItem = activePlanMap.get(bn);
      const st = liveItem ? liveItem.status : c.status;
      const detail = liveItem ? liveItem.detail : c.detail;
      const isAllowed = c.allowed !== false;
      return `<tr class="${isAllowed ? "" : "ale-row-locked"}">
        <td>#${c.rank || i + 1}</td>
        <td><strong>${escHtml(c.band)}</strong></td>
        <td><span class="badge ${isAllowed ? "badge-ok" : "badge-warn"}">${isAllowed ? "ALLOWED" : "LOCKED"}</span></td>
        <td>${((c.frequency_hz || 0) / 1e6).toFixed(6)} MHz</td>
        <td><strong>${c.score}</strong></td>
        <td>${escHtml(c.reason || "Allowed band")}</td>
        <td data-ale-status-band="${escHtml(bn)}">${formatAleStatusBadge(st, detail)}</td>
      </tr>`;
    })
    .join("");

  const pskSummary = data.psk_error
    ? `PSKReporter offline (${escHtml(data.psk_error)})`
    : `${Number(data.psk_spots_count || 0)} live PSKReporter callsign spot(s) in last 2h`;
  const allowedList = (data.allowed_bands || appState.scheduler?.auto_band_allowed || []).join(", ") || "none";
  const curMode = liveAle.active && liveAle.mode ? liveAle.mode : "smart";
  const defaultDwell = curMode === "passive_only" ? 60 : curMode === "call_direct" ? 5 : 20;

  body.innerHTML = `
    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <h4 id="ale-form-heading" style="border:none;padding:0;margin:0;">MULTI-BAND ALE HUNT (HISTORY + PSKREPORTER + BEACON SCAN)</h4>
        <span class="muted">${pskSummary} · Allowed: <strong>${escHtml(allowedList)}</strong></span>
      </div>
      <div id="ale-live-status" class="muted" role="status" aria-live="polite" style="margin:6px 0;">
        ${liveAle.active ? `<span class="badge badge-info">${escHtml(String(liveAle.phase || "active").toUpperCase())}</span> ${escHtml(liveAle.message || "")}` : liveAle.message ? `<span class="badge">${escHtml(String(liveAle.phase || "idle").toUpperCase())}</span> ${escHtml(liveAle.message)}` : "Ready — ALE strictly respects your Allowed Bands (configured in Auto-Band / Scan)."}
      </div>
      <div class="form-grid">
        <div class="form-group">
          <label for="ale-call">Target Callsign</label>
          <input id="ale-call" name="ale_call" type="text" value="${escHtml(call)}" autocorrect="off" autocapitalize="characters" spellcheck="false" />
        </div>
        <div class="form-group">
          <label for="ale-mode">Hunt Mode</label>
          <select id="ale-mode" name="ale_mode" onchange="handleAleModeChange(this.value)">
            <option value="smart" ${curMode === "smart" ? "selected" : ""}>Smart Scan &rarr; Call (Recommended)</option>
            <option value="call_direct" ${curMode === "call_direct" ? "selected" : ""}>Call Ranked Bands Directly</option>
            <option value="passive_only" ${curMode === "passive_only" ? "selected" : ""}>Passive Beacon Watch (RX Only)</option>
          </select>
        </div>
        <div class="form-group">
          <label for="ale-dwell">Passive Dwell / Band (Sec)</label>
          <input id="ale-dwell" name="ale_dwell" type="number" min="5" max="300" value="${defaultDwell}" ${curMode === "call_direct" ? "disabled" : ""} />
        </div>
        <div class="form-group">
          <label for="ale-days">History Lookback (Days)</label>
          <input id="ale-days" name="ale_days" type="number" min="1" max="365" value="${daysVal}" />
        </div>
        <div class="form-group">
          <label for="ale-bw">Session Bandwidth</label>
          <select id="ale-bw" name="ale_bw">
            <option value="500">500 Hz</option>
            <option value="2300" selected>2300 Hz</option>
          </select>
        </div>
        <div class="form-group">
          <label for="ale-max-bands">Max Allowed Bands</label>
          <input id="ale-max-bands" name="ale_max_bands" type="number" min="1" max="12" value="4" />
        </div>
      </div>
      <div class="form-grid" style="margin-top:6px;">
        <div class="checkbox-row">
          <input id="ale-probe-pf" name="ale_probe_pf" type="checkbox" />
          <label for="ale-probe-pf" style="cursor:pointer;">Send Path Finder (<code>^TARGET</code>) probe during passive scan</label>
        </div>
        <div class="checkbox-row">
          <input id="ale-ping" name="ale_ping" type="checkbox" />
          <label for="ale-ping" style="cursor:pointer;">Ping Only (<code>-T</code> SNR check)</label>
        </div>
        <div class="checkbox-row">
          <input id="ale-restore" name="ale_restore" type="checkbox" checked />
          <label for="ale-restore" style="cursor:pointer;">Return to starting band on Stop / Exhaustion</label>
        </div>
      </div>
      <div class="modal-footer">
        <button type="button" class="btn-sm" onclick="renderAleModal(document.getElementById('modal-body'), document.getElementById('ale-call').value, true)">↻ Refresh Intel (History + PSK)</button>
        <button type="button" id="btn-ale-skip" class="btn-warn ${liveAle.active ? "" : "hidden"}" onclick="skipAleBand()">Skip Band</button>
        <button type="button" class="btn-danger" onclick="stopAleSession()">Stop ALE</button>
        <button type="button" class="btn-primary" onclick="startAleSession()">Launch ALE Hunt</button>
      </div>
    </div>
    <div class="section-box">
      <h4 id="ale-cands-heading">RANKED CANDIDATE BANDS FOR ${escHtml(call)} (${candidates.length})</h4>
      <div tabindex="0" role="region" aria-labelledby="ale-cands-heading" class="table-wrapper">
        <table class="modal-table">
          <thead><tr><th scope="col">Rank</th><th scope="col">Band</th><th scope="col">Safety</th><th scope="col">Frequency</th><th scope="col">Score</th><th scope="col">Evidence / Basis</th><th scope="col">Status</th></tr></thead>
          <tbody>${rows || `<tr><td colspan="7" class="muted">No candidate bands available.</td></tr>`}</tbody>
        </table>
      </div>
    </div>
  `;
}

async function startAleSession() {
  const callsign = (document.getElementById("ale-call")?.value || "").trim().toUpperCase() || "W1AW";
  const mode = document.getElementById("ale-mode")?.value || "smart";
  const lookback_days = parseInt(document.getElementById("ale-days")?.value || "14", 10) || 14;
  const bandwidth = parseInt(document.getElementById("ale-bw")?.value || "2300", 10) || 2300;
  const max_bands = parseInt(document.getElementById("ale-max-bands")?.value || "4", 10) || 4;
  const dwellRaw = parseInt(document.getElementById("ale-dwell")?.value || "", 10);
  const listen_dwell_sec = mode === "call_direct" ? null : Number.isFinite(dwellRaw) ? dwellRaw : null;
  const is_ping = Boolean(document.getElementById("ale-ping")?.checked);
  const probe_pathfinder = Boolean(document.getElementById("ale-probe-pf")?.checked);
  const restore_start_freq = document.getElementById("ale-restore") ? Boolean(document.getElementById("ale-restore").checked) : true;
  try {
    const res = await apiCall("/api/ale/start", "POST", {
      callsign,
      lookback_days,
      bandwidth,
      mode,
      listen_dwell_sec,
      max_bands,
      is_ping,
      probe_pathfinder,
      restore_start_freq,
    });
    const cur = res.current_candidate || {};
    showToast(`ALE started (${mode}) for ${callsign} on ${cur.band || ""} (${((cur.frequency_hz || 14105000) / 1e6).toFixed(6)} MHz)`);
    await refreshAll();
    closeAllModals();
  } catch (err) {
    showToast(`ALE start failed: ${err.message || "Unknown error"}`, "err");
  }
}

async function skipAleBand() {
  try {
    const ale = await apiCall("/api/ale/skip", "POST");
    showToast("Skipping to next ALE band...");
    renderAleBanner(ale);
    updateAleModalLiveState(ale);
  } catch (err) {
    showToast(`Skip failed: ${err.message || "Unknown error"}`, "err");
  }
}

async function stopAleSession() {
  try {
    const res = await apiCall("/api/ale/stop", "POST");
    showToast("Stopped ALE hunt");
    renderAleBanner(res.ale || null);
    updateAleModalLiveState(res.ale || null);
    await refreshAll();
  } catch (err) {
    showToast(`Failed to stop ALE: ${err.message || "Unknown error"}`, "err");
  }
}

// ============================================================================
// 16. CANNED MESSAGES & GESTURES MODAL (`modal-canned`)
// ============================================================================
async function renderCannedModal(body) {
  const cfg = await apiCall("/api/config");
  const list = cfg.canned_messages || [];
  const fields = list
    .map(
      (m, i) => `
      <div class="form-group">
        <label>${escHtml(m.key)} Title</label>
        <input id="canned-title-${i}" type="text" value="${escHtml(m.title)}" />
      </div>
      <div class="form-group full-width">
        <label>${escHtml(m.key)} Template Text</label>
        <input id="canned-text-${i}" type="text" value="${escHtml(m.text)}" />
      </div>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <h4>CANNED MESSAGES (F1 – F5)</h4>
      <p class="muted">Supported Macros: <code>&lt;CALL&gt;</code>, <code>&lt;FCALL&gt;</code>, <code>&lt;NAME&gt;</code>, <code>&lt;QTH&gt;</code>, <code>&lt;LOC&gt;</code>, <code>&lt;RIG&gt;</code>, <code>&lt;PWR&gt;</code>, <code>&lt;ANT&gt;</code>, <code>&lt;HCALL&gt;</code>, <code>&lt;HNAME&gt;</code>, <code>&lt;HQTH&gt;</code>, <code>&lt;HLOC&gt;</code>, <code>&lt;SNR&gt;</code>, <code>&lt;FS&gt;</code>, <code>&lt;UTCT&gt;</code>, <code>&lt;MYDT&gt;</code>, <code>&lt;DISC&gt;</code></p>
      <div class="form-grid">${fields}</div>
      <div class="modal-footer">
        <button class="btn-primary" onclick="saveCannedMessages(${list.length})">Save Canned Messages</button>
      </div>
    </div>
  `;
}

async function saveCannedMessages(count) {
  const canned_messages = [];
  for (let i = 0; i < count; i++) {
    canned_messages.push({
      key: `F${i + 1}`,
      title: document.getElementById(`canned-title-${i}`).value.trim(),
      text: document.getElementById(`canned-text-${i}`).value,
    });
  }
  await apiCall("/api/config", "PUT", { canned_messages });
  showToast("Saved Canned Messages");
  await refreshAll();
  closeAllModals();
}

// ============================================================================
// 17. HAMPLAY MINI-GAMES MODAL (`modal-games`)
// ============================================================================
function renderGamesModal(body) {
  const g = appState.game || { game_type: "TTT", board: Array(9).fill(""), status: "IDLE", my_turn: false };
  const isC4 = g.game_type === "C4";
  const boardArr = Array.isArray(g.board) && g.board.length ? g.board : Array(isC4 ? 42 : 9).fill("");
  const cells = boardArr
    .map(
      (cell, idx) =>
        `<div class="game-cell" onclick="playGameMove('${idx}')">${escHtml(cell)}</div>`
    )
    .join("");

  body.innerHTML = `
    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h4>HAMPLAY P2P MINI-GAME — STATUS: <span style="color:var(--accent);">${escHtml(g.status)}</span> (${g.my_turn ? "YOUR TURN" : "PARTNER TURN"})</h4>
        <select id="game-type-sel">
          <option value="TTT" ${!isC4 ? "selected" : ""}>Tic-Tac-Toe (3x3)</option>
          <option value="C4" ${isC4 ? "selected" : ""}>Connect-4 (7x6)</option>
        </select>
      </div>
      <div class="btn-row">
        <button class="btn-primary" onclick="sendGameAction('invite')">Invite Partner (&lt;P&gt;)</button>
        <button class="btn-sm btn-accent" onclick="sendGameAction('accept')">Accept (&lt;PR&gt;)</button>
        <button class="btn-sm" onclick="sendGameAction('rematch')">Rematch (&lt;PE&gt;)</button>
        <button class="btn-sm btn-danger" onclick="sendGameAction('abort')">Abort (&lt;PA&gt;)</button>
      </div>
      <div class="${isC4 ? "c4-board" : "ttt-board"}">${cells}</div>
    </div>
  `;
}

async function sendGameAction(action) {
  const game_type = document.getElementById("game-type-sel")?.value || "TTT";
  try {
    const st = await apiCall("/api/games/action", "POST", { action, game_type });
    appState.game = st;
    renderGamesModal(document.getElementById("modal-body"));
  } catch (err) {
    showToast(err.message || "Failed to send game action", "err");
  }
}

async function playGameMove(moveIdx) {
  try {
    const st = await apiCall("/api/games/action", "POST", { action: "move", move: String(moveIdx) });
    appState.game = st;
    renderGamesModal(document.getElementById("modal-body"));
  } catch (err) {
    showToast(err.message || "Failed to send game move", "err");
  }
}

// ============================================================================
// 18. VISUAL QSL CARD GENERATOR & HF TRANSFER (`modal-qsl`)
// ============================================================================
function renderQslModal(body) {
  qslCardCache = null;
  const p = appState.session?.partner || {};
  const rig = appState.rig || {};
  const targetInputVal = document.getElementById("input-target-call")?.value?.trim() || "";
  const defaultCall = String(p.callsign || selectedChatPartner || targetInputVal || "W1AW").toUpperCase();
  const defaultSnrSent = formatSnrInput(appState.modem?.his_snr_last, "+00");
  const defaultSnrRcvd = formatSnrInput(appState.session?.my_snr_report, "+00");
  body.innerHTML = `
    <div class="section-box">
      <h4>GENERATE CUSTOM QSL CARD</h4>
      <div class="form-grid">
        <div class="form-group"><label for="qsl-call">Partner Callsign</label><input id="qsl-call" type="text" value="${escHtml(defaultCall)}" autocomplete="off" spellcheck="false" /></div>
        <div class="form-group"><label for="qsl-band">Band</label><input id="qsl-band" type="text" value="${escHtml(rig.band || "20m")}" /></div>
        <div class="form-group"><label for="qsl-freq">Frequency (Hz)</label><input id="qsl-freq" type="number" value="${rig.frequency_hz || 14105000}" /></div>
        <div class="form-group"><label for="qsl-mode">Mode</label><input id="qsl-mode" type="text" value="VARA HF" /></div>
        <div class="form-group"><label for="qsl-snrs">SNR Sent</label><input id="qsl-snrs" type="text" value="${escHtml(defaultSnrSent)}" /></div>
        <div class="form-group"><label for="qsl-snrr">SNR Rcvd</label><input id="qsl-snrr" type="text" value="${escHtml(defaultSnrRcvd)}" /></div>
        <div class="form-group full-width"><label for="qsl-comm">Comments / Greeting</label><input id="qsl-comm" type="text" value="73 and thank you for the XarAC QSO!" /></div>
      </div>
      <div class="modal-footer">
        <button type="button" class="btn-primary" onclick="generateQslPreview()">Generate QSL Card</button>
      </div>
    </div>
    <div id="qsl-preview-box" class="section-box hidden" style="align-items:center;"></div>
  `;
}

function scheduleQslJpegRefresh() {
  const qInput = document.getElementById("qsl-jpeg-quality");
  const qVal = qInput ? parseInt(qInput.value, 10) || 60 : 60;
  const qLbl = document.getElementById("qsl-jpeg-quality-val");
  if (qLbl) qLbl.textContent = `${qVal}%`;
  if (qInput && typeof CSS !== "undefined" && !CSS.supports("accent-color", "auto")) {
    const pct = Math.round(((qVal - 35) / (85 - 35)) * 100);
    qInput.style.setProperty("--progress", `${pct}%`);
  }
  if (qslQualityDebounceTimer) clearTimeout(qslQualityDebounceTimer);
  qslQualityDebounceTimer = setTimeout(() => {
    qslQualityDebounceTimer = null;
    refreshQslJpegMetrics();
  }, 80);
}

async function refreshQslJpegMetrics() {
  if (!qslCardCache) return;
  const qInput = document.getElementById("qsl-jpeg-quality");
  const qVal = qInput ? parseInt(qInput.value, 10) || 60 : qslCardCache.quality || 60;
  qslCardCache.quality = qVal;
  const qLbl = document.getElementById("qsl-jpeg-quality-val");
  if (qLbl) qLbl.textContent = `${qVal}%`;
  if (qInput && typeof CSS !== "undefined" && !CSS.supports("accent-color", "auto")) {
    const pct = Math.round(((qVal - 35) / (85 - 35)) * 100);
    qInput.style.setProperty("--progress", `${pct}%`);
  }
  const bps = Math.max(41, Number(appState.modem?.bitrate_bps) || 365);
  try {
    const jpeg = await rasterizeSvgToJpeg(qslCardCache.svg, 480, 300, qVal / 100);
    qslCardCache.jpeg = jpeg;
    const kb = (jpeg.sizeBytes / 1024).toFixed(1);
    const est = formatDurationCompact(estimateHfTxSeconds(jpeg.sizeBytes, bps));
    const gateNote = jpeg.sizeBytes > 10240 ? ` · <span class="badge badge-warn">&gt;10 KB</span>` : " · auto-accept size";
    const metaEl = document.getElementById("qsl-jpeg-meta");
    if (metaEl) {
      metaEl.innerHTML = `480×300 JPEG · <strong>${kb} KB</strong> (${jpeg.sizeBytes.toLocaleString()} B · ~${est} @ ${bps} bps)${gateNote}`;
    }
  } catch (_err) {
    qslCardCache.jpeg = null;
    const metaEl = document.getElementById("qsl-jpeg-meta");
    if (metaEl) metaEl.textContent = "Canvas JPEG unavailable in this browser — use SVG format.";
  }
  updateQslSendControls();
}

function updateQslSendControls() {
  if (!qslCardCache) return;
  const fmtEl = document.querySelector('input[name="qsl-tx-format"]:checked');
  const fmt = fmtEl ? fmtEl.value : "jpeg";
  qslCardCache.format = fmt;
  const qualRow = document.getElementById("qsl-quality-row");
  if (qualRow) qualRow.classList.toggle("hidden", fmt !== "jpeg");

  const dlBtn = document.getElementById("btn-qsl-download");
  if (dlBtn) {
    dlBtn.textContent = fmt === "jpeg" && qslCardCache.jpeg ? "Download QSL (.jpg)" : "Download QSL (.svg)";
  }

  const sendBtn = document.getElementById("btn-qsl-send-hf");
  const statusEl = document.getElementById("qsl-hf-eligibility");
  const liveConnected = !appState.modem?.control_connected || appState.modem?.link_state === "CONNECTED";
  const onCf = Boolean(appState.rig?.on_calling_freq);
  const partner = appState.session?.partner?.callsign || appState.modem?.connected_callsign || "";
  if (sendBtn) {
    const canSend = liveConnected && !onCf && (fmt === "svg" || Boolean(qslCardCache.jpeg));
    sendBtn.disabled = !canSend;
    sendBtn.textContent = fmt === "jpeg" ? "Send QSL Card Over HF (.jpg)" : "Send QSL Card Over HF (.svg)";
  }
  if (statusEl) {
    const eligKey = `${liveConnected ? 1 : 0}|${onCf ? 1 : 0}|${partner}|${appState.rig?.slot ?? 0}`;
    if (statusEl.dataset.eligKey !== eligKey) {
      statusEl.dataset.eligKey = eligKey;
      if (!liveConnected) {
        statusEl.innerHTML = `<span class="muted">Not connected — connect to a station off Calling Frequency to transmit over HF, or use <strong>Download QSL</strong> now.</span>`;
      } else if (onCf) {
        statusEl.innerHTML = `<span style="color:var(--warn);">On Calling Frequency (Slot 0) — file/QSL transfers require a working slot.</span> <button type="button" class="btn-xs btn-warn" onclick="requestQsy('up', this)">QSY +1 First</button>`;
      } else {
        const who = partner ? ` to <strong>${escHtml(partner)}</strong>` : "";
        statusEl.innerHTML = `<span style="color:var(--success);">Ready to send${who} on Slot ${appState.rig?.slot ?? 1} via VarAC v16 <code>&lt;SF:&gt;</code>.</span>`;
      }
    }
  }
}

async function generateQslPreview() {
  const payload = {
    callsign: document.getElementById("qsl-call").value.trim() || "W1AW",
    band: document.getElementById("qsl-band").value.trim() || "20m",
    frequency_hz: parseInt(document.getElementById("qsl-freq").value, 10) || 14105000,
    mode: document.getElementById("qsl-mode").value.trim() || "VARA HF",
    snr_sent: document.getElementById("qsl-snrs").value.trim() || "+00",
    snr_rcvd: document.getElementById("qsl-snrr").value.trim() || "+00",
    comments: document.getElementById("qsl-comm").value.trim(),
  };
  const res = await apiCall("/api/qsl/generate", "POST", payload);
  const bps = Math.max(41, Number(appState.modem?.bitrate_bps) || 365);
  const svgBytes = Number(res.svg_size_bytes || (res.svg || "").length);
  const gzBytes = Number(res.gzip_size_bytes || svgBytes);
  const svgEst = formatDurationCompact(estimateHfTxSeconds(gzBytes, bps));
  qslCardCache = {
    ...res,
    svgBytes,
    gzBytes,
    jpeg: null,
    quality: 60,
    format: "jpeg",
  };
  const box = document.getElementById("qsl-preview-box");
  box.classList.remove("hidden");
  box.innerHTML = `
    <div class="qsl-svg-preview">${res.svg}</div>
    <fieldset class="qsl-format-fieldset">
      <legend>HF Transfer Format (VarAC v16.1.0 Compatible)</legend>
      <label class="qsl-radio-option" for="qsl-fmt-jpeg">
        <input type="radio" id="qsl-fmt-jpeg" name="qsl-tx-format" value="jpeg" checked onchange="updateQslSendControls()" />
        <span><strong>Compact JPEG (Recommended — VarAC Inline)</strong> · <span id="qsl-jpeg-meta" class="muted">Rasterizing JPEG...</span></span>
      </label>
      <label class="qsl-radio-option" for="qsl-fmt-svg">
        <input type="radio" id="qsl-fmt-svg" name="qsl-tx-format" value="svg" onchange="updateQslSendControls()" />
        <span><strong>Ultra-Small SVG (Gzipped Text)</strong> · <strong>${gzBytes.toLocaleString()} B</strong> gzipped (${svgBytes.toLocaleString()} B raw · ~${svgEst} @ ${bps} bps · saved as attachment in Windows VarAC)</span>
      </label>
      <div id="qsl-quality-row" class="qsl-quality-row">
        <label for="qsl-jpeg-quality">JPEG Quality: <strong id="qsl-jpeg-quality-val">60%</strong></label>
        <input type="range" id="qsl-jpeg-quality" min="35" max="85" step="5" value="60" oninput="scheduleQslJpegRefresh()" />
      </div>
    </fieldset>
    <div id="qsl-hf-eligibility" class="qsl-eligibility-bar" role="status" aria-live="polite"></div>
    <div class="modal-footer" style="width:100%;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <button type="button" id="btn-qsl-download" class="btn-sm btn-accent" onclick="downloadGeneratedQsl()">Download QSL (.jpg)</button>
      <button type="button" id="btn-qsl-send-hf" class="btn-primary" onclick="sendGeneratedQslOverAir(this)">Send QSL Card Over HF (.jpg)</button>
    </div>
    <p class="muted" style="margin:2px 0 0;font-size:11px;">Saved locally: <code>${escHtml(res.saved_path || res.path || "")}</code></p>
  `;
  await refreshQslJpegMetrics();
  showToast(`Generated QSL Card for ${payload.callsign.toUpperCase()}`);
}

function downloadGeneratedQsl() {
  if (!qslCardCache) return;
  const fmt = qslCardCache.format || "jpeg";
  if (fmt === "jpeg" && qslCardCache.jpeg) {
    const jpgName = String(qslCardCache.filename || "QSL.svg").replace(/\.svg$/i, ".jpg");
    const url = qslCardCache.jpeg.blob
      ? URL.createObjectURL(qslCardCache.jpeg.blob)
      : `data:image/jpeg;base64,${qslCardCache.jpeg.base64}`;
    const a = document.createElement("a");
    a.href = url;
    a.download = jpgName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    if (qslCardCache.jpeg.blob) {
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    return;
  }
  const fname = qslCardCache.filename || "QSL.svg";
  const a = document.createElement("a");
  a.href = `/api/qsl/download/${encodeURIComponent(fname)}`;
  a.download = fname;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function sendGeneratedQslOverAir(btnEl = null) {
  if (!qslCardCache) return;
  const fmt = qslCardCache.format || "jpeg";
  let filename = String(qslCardCache.filename || "QSL.svg");
  let contentBase64 = "";
  let isInline = false;

  if (fmt === "jpeg") {
    if (!qslCardCache.jpeg) await refreshQslJpegMetrics();
    if (!qslCardCache.jpeg) {
      return showToast("Could not rasterize JPEG — switch format to SVG and retry", "err");
    }
    filename = filename.replace(/\.svg$/i, ".jpg");
    contentBase64 = qslCardCache.jpeg.base64;
    isInline = true;
  } else {
    const svgBlob = new Blob([qslCardCache.svg], { type: "image/svg+xml;charset=utf-8" });
    contentBase64 = await blobToBase64(svgBlob);
    isInline = false;
  }

  const origText = btnEl ? btnEl.textContent : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "Offering QSL (<SF:>)...";
  }
  try {
    const res = await apiCall("/api/files/send", "POST", {
      filename,
      content_base64: contentBase64,
      offset: 0,
      is_inline_image: isInline,
    });
    const sentSize = Number(res?.size || 0);
    showToast(`Offered QSL card ${res?.filename || filename} (${sentSize.toLocaleString()} B) — waiting for partner <SFRD>...`);
    const statusEl = document.getElementById("qsl-hf-eligibility");
    if (statusEl) {
      statusEl.innerHTML = `<span style="color:var(--accent);">Offered <strong>${escHtml(res?.filename || filename)}</strong> (${sentSize.toLocaleString()} B) via <code>${escHtml(res?.wire_header || "<SF:>")}</code> — waiting for partner <code>&lt;SFRD&gt;</code>...</span>`;
    }
    await refreshAll();
  } catch (err) {
    showToast(err?.message || "Failed to send QSL card over HF", "err");
  } finally {
    if (btnEl && btnEl.isConnected) {
      btnEl.disabled = false;
      btnEl.textContent = origText;
      updateQslSendControls();
    }
  }
}

// ============================================================================
// 19. LOG QSO (WAVELOG VIA GRID BUSTER) & ADIF EXPORT (`modal-logqso`)
// ============================================================================
async function renderLogQsoModal(body) {
  const p = appState.session?.partner || {};
  const rig = appState.rig || {};
  const [qsos, cfg] = await Promise.all([apiCall("/api/qso?limit=15"), apiCall("/api/config")]);
  const rows = (qsos || [])
    .map(
      (q) => `<tr>
        <td>${renderUtcTimeEl(q.starttime, { includeSeconds: false })}</td>
        <td><strong>${escHtml(q.callsign)}</strong></td>
        <td>${escHtml(q.band)} (${((q.frequency || 0) / 1e6).toFixed(4)} MHz)</td>
        <td>S:${escHtml(q.snr_sent)} / R:${escHtml(q.snr_received)}</td>
        <td>${escHtml(q.name || "")} ${escHtml(q.locator || "")}</td>
      </tr>`
    )
    .join("");

  const gbEnabled = Boolean(cfg.grid_buster_log_enabled && cfg.grid_buster_url);
  const autoLogOn = Boolean(cfg.grid_buster_auto_log_on_disconnect);

  body.innerHTML = `
    <div class="section-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <h4 style="border:none;padding:0;">LOG QSO TO LOCAL DB &amp; WAVELOG (VIA GRID BUSTER)</h4>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <label class="checkbox-row" style="margin:0;padding:4px 8px;font-size:11.5px;" title="OFF by default. Only auto-logs two-way interactive chat QSOs on disconnect — skips Pings, Away, VMail-only, and BBS-only sessions.">
            <input id="log-autolog-chk" type="checkbox" ${autoLogOn ? "checked" : ""} onchange="toggleAutoLog(this.checked)" />
            <span>Auto-Log on Disconnect</span>
          </label>
          <span class="badge ${gbEnabled ? "badge-ok" : "badge-warn"}">Manual Log &rarr; Wavelog: ${gbEnabled ? `ON (Port ${cfg.grid_buster_radio_port})` : "OFF"}</span>
        </div>
      </div>
      <div class="form-grid">
        <div class="form-group"><label>Callsign</label><input id="log-call" type="text" value="${escHtml(p.callsign || "")}" placeholder="W1AW" /></div>
        <div class="form-group"><label>Band</label><input id="log-band" type="text" value="${escHtml(rig.band || "20m")}" /></div>
        <div class="form-group"><label>Frequency (Hz)</label><input id="log-freq" type="number" value="${rig.frequency_hz || 14105000}" /></div>
        <div class="form-group"><label>SNR Sent</label><input id="log-snrs" type="text" value="${escHtml(appState.modem?.his_snr_last != null ? String(appState.modem.his_snr_last) : "+05")}" /></div>
        <div class="form-group"><label>SNR Rcvd</label><input id="log-snrr" type="text" value="${escHtml(appState.session?.my_snr_report || "+05")}" /></div>
        <div class="form-group"><label>Name</label><input id="log-name" type="text" value="${escHtml(p.name || "")}" /></div>
        <div class="form-group"><label>Grid Locator</label><input id="log-loc" type="text" value="${escHtml(p.locator || "")}" /></div>
        <div class="form-group full-width"><label>Comments</label><input id="log-comments" type="text" placeholder="Optional QSO notes..." /></div>
      </div>
      <div class="modal-footer">
        <a href="/api/qso/export-adif" target="_blank" class="btn-sm btn-accent" style="text-decoration:none;padding:6px 10px;" title="Download all logged non-ping QSOs as ADIF 3.1.4 (.adi)">Download ADIF (.adi)</a>
        <button class="btn-primary" onclick="submitManualQsoLog()">Log QSO to Wavelog</button>
      </div>
    </div>

    <div class="section-box">
      <h4>RECENT QSO LOGBOOK</h4>
      <table class="modal-table">
        <thead><tr><th>Date/Time</th><th>Callsign</th><th>Band / Freq</th><th>SNR</th><th>Operator / Grid</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="5" class="muted">No QSOs logged yet.</td></tr>`}</tbody>
      </table>
    </div>
  `;
}

async function submitManualQsoLog() {
  const callsign = document.getElementById("log-call").value.trim();
  if (!callsign) return showToast("Enter a callsign to log", "err");
  const snrSent = document.getElementById("log-snrs")?.value.trim() || "+00";
  const snrRcvd = document.getElementById("log-snrr")?.value.trim() || snrSent;
  const res = await apiCall("/api/qso", "POST", {
    callsign,
    band: document.getElementById("log-band").value.trim() || "20m",
    frequency: parseInt(document.getElementById("log-freq").value, 10) || 14105000,
    bandwidth: 2300,
    snr_sent: snrSent,
    snr_received: snrRcvd,
    name: document.getElementById("log-name").value.trim(),
    locator: document.getElementById("log-loc").value.trim(),
    comments: document.getElementById("log-comments")?.value.trim() || "",
  });
  const sync = res.grid_buster_sync || {};
  showToast(
    sync.pushed
      ? `Logged ${callsign.toUpperCase()} locally & pushed to Grid Buster -> Wavelog`
      : `Logged ${callsign.toUpperCase()} locally (${sync.error || "Grid Buster sync skipped"})`
  );
  await renderLogQsoModal(document.getElementById("modal-body"));
}

// ============================================================================
// 20. OPERATOR HELP & PROTOCOL GUIDE (`modal-help`)
// ============================================================================
function renderHelpModal(body) {
  body.innerHTML = `
    <div class="section-box">
      <div class="btn-row">
        <input id="help-search-input" type="text" placeholder="Search help topics (e.g., QSY, slot, Auto-Band, BBS, EmComm, Postfix, AI, Wavelog)..." oninput="filterHelpSections(this.value)" />
        <button class="btn-xs" onclick="toggleAllHelpSections(true)">Expand All</button>
        <button class="btn-xs" onclick="toggleAllHelpSections(false)">Collapse All</button>
      </div>
    </div>

    <div id="help-sections-list" style="display:flex;flex-direction:column;gap:8px;">
      <details class="help-section" open>
        <summary>1. Quick Start — 5-Step XarAC QSO Workflow</summary>
        <ol>
          <li><strong>Condition the Radio:</strong> Click <strong>Init Radio</strong> to enforce <code>PTT OFF</code>, <code>VFOA</code>, <code>Split OFF</code>, <code>PKTUSB 3000Hz</code>, open squelch, and disabled NB/NR filters via <code>rigctld</code>.</li>
          <li><strong>Listen on the Calling Frequency (CF):</strong> Watch <em>Heard Beacons &amp; CQs</em> on the right sidebar (e.g., <code>14.105000 MHz</code> on 20m, Slot 0).</li>
          <li><strong>Ping or Connect:</strong> Click <strong>Ping</strong> next to a heard station for a quick <code>-T</code> SNR check, or click <strong>Connect</strong> to start a P2P ARQ session.</li>
          <li><strong>QSY off the Calling Frequency:</strong> Click <strong>QSY +</strong> (or <strong>QSY -</strong>) to propose moving 750 Hz off the CF onto a working slot (<code>6 &lt;Q:75&gt;</code>). XarAC handles <code>&lt;AWQ&gt;</code> and interactive peers cleanly, waits for Layer-2 ACK + 4.2s quiet window, retunes while preserving active bandwidth, and confirms continuity with <code>4 &lt;TL&gt;</code>.</li>
          <li><strong>Chat &amp; Log:</strong> Type in the P2P Chat composer (<kbd>Enter</kbd> to send, <kbd>Shift+Enter</kbd> for newline) or insert <kbd>F1</kbd>–<kbd>F5</kbd> canned macros. Station P2P chats and VMails are stored permanently in <code>station_stream</code>, while raw RF/link logs live in the top-bar <strong>DataStream</strong> modal with configurable TTL.</li>
        </ol>
      </details>

      <details class="help-section">
        <summary>2. Calling Frequency, 750 Hz Slots &amp; Deferred QSY Handover</summary>
        <ul>
          <li><strong>Calling Frequency (Slot 0, 500 Hz):</strong> Reserved strictly for Beacons, CQs, Pings, Broadcasts, and initiating connects. Long chats, file transfers, and HamPlay games are blocked on CF.</li>
          <li><strong>HF Slots:</strong> Working slots are spaced every <strong>750 Hz</strong> above and below the band CF (<code>Slot -5</code> to <code>Slot +10</code>).</li>
          <li><strong>Hold Slot Sniffer:</strong> Press and hold to briefly listen on the next slot (+750 Hz) before proposing QSY.</li>
          <li><strong>Verified Signed-Decahertz QSY Handover:</strong> XarAC proposes <code>6 &lt;Q:75&gt;</code> (+750 Hz in 10 Hz units), waits for <code>BUFFER 0</code> + 4.2s continuous <code>PTT OFF</code> / RX silence (10s cap) before retuning, preserves active VARA bandwidth, transmits <code>4 &lt;TL&gt;</code> (Test Link), confirms <code>6 &lt;QSYR&gt;</code> on the working slot, and automatically restores the prior frequency if no post-QSY traffic arrives within 35 seconds.</li>
        </ul>
      </details>

      <details class="help-section">
        <summary>3. UI Modes — Simple vs. Advanced vs. EmComm</summary>
        <table class="modal-table">
          <thead><tr><th>Mode</th><th>Best For</th><th>What Changes in the UI &amp; Radio Behavior</th></tr></thead>
          <tbody>
            <tr><td><strong>Simple</strong></td><td>Clean daily ragchew QSOs</td><td>Hides power-user nav modals (<em>Path Analyzer</em>, <em>Auto-Band/Scan</em>, <em>ALE</em>, <em>Canned</em>), hides <em>Via Digipeater</em>, <em>ABORT</em>, <em>Slot Sniffer</em>, <em>BBS</em>, <em>Inquire/Peek</em>, <em>HamPlay</em>, <em>Clear WM</em>, <em>&lt;EC&gt;</em>, and collapses empty <em>IN QUEUE</em> box.</td></tr>
            <tr><td><strong>Advanced</strong></td><td>Full operator control</td><td>Shows every modal, full telemetry, Slot Sniffer, 2-Stage Queue (<em>Currently Sending</em> + <em>In Queue</em>), Tabular/Classic toggle, and all 8 QSO Tools.</td></tr>
            <tr><td><strong>EmComm</strong></td><td>ARES / Emergency Nets</td><td>Activates an unmistakable <strong>amber tactical banner</strong>, flags outbound beacons/CQs <code>&lt;EmComm&gt;</code>, auto-beacons in response to incoming <code>&lt;EC&gt;</code> roll-calls, promotes <strong>CHECK-IN REQ. (&lt;EC&gt;)</strong> &amp; <strong>EmComm Only</strong> heard filter, adds an <em>Insert EmComm SITREP</em> button, and hides non-tactical <em>HamPlay</em>/<em>QSL</em>.</td></tr>
          </tbody>
        </table>
      </details>

      <details class="help-section">
        <summary>4. Auto-Band (PSKReporter) &amp; Hardware/Amplifier Safety</summary>
        <ul>
          <li><strong>Auto Band Checkbox:</strong> Located next to the Band dropdown in the VFO bar (defaults to <strong>OFF</strong> for amp safety).</li>
          <li><strong>Live Grid Buster PSKReporter Feed:</strong> Polls live corridor spots from Grid Buster every 60s and merges them with local RF decodes using weighted corridor scoring (with 15-min dampener, 30-min anti-camping pivot, and 1.2&times; hysteresis).</li>
          <li><strong>Allowed Bands Whitelist:</strong> Open <strong>Auto-Band / Scan</strong> to check only the bands safe for your amplifier / antenna switch (e.g., <code>20m, 15m, 10m</code>). Auto-Band and the Multi-Band Scanner will <strong>never</strong> tune to an unchecked band, and never switch while connected, transmitting, busy, or inside the 120s cooldown.</li>
        </ul>
      </details>

      <details class="help-section">
        <summary>5. BBS File Hosting, VMail Email Gateway (Postfix) &amp; AI Chat Gateway</summary>
        <ul>
          <li><strong>Station BBS:</strong> Open <strong>BBS Files</strong> to drag-and-drop or upload files into your station's local BBS folder, download or delete hosted files, and monitor estimated HF TX time at 365 bps. Remote connected stations browse with <code>&lt;BLR&gt;</code> and fetch with <code>&lt;BG:file&gt;</code>.</li>
          <li><strong>VMail Email Gateway (SMTP Relay):</strong> Enable in <em>Settings &rarr; Tab 5</em> (default <code>localhost:25</code>). Outbound emails use authentic VarAC <code>&lt;SM&gt;&lt;EG&gt;&lt;TO:user@domain&gt;</code> framing (with optional <code>&lt;RE:reply-to&gt;</code> and <code>&lt;ER&gt;</code>/<code>&lt;EF&gt;</code>/<code>&lt;EJ&gt;</code> delivery confirmation), and inbound gateway VMails relay to Internet email via SMTP. Use <strong>Test Postfix SMTP</strong> to verify connectivity safely without sending mail.</li>
          <li><strong>AI Chat Gateway (<code>AI:</code> prefix):</strong> Enable in <em>Settings &rarr; Tab 5</em> pointing to your VRAM-affinity <code>ai-gateway</code> (default model <code>qwen3.5:0.8b</code>). Connected stations typing <code>AI: &lt;question&gt;</code> get an ASCII-only, HF-length-capped answer (with reasoning traces stripped automatically).</li>
        </ul>
      </details>

      <details class="help-section">
        <summary>6. Interactive Map &amp; Grid Buster / Wavelog Integration</summary>
        <ul>
          <li><strong>Interactive Leaflet Map:</strong> Displays 3 CARTO basemaps (<em>Dark + Labels</em>, <em>Clean Dark</em>, <em>Light Map</em>), Maidenhead Grid Fields/Squares, live UTC Solar Greyline Terminator, pulsing Home QTH beacon, spherical great-circle paths, locally heard RF Beacons/CQs, Logged QSOs, and live <strong>PSKReporter Corridor</strong> spots.</li>
          <li><strong>Grid Buster &rarr; Wavelog Logging:</strong> Auto-Log on Disconnect defaults <strong>OFF</strong> (toggleable in the top bar, <strong>Log QSO</strong> modal, and <em>Settings &rarr; Tab 5</em>). Manual <strong>Log QSO</strong> submissions (and optional two-way interactive chat QSOs if Auto-Log is enabled) forward to Grid Buster (<code>POST /api/qso</code> with ADIF 3.1.4 <code>DYNAMIC</code> / <code>VARA HF</code>).</li>
        </ul>
      </details>

      <details class="help-section">
        <summary>7. Keyboard Shortcuts, Canned Macros &amp; Telemetry Legend</summary>
        <ul>
          <li><strong>Shortcuts:</strong> <kbd>Enter</kbd> Send P2P chat (<kbd>Shift+Enter</kbd> newline) | <kbd>Esc</kbd> Close open modal | <kbd>F1</kbd>–<kbd>F5</kbd> Insert canned messages into composer.</li>
          <li><strong>Auto-Away &amp; Alerts:</strong> Away mode automatically engages after 2 minutes without UI interaction and wakes immediately on any click or keypress. Toggle <strong>Sound</strong> chimes and browser <strong>Notify</strong> alerts in the top bar.</li>
          <li><strong>Macros:</strong> <code>&lt;CALL&gt;</code>, <code>&lt;NAME&gt;</code>, <code>&lt;QTH&gt;</code>, <code>&lt;LOC&gt;</code>, <code>&lt;RIG&gt;</code>, <code>&lt;PWR&gt;</code>, <code>&lt;ANT&gt;</code>, <code>&lt;HCALL&gt;</code>, <code>&lt;HNAME&gt;</code>, <code>&lt;SNR&gt;</code>, <code>&lt;UTCT&gt;</code>, <code>&lt;MYDT&gt;</code>, <code>&lt;FS&gt;</code>, <code>&lt;DISC&gt;</code>.</li>
          <li><strong>Single-PTT Ownership:</strong> Keep <em>Send PTT via rigctld</em> unchecked (<code>RIGCTLD_PTT_ENABLED=false</code>) when <code>xara</code> keys the radio directly via <code>--ptt rigctld:...</code> so both daemons never compete over PTT.</li>
          <li><strong>Telemetry:</strong> <code>xara: ONLINE (8300/8301/8100)</code> confirms all 3 modem TCP sockets; <code>rigctld: DRIFT</code> warns if the radio's front-panel mode/split changed externally (click <strong>Init Radio</strong> to re-condition).</li>
        </ul>
      </details>
    </div>
  `;
}

function filterHelpSections(query) {
  const q = String(query || "").trim().toLowerCase();
  document.querySelectorAll("#help-sections-list .help-section").forEach((det) => {
    const match = !q || det.textContent.toLowerCase().includes(q);
    det.classList.toggle("hidden", !match);
    if (q && match) det.open = true;
  });
}

function toggleAllHelpSections(expand) {
  document.querySelectorAll("#help-sections-list .help-section").forEach((det) => {
    det.open = Boolean(expand);
  });
}

// ============================================================================
// INITIALIZATION, KEYBOARD SHORTCUTS & WEBSOCKET LIVE UPDATES
// ============================================================================
window.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && activeModalId) {
    closeAllModals();
    return;
  }
  if (!activeModalId && /^F[1-5]$/.test(ev.key)) {
    const idx = parseInt(ev.key.slice(1), 10) - 1;
    if (appState.station?.canned_messages?.[idx]) {
      ev.preventDefault();
      insertCanned(String(idx));
    }
  }
});

function handleWsMessage(ev) {
  try {
    const msg = JSON.parse(ev.data);
    if (msg && msg.type === "telemetry_tick" && msg.data) {
      appState = msg.data;
      renderStatus(appState);
      return;
    }
    if (msg && msg.type === "interlock_update" && msg.data) {
      if (appState) {
        appState.interlock = msg.data;
      }
      renderInterlockTelemetry(msg.data);
      return;
    }
    if (msg && msg.type === "away_changed" && msg.data) {
      if (msg.data.status) {
        appState = msg.data.status;
        renderStatus(appState);
      } else {
        refreshAll();
      }
      return;
    }
    if (msg && msg.type === "session_connected" && msg.data) {
      const call = String(msg.data.callsign || "STATION").toUpperCase();
      const isPing = Boolean(msg.data.is_ping);
      const isIncoming = msg.data.direction === "incoming";
      if (!isPing) {
        selectedChatPartner = call;
        if (isIncoming) {
          playAlertChime("connect");
          showToast(`Incoming connection from ${call} (${msg.data.band || ""})!`);
          sendDesktopNotification(
            `Incoming XarAC connection from ${call}`,
            `Connected on ${(Number(msg.data.frequency_hz || 0) / 1e6).toFixed(6)} MHz (${msg.data.band || ""})`,
            call
          );
        } else {
          showToast(`Connected to ${call}`);
        }
        if (!activeModalId) {
          document.getElementById("chat-input")?.focus();
        }
      }
      refreshAll();
      return;
    }
    if (msg && msg.type === "session_disconnected" && msg.data) {
      const call = String(msg.data.callsign || "station").toUpperCase();
      if (!msg.data.is_ping) {
        showToast(`Disconnected from ${call}`);
      }
      refreshAll();
      return;
    }
    if (msg && msg.type === "chat_rx" && msg.data) {
      const fromCall = String(msg.data.sender_callsign || msg.data.callsign || "STATION").toUpperCase();
      const bodyTxt = String(msg.data.body || msg.data.entry || "");
      playAlertChime("chat");
      announceSr(`New P2P chat from ${fromCall}: ${bodyTxt}`);
      sendDesktopNotification(`XarAC chat from ${fromCall}`, bodyTxt, fromCall);
      if (selectedChatPartner === fromCall && !document.hidden && document.hasFocus()) {
        apiCall(`/api/station/conversations/${encodeURIComponent(fromCall)}/read`, "POST").catch(() => {});
      }
      refreshAll();
      return;
    }
    if (msg && (msg.type === "station_event" || msg.type === "station_read" || msg.type === "chat_tx")) {
      refreshAll();
      return;
    }
    if (msg && msg.type === "vmail_received" && msg.data) {
      const fromCall = msg.data.from_callsign || "station";
      const subj = msg.data.subject || "(No Subject)";
      playAlertChime("vmail");
      showToast(`New VMail from ${fromCall}: ${subj}`);
      sendDesktopNotification(`New VMail from ${fromCall}`, subj, String(fromCall).toUpperCase());
      refreshAll().then(() => {
        if (activeModalId === "modal-vmail" && !editingVmailGuid) {
          renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
        }
      });
      return;
    }
    if (msg && msg.type === "vmail_delivered" && msg.data) {
      const dest = msg.data.to_callsign || msg.data.recipient_email || "partner";
      showToast(`VMail delivered to ${dest}`);
      refreshAll().then(() => {
        if (activeModalId === "modal-vmail" && !editingVmailGuid) {
          renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
        }
      });
      return;
    }
    if (msg && (msg.type === "kiss_pathfinder" || msg.type === "kiss_pathfinder_resp")) {
      if (activeModalId === "modal-path") {
        refreshPathFinderTable();
      }
      return;
    }
    if (msg && msg.type === "qsy_update" && msg.data) {
      if (!appState.session) appState.session = {};
      appState.session.qsy_state = msg.data;
      if (!msg.data.active) {
        appState.session.pending_qsy_offer_hz = null;
        appState.session.pending_qsy_offer_direction = "";
      }
      renderQsyAndCountdownBanners(appState);
      return;
    }
    if (msg && msg.type === "qsy_accepted" && msg.data) {
      const lbl = msg.data.slot_label || `${((Number(msg.data.frequency_hz) || 0) / 1e6).toFixed(6)} MHz`;
      showToast(`QSY Complete — Moved to ${lbl}`);
      refreshAll();
      return;
    }
    if (msg && msg.type === "qsy_rejected" && msg.data) {
      showToast(`${msg.data.callsign || "Partner"} declined QSY (${msg.data.reason || "<QSYJ>"})`, "err");
      refreshAll();
      return;
    }
    if (msg && msg.type === "qsy_fallback" && msg.data) {
      const restored = ((Number(msg.data.restored_frequency_hz) || 0) / 1e6).toFixed(6);
      showToast(`QSY Fallback — no reply on new slot; returned to ${restored} MHz`, "err");
      refreshAll();
      return;
    }
    if (msg && msg.type === "ale_update" && msg.data) {
      if (!appState.scheduler) appState.scheduler = {};
      appState.scheduler.ale = msg.data;
      appState.scheduler.ale_active = Boolean(msg.data.active);
      renderAleBanner(msg.data);
      updateAleModalLiveState(msg.data);
      return;
    }
    if (msg && msg.type === "ale_finished" && msg.data) {
      const ale = msg.data.ale || {};
      const outcome = msg.data.outcome || ale.phase || "stopped";
      if (!appState.scheduler) appState.scheduler = {};
      appState.scheduler.ale = ale;
      appState.scheduler.ale_active = false;
      renderAleBanner(ale);
      updateAleModalLiveState(ale);
      if (outcome === "connected") {
        playAlertChime("connect");
        showToast(ale.message || `ALE connected to ${ale.target_callsign}!`);
        sendDesktopNotification(`ALE Connected: ${ale.target_callsign}`, ale.message || "Link established", ale.target_callsign || "");
      } else if (outcome === "beacon_found") {
        playAlertChime("chat");
        showToast(ale.message || `ALE heard ${ale.target_callsign} beacon!`);
        sendDesktopNotification(`ALE Beacon Heard: ${ale.target_callsign}`, ale.message || "Target beacon decoded", ale.target_callsign || "");
      } else if (outcome === "exhausted") {
        showToast(ale.message || `ALE finished — no response from ${ale.target_callsign}`, "err");
      } else if (outcome === "interrupted_incoming") {
        showToast(ale.message || "ALE paused for incoming connection");
      }
      refreshAll();
      return;
    }
    if (msg && msg.type === "vmail_auto_update" && msg.data) {
      appState.vmail_auto = msg.data;
      renderVmailAutoBanner(msg.data);
      if (activeModalId === "modal-vmail" && !editingVmailGuid && activeVmailFolderId === 3) {
        renderVmailModal(document.getElementById("modal-body"), activeVmailFolderId);
      }
      return;
    }
    if (msg && msg.type === "vmail_auto_pickup_complete" && msg.data) {
      const cnt = Number(msg.data.received_count || 0);
      const relay = msg.data.relay_callsign || "relay";
      if (cnt > 0) {
        playAlertChime("vmail");
        showToast(`Auto-picked up ${cnt} VMail(s) from ${relay}!`);
        sendDesktopNotification(`VMail Auto-Pickup: ${relay}`, `Received ${cnt} parked VMail(s)`, relay);
      }
      refreshAll();
      return;
    }
    if (msg && msg.type === "file_tx_streaming" && msg.data) {
      const fn = msg.data.filename || "file";
      const chunks = Number(msg.data.chunks || 0);
      showToast(`Partner ready (<SFRD>) — transmitting ${fn}${chunks ? ` (${chunks} packets)` : ""}...`);
      return;
    }
    if (msg && msg.type === "file_tx_complete" && msg.data) {
      const fn = msg.data.filename || "file";
      const sz = Number(msg.data.size || 0);
      showToast(`Delivered ${fn}${sz ? ` (${sz.toLocaleString()} B)` : ""} [SFOK]`);
      refreshAll();
      return;
    }
    if (msg && msg.type === "file_tx_failed" && msg.data) {
      const fn = msg.data.filename || "file";
      showToast(`File transfer failed/aborted: ${fn} (${msg.data.reason || "error"})`, "err");
      refreshAll();
      return;
    }
    if (msg && msg.type === "file_rx_complete" && msg.data) {
      const fn = msg.data.filename || "file";
      const sz = Number(msg.data.size || 0);
      playAlertChime("chat");
      showToast(`Received ${fn}${sz ? ` (${sz.toLocaleString()} B)` : ""}`);
      refreshAll();
      return;
    }
    if (msg && msg.type === "station_conversation_deleted" && msg.data) {
      const deletedCall = String(msg.data.partner_callsign || "").toUpperCase();
      if (msg.data.chat_counts) {
        appState.chat_counts = msg.data.chat_counts;
      }
      if (deletedCall && selectedChatPartner === deletedCall) {
        selectedChatPartner = null;
      }
      refreshAll();
      return;
    }
    if (msg && msg.type === "database_updated" && msg.data) {
      appState.database = { ...(appState.database || {}), ...msg.data };
      refreshAll();
      return;
    }
    if (msg && msg.type === "session_connect_failed" && msg.data) {
      const call = msg.data.callsign || "station";
      showToast(`Connect to ${call} failed — no response (DISCONNECTED)`, "err");
      refreshAll();
      return;
    }
  } catch (_err) {
    // Fallback to full refresh
  }
  refreshAll();
}

function scheduleWsReconnect() {
  if (wsReconnectTimer) return;
  const delay = wsReconnectDelayMs;
  wsReconnectDelayMs = Math.min(15000, wsReconnectDelayMs * 2);
  wsReconnectTimer = setTimeout(() => {
    wsReconnectTimer = null;
    connectWebSocket();
  }, delay);
}

function connectWebSocket() {
  if (wsConn && (wsConn.readyState === WebSocket.OPEN || wsConn.readyState === WebSocket.CONNECTING)) {
    return;
  }
  try {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
    wsConn = ws;
    ws.onopen = () => {
      if (wsReconnectTimer) {
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
      }
      wsReconnectDelayMs = 1000;
      if (wsHasConnectedOnce) {
        refreshAll();
      }
      wsHasConnectedOnce = true;
    };
    ws.onmessage = handleWsMessage;
    ws.onclose = () => {
      if (wsConn === ws) {
        wsConn = null;
      }
      scheduleWsReconnect();
    };
    ws.onerror = () => {
      try {
        ws.close();
      } catch {
        // Ignore close errors during teardown
      }
    };
  } catch (e) {
    console.warn("WebSocket connection failed; scheduling reconnect:", e);
    scheduleWsReconnect();
  }
}

window.addEventListener("DOMContentLoaded", () => {
  initPopoverHintFallbacks();
  initConfirmDeleteThreadDialog();
  initConfirmDbMigrateDialog();
  wireAccessibleHints(document);
  syncAlertToggleButtons();
  initAutoAwayTracker();
  const interlockPill = document.getElementById("interlock-status-pill");
  if (interlockPill) {
    interlockPill.addEventListener("click", openInterlockSettings);
  }
  const chatFeed = document.getElementById("chat-messages-feed");
  if (chatFeed) {
    chatFeed.addEventListener("scroll", () => {
      const nearBottom = chatFeed.scrollHeight - chatFeed.scrollTop - chatFeed.clientHeight < 60;
      chatUserScrolledUp = !nearBottom;
      const jumpBtn = document.getElementById("btn-chat-jump-bottom");
      if (jumpBtn && nearBottom) jumpBtn.classList.add("hidden");
    });
  }
  refreshAll();
  connectWebSocket();
});
