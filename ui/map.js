/* XarAC Interactive Tactical Station Map — Leaflet 1.9.4 + CARTO Dark/Voyager + Maidenhead Grid + Greyline + Great-Circle Arcs */
(function () {
  "use strict";

  const WORLD_BOUNDS = [
    [-85.051129, -180],
    [85.051129, 180],
  ];
  const CARTO_ATTRIBUTION =
    '&copy; <a href="https://carto.com/" target="_blank" rel="noopener">CARTO</a> &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>';
  const BASEMAP_ORDER = ["dark-labels", "dark", "voyager"];
  const DEG_TO_RAD = Math.PI / 180;
  const RAD_TO_DEG = 180 / Math.PI;

  let _cartoApiKey = "";
  let _map = null;
  let _tileLayer = null;
  let _gridLayer = null;
  let _greylineLayer = null;
  let _pathsLayer = null;
  let _hoverPathLayer = null;
  let _markersLayer = null;
  let _homeMarker = null;
  let _currentData = null;

  let _prefs = {
    basemap: _loadPref("xarac_map_style", "dark-labels"),
    showGrid: _loadPref("xarac_map_grid", "true") !== "false",
    showGreyline: _loadPref("xarac_map_greyline", "true") !== "false",
    showAllPaths: _loadPref("xarac_map_all_paths", "false") === "true",
    showRf: true,
    showQso: true,
    showPsk: true,
  };

  function _loadPref(key, fallback) {
    try {
      const v = localStorage.getItem(key);
      return v === null ? fallback : v;
    } catch (_e) {
      return fallback;
    }
  }

  function _savePref(key, val) {
    try {
      localStorage.setItem(key, String(val));
    } catch (_e) {
      // Ignore storage restrictions
    }
  }

  function _esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function snrColor(snr) {
    const n = Number(snr);
    if (!Number.isFinite(n)) return "#38bdf8";
    if (n >= 0) return "#10b981";
    if (n >= -6) return "#84cc16";
    if (n >= -12) return "#38bdf8";
    if (n >= -18) return "#f59e0b";
    return "#ec4899";
  }

  function _tileUrl(style) {
    const keyQuery = _cartoApiKey ? `?key=${encodeURIComponent(_cartoApiKey)}` : "";
    if (style === "dark") {
      return `https://{s}.basemaps.cartocdn.com/dark_nolabels/{z}/{x}/{y}{r}.png${keyQuery}`;
    }
    if (style === "voyager") {
      return `https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png${keyQuery}`;
    }
    return `https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png${keyQuery}`;
  }

  function setCartoApiKey(key) {
    const clean = typeof key === "string" ? key.trim() : "";
    if (clean === _cartoApiKey) return;
    _cartoApiKey = clean;
    if (_map) {
      _applyTileLayer();
    }
  }

  function _basemapLabel(style) {
    if (style === "dark") return "Clean Dark";
    if (style === "voyager") return "Light Map";
    return "Dark + Labels";
  }

  function normalizeLon(lon) {
    let l = lon;
    while (l > 180) l -= 360;
    while (l < -180) l += 360;
    return l;
  }

  /**
   * Spherical great-circle arc split cleanly across the +-180 antimeridian.
   */
  function buildGreatCircleSegments(lat1, lon1, lat2, lon2, numPoints = 40) {
    if (![lat1, lon1, lat2, lon2].every(Number.isFinite)) return [];
    const phi1 = lat1 * DEG_TO_RAD;
    const lam1 = normalizeLon(lon1) * DEG_TO_RAD;
    const phi2 = lat2 * DEG_TO_RAD;
    let lam2 = normalizeLon(lon2) * DEG_TO_RAD;

    const u1 = Math.cos(phi1) * Math.cos(lam1);
    const u2 = Math.cos(phi1) * Math.sin(lam1);
    const u3 = Math.sin(phi1);
    let v1 = Math.cos(phi2) * Math.cos(lam2);
    let v2 = Math.cos(phi2) * Math.sin(lam2);
    let v3 = Math.sin(phi2);

    let dot = Math.max(-1, Math.min(1, u1 * v1 + u2 * v2 + u3 * v3));
    let omega = Math.acos(dot);
    if (omega < 1e-5) {
      return [[[lat1, normalizeLon(lon1)], [lat2, normalizeLon(lon2)]]];
    }
    if (Math.PI - omega < 1e-3) {
      lam2 += 0.002;
      v1 = Math.cos(phi2) * Math.cos(lam2);
      v2 = Math.cos(phi2) * Math.sin(lam2);
      v3 = Math.sin(phi2);
      dot = Math.max(-1, Math.min(1, u1 * v1 + u2 * v2 + u3 * v3));
      omega = Math.acos(dot);
    }

    const sinOmega = Math.sin(omega);
    const steps = Math.max(8, Math.min(72, numPoints));
    const raw = [];
    for (let i = 0; i <= steps; i++) {
      const f = i / steps;
      const a = Math.sin((1 - f) * omega) / sinOmega;
      const b = Math.sin(f * omega) / sinOmega;
      const x = a * u1 + b * v1;
      const y = a * u2 + b * v2;
      const z = a * u3 + b * v3;
      raw.push([
        Number((Math.atan2(z, Math.sqrt(x * x + y * y)) * RAD_TO_DEG).toFixed(4)),
        Number((Math.atan2(y, x) * RAD_TO_DEG).toFixed(4)),
      ]);
    }

    const segments = [];
    let current = [raw[0]];
    for (let i = 1; i < raw.length; i++) {
      const [pLat, pLon] = raw[i - 1];
      const [cLat, cLon] = raw[i];
      const dLon = cLon - pLon;
      if (Math.abs(dLon) > 180) {
        if (dLon > 0) {
          const frac = (-180 - pLon) / (cLon - 360 - pLon || -1);
          const xLat = Number((pLat + frac * (cLat - pLat)).toFixed(4));
          current.push([xLat, -180]);
          segments.push(current);
          current = [[xLat, 180], [cLat, cLon]];
        } else {
          const frac = (180 - pLon) / (cLon + 360 - pLon || 1);
          const xLat = Number((pLat + frac * (cLat - pLat)).toFixed(4));
          current.push([xLat, 180]);
          segments.push(current);
          current = [[xLat, -180], [cLat, cLon]];
        }
      } else {
        current.push([cLat, cLon]);
      }
    }
    if (current.length >= 2) segments.push(current);
    return segments;
  }

  /**
   * Computes real-time UTC solar terminator curve & night-shadow polygon.
   */
  function computeSolarTerminator(utcDate = new Date()) {
    const jd = utcDate.getTime() / 86400000 + 2440587.5;
    const n = jd - 2451545.0;
    const meanLon = (((280.46 + 0.9856474 * n) % 360) + 360) % 360;
    const meanAnom = ((((357.528 + 0.9856003 * n) % 360) + 360) % 360) * DEG_TO_RAD;
    const eclLon = (meanLon + 1.915 * Math.sin(meanAnom) + 0.02 * Math.sin(2 * meanAnom)) * DEG_TO_RAD;
    const obliq = (23.439 - 0.0000004 * n) * DEG_TO_RAD;
    const decl = Math.asin(Math.max(-1, Math.min(1, Math.sin(obliq) * Math.sin(eclLon))));
    const ra = Math.atan2(Math.cos(obliq) * Math.sin(eclLon), Math.cos(eclLon));
    const gmstDeg = (((280.46061837 + 360.98564736629 * n) % 360) + 360) % 360;
    const subSolarLon = normalizeLon(ra * RAD_TO_DEG - gmstDeg) * DEG_TO_RAD;
    const tanDecl = Math.tan(decl);
    const safeTan = Math.abs(tanDecl) < 1e-4 ? (tanDecl >= 0 ? 1e-4 : -1e-4) : tanDecl;

    const curve = [];
    for (let lonDeg = -180; lonDeg <= 180; lonDeg += 3) {
      const latRad = Math.atan(-Math.cos(lonDeg * DEG_TO_RAD - subSolarLon) / safeTan);
      curve.push([Number((latRad * RAD_TO_DEG).toFixed(3)), lonDeg]);
    }
    const darkPole = decl >= 0 ? -85 : 85;
    const nightPolygon = [[darkPole, -180], ...curve, [darkPole, 180]];
    return { curve, nightPolygon };
  }

  function _applyTileLayer() {
    if (!_map) return;
    if (_tileLayer) _map.removeLayer(_tileLayer);
    _tileLayer = L.tileLayer(_tileUrl(_prefs.basemap), {
      attribution: CARTO_ATTRIBUTION,
      subdomains: "abcd",
      maxZoom: 18,
      noWrap: true,
      bounds: WORLD_BOUNDS,
    }).addTo(_map);
    const stage = document.getElementById("xarac-map-stage");
    if (stage) {
      stage.classList.toggle("is-light-map", _prefs.basemap === "voyager");
    }
    const btn = document.getElementById("map-btn-basemap");
    if (btn) btn.textContent = `Map: ${_basemapLabel(_prefs.basemap)}`;
  }

  function _renderMaidenheadGrid() {
    if (!_map || !_gridLayer) return;
    _gridLayer.clearLayers();
    if (!_prefs.showGrid) return;

    const zoom = _map.getZoom();
    const bounds = _map.getBounds();
    const dark = _prefs.basemap !== "voyager";
    const fieldColor = dark ? "rgba(148, 163, 184, 0.14)" : "rgba(71, 85, 105, 0.20)";
    const sqColor = dark ? "rgba(148, 163, 184, 0.09)" : "rgba(71, 85, 105, 0.14)";
    const labelColor = dark ? "rgba(148, 163, 184, 0.34)" : "rgba(51, 65, 85, 0.45)";

    const drawFields = zoom < 5;
    for (let lon = -180; lon <= 180; lon += 20) {
      if (drawFields || (lon >= bounds.getWest() - 20 && lon <= bounds.getEast() + 20)) {
        L.polyline([[-85, lon], [85, lon]], { color: fieldColor, weight: 0.9, interactive: false }).addTo(_gridLayer);
      }
    }
    for (let lat = -80; lat <= 80; lat += 10) {
      if (drawFields || (lat >= bounds.getSouth() - 10 && lat <= bounds.getNorth() + 10)) {
        L.polyline([[lat, -180], [lat, 180]], { color: fieldColor, weight: 0.9, interactive: false }).addTo(_gridLayer);
      }
    }

    if (drawFields) {
      for (let lon = -180; lon < 180; lon += 20) {
        for (let lat = -80; lat < 80; lat += 10) {
          const c1 = String.fromCharCode(65 + Math.floor((lon + 180) / 20));
          const c2 = String.fromCharCode(65 + Math.floor((lat + 90) / 10));
          L.marker([lat + 5, lon + 10], {
            interactive: false,
            icon: L.divIcon({
              className: "xarac-grid-label",
              html: `<span style="color:${labelColor};">${c1}${c2}</span>`,
              iconSize: [0, 0],
            }),
          }).addTo(_gridLayer);
        }
      }
    } else {
      const sWest = Math.max(-180, Math.floor(bounds.getWest() / 2) * 2);
      const sEast = Math.min(180, Math.ceil(bounds.getEast() / 2) * 2);
      const sSouth = Math.max(-85, Math.floor(bounds.getSouth()));
      const sNorth = Math.min(85, Math.ceil(bounds.getNorth()));
      for (let lon = sWest; lon <= sEast; lon += 2) {
        if (lon % 20 !== 0) {
          L.polyline([[-85, lon], [85, lon]], { color: sqColor, weight: 0.75, dashArray: "4 4", interactive: false }).addTo(_gridLayer);
        }
      }
      for (let lat = sSouth; lat <= sNorth; lat += 1) {
        if (lat % 10 !== 0) {
          L.polyline([[lat, -180], [lat, 180]], { color: sqColor, weight: 0.75, dashArray: "4 4", interactive: false }).addTo(_gridLayer);
        }
      }
      if (zoom >= 5 && (sEast - sWest) * (sNorth - sSouth) <= 800) {
        for (let lon = sWest; lon < sEast; lon += 2) {
          for (let lat = sSouth; lat < sNorth; lat += 1) {
            const c1 = String.fromCharCode(65 + Math.floor((lon + 180) / 20));
            const c2 = String.fromCharCode(65 + Math.floor((lat + 90) / 10));
            const n1 = Math.floor(((lon + 180) % 20) / 2);
            const n2 = Math.floor(((lat + 90) % 10) / 1);
            L.marker([lat + 0.5, lon + 1], {
              interactive: false,
              icon: L.divIcon({
                className: "xarac-grid-label",
                html: `<span style="color:${labelColor};">${c1}${c2}${n1}${n2}</span>`,
                iconSize: [0, 0],
              }),
            }).addTo(_gridLayer);
          }
        }
      }
    }
  }

  function _renderGreyline() {
    if (!_map || !_greylineLayer) return;
    _greylineLayer.clearLayers();
    if (!_prefs.showGreyline) return;
    const term = computeSolarTerminator(new Date());
    L.polygon(term.nightPolygon, {
      color: "transparent",
      fillColor: "#020617",
      fillOpacity: _prefs.basemap === "voyager" ? 0.22 : 0.34,
      interactive: false,
    }).addTo(_greylineLayer);
    L.polyline(term.curve, {
      color: "#f59e0b",
      weight: 1.3,
      opacity: 0.55,
      dashArray: "5 5",
      interactive: false,
    }).addTo(_greylineLayer);
  }

  function _drawArcInto(layerGroup, home, target, color, dashed, weight) {
    const segs = buildGreatCircleSegments(home.lat, home.lon, target.lat, target.lon, 36);
    segs.forEach((seg) => {
      L.polyline(seg, {
        color,
        weight,
        opacity: dashed ? 0.65 : 0.85,
        dashArray: dashed ? "5 5" : null,
        interactive: false,
      }).addTo(layerGroup);
    });
  }

  function _visibleItems() {
    if (!_currentData) return [];
    const rf = (_currentData.stations || []).filter((s) => {
      if (s.source === "QSO") return _prefs.showQso;
      return _prefs.showRf;
    });
    const psk = _prefs.showPsk ? _currentData.psk_spots || [] : [];
    return [...rf, ...psk];
  }

  function _renderStationsAndPaths() {
    if (!_map || !_markersLayer || !_pathsLayer || !_currentData) return;
    _markersLayer.clearLayers();
    _pathsLayer.clearLayers();
    if (_hoverPathLayer) _hoverPathLayer.clearLayers();

    const home = _currentData.home;
    if (_homeMarker) _map.removeLayer(_homeMarker);
    _homeMarker = L.marker([home.lat, home.lon], {
      icon: L.divIcon({
        className: "xarac-home-beacon-icon",
        html: `<div class="xarac-home-beacon" title="${_esc(home.callsign)} (${_esc(home.locator)})">
          <span class="xarac-home-ring"></span>
          <span class="xarac-home-core"></span>
        </div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12],
      }),
      zIndexOffset: 500,
    })
      .bindTooltip(`Home QTH: ${home.callsign} (${home.locator})`, { direction: "top" })
      .addTo(_map);

    const items = _visibleItems();
    items.forEach((st) => {
      const col = snrColor(st.snr);
      const isPsk = st.source === "PSK";
      const isQso = st.source === "QSO" || st.worked_qso;
      const isEmcomm = Boolean(st.is_emcomm);

      const borderCol = isEmcomm ? "#facc15" : isQso ? "#fbbf24" : isPsk ? "#38bdf8" : "#070b14";
      const marker = L.circleMarker([st.lat, st.lon], {
        radius: isPsk ? 6 : isQso ? 8 : 7,
        color: borderCol,
        weight: isQso || isEmcomm ? 2.4 : isPsk ? 2 : 1.5,
        fillColor: col,
        fillOpacity: isPsk ? 0.35 : 0.9,
      });

      const badges = [];
      if (st.source === "PSK") badges.push(`<span class="badge badge-info">PSK Corridor (${_esc(st.corridor_grid || "HOME")})</span>`);
      if (isQso) badges.push(`<span class="badge badge-ok">Logged QSO</span>`);
      if (st.vmail_parking_allowed) badges.push(`<span class="badge badge-info">VMail</span>`);
      if (st.is_bbs) badges.push(`<span class="badge badge-info">BBS</span>`);
      if (isEmcomm) badges.push(`<span class="badge badge-warn">EmComm</span>`);

      const snrSign = Number(st.snr) >= 0 ? `+${st.snr}` : `${st.snr}`;
      const slotNum = Number(st.slot) || 0;
      const safeCall = _esc(st.callsign);
      const safeBand = _esc(st.band || "20m");
      const popupHtml = `
        <div class="xarac-map-popup">
          <div class="xarac-map-popup-hdr">
            <strong>${safeCall}</strong>
            <span class="badge">${_esc(st.source || st.type)} · ${safeBand}</span>
          </div>
          <div class="xarac-map-popup-meta">
            <div>Grid: <strong>${_esc(st.locator)}</strong> | SNR: <strong style="color:${col};">${snrSign} dB</strong></div>
            <div>Path: <strong>${st.distance_km || 0} km</strong> (${st.distance_miles || 0} mi) · Azimuth <strong>${st.bearing_deg || 0}&deg;</strong></div>
            ${st.spotter ? `<div class="muted">Spotted via ${_esc(st.spotter)}</div>` : ""}
            ${st.time ? `<div class="muted">UTC: ${_esc(String(st.time).slice(0, 19).replace("T", " "))}</div>` : ""}
          </div>
          ${badges.length ? `<div class="xarac-map-popup-badges">${badges.join(" ")}</div>` : ""}
          <div class="xarac-map-popup-actions">
            ${isPsk ? `<button class="btn-xs btn-accent" onclick="mapTuneBand('${safeBand}')">Tune ${safeBand}</button>` : ""}
            <button class="btn-xs btn-primary" onclick="mapQuickConnect('${safeCall}', ${slotNum})">Connect</button>
            <button class="btn-xs" onclick="mapQuickPing('${safeCall}', ${slotNum})">Ping (-T)</button>
            <button class="btn-xs" onclick="openHistoryForCall('${safeCall}')">History</button>
          </div>
        </div>`;

      marker.bindTooltip(`${st.callsign} (${st.locator}) ${snrSign} dB [${st.band}]`, { direction: "top" });
      marker.bindPopup(popupHtml, { maxWidth: 310 });
      marker.on("mouseover", () => {
        if (!_hoverPathLayer) return;
        _hoverPathLayer.clearLayers();
        _drawArcInto(_hoverPathLayer, home, st, col, isPsk, 2.4);
      });
      marker.on("mouseout", () => {
        if (_hoverPathLayer) _hoverPathLayer.clearLayers();
      });
      marker.addTo(_markersLayer);

      if (_prefs.showAllPaths) {
        _drawArcInto(_pathsLayer, home, st, col, isPsk, isPsk ? 1.2 : 1.6);
      }
    });

    const countEl = document.getElementById("map-visible-summary");
    if (countEl) {
      const rfCnt = (_currentData.stations || []).filter((s) => s.source !== "QSO").length;
      const qsoCnt = (_currentData.stations || []).filter((s) => s.source === "QSO" || s.worked_qso).length;
      const pskCnt = (_currentData.psk_spots || []).length;
      countEl.textContent = `Showing ${items.length} plotted (${rfCnt} RF Heard · ${qsoCnt} QSOs · ${pskCnt} PSK Corridor)`;
    }
  }

  let _fitTimer = null;

  function _fitAllStations() {
    if (!_map || !_currentData) return;
    const pts = [[_currentData.home.lat, _currentData.home.lon]];
    _visibleItems().forEach((st) => pts.push([st.lat, st.lon]));
    if (pts.length > 1) {
      _map.fitBounds(L.latLngBounds(pts), { padding: [44, 44], maxZoom: 6, animate: false });
    } else {
      _map.setView([_currentData.home.lat, _currentData.home.lon], 4, { animate: false });
    }
  }

  function _resetView() {
    if (!_map || !_currentData) return;
    _map.setView([Math.max(15, Math.min(52, _currentData.home.lat - 6)), _currentData.home.lon * 0.72], 3, { animate: false });
  }

  function destroy() {
    if (_fitTimer) {
      clearTimeout(_fitTimer);
      _fitTimer = null;
    }
    if (_map) {
      try {
        _map.stop();
        _map.off();
        _map.remove();
      } catch (_e) {
        // Ignore teardown errors
      }
      _map = null;
      _tileLayer = null;
      _gridLayer = null;
      _greylineLayer = null;
      _pathsLayer = null;
      _hoverPathLayer = null;
      _markersLayer = null;
      _homeMarker = null;
    }
  }

  function render(containerId, data) {
    destroy();
    _currentData = data;
    if (typeof data?.carto_api_key === "string") {
      _cartoApiKey = data.carto_api_key.trim();
    }
    const el = document.getElementById(containerId);
    if (!el || typeof L === "undefined") return;

    const home = data.home || { lat: 41.71, lon: -72.73, callsign: "N0CALL", locator: "FN31pr" };
    _map = L.map(containerId, {
      center: [Math.max(15, Math.min(52, home.lat - 6)), home.lon * 0.72],
      zoom: 3,
      minZoom: 2,
      maxZoom: 16,
      maxBounds: WORLD_BOUNDS,
      maxBoundsViscosity: 0.9,
      preferCanvas: true,
      zoomAnimation: false,
      fadeAnimation: false,
      markerZoomAnimation: false,
    });

    _applyTileLayer();
    _greylineLayer = L.layerGroup().addTo(_map);
    _gridLayer = L.layerGroup().addTo(_map);
    _pathsLayer = L.layerGroup().addTo(_map);
    _hoverPathLayer = L.layerGroup().addTo(_map);
    _markersLayer = L.layerGroup().addTo(_map);

    _renderGreyline();
    _renderMaidenheadGrid();
    _renderStationsAndPaths();

    _map.on("moveend zoomend", _renderMaidenheadGrid);
    _fitTimer = setTimeout(() => {
      _fitTimer = null;
      if (_map) {
        _map.invalidateSize(false);
        if (_visibleItems().length > 0) _fitAllStations();
      }
    }, 80);
  }

  function cycleBasemap() {
    const idx = BASEMAP_ORDER.indexOf(_prefs.basemap);
    _prefs.basemap = BASEMAP_ORDER[(idx + 1) % BASEMAP_ORDER.length];
    _savePref("xarac_map_style", _prefs.basemap);
    _applyTileLayer();
    _renderGreyline();
    _renderMaidenheadGrid();
  }

  function toggleGrid() {
    _prefs.showGrid = !_prefs.showGrid;
    _savePref("xarac_map_grid", _prefs.showGrid);
    _renderMaidenheadGrid();
    return _prefs.showGrid;
  }

  function toggleGreyline() {
    _prefs.showGreyline = !_prefs.showGreyline;
    _savePref("xarac_map_greyline", _prefs.showGreyline);
    _renderGreyline();
    return _prefs.showGreyline;
  }

  function toggleAllPaths() {
    _prefs.showAllPaths = !_prefs.showAllPaths;
    _savePref("xarac_map_all_paths", _prefs.showAllPaths);
    _renderStationsAndPaths();
    return _prefs.showAllPaths;
  }

  function toggleLayer(layerKey) {
    if (layerKey === "rf") _prefs.showRf = !_prefs.showRf;
    if (layerKey === "qso") _prefs.showQso = !_prefs.showQso;
    if (layerKey === "psk") _prefs.showPsk = !_prefs.showPsk;
    _renderStationsAndPaths();
    return _prefs;
  }

  function getPrefs() {
    return { ..._prefs, basemapLabel: _basemapLabel(_prefs.basemap) };
  }

  window.XaracMap = {
    render,
    destroy,
    setCartoApiKey,
    cycleBasemap,
    toggleGrid,
    toggleGreyline,
    toggleAllPaths,
    toggleLayer,
    fitAll: _fitAllStations,
    resetView: _resetView,
    getPrefs,
    snrColor,
  };
})();
