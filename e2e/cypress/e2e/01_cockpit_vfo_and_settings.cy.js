describe("01 — XarAC Cockpit, VFO Conditioning & 5-Tab Settings", () => {
  beforeEach(() => {
    cy.visit("/");
    cy.get("#hdr-callsign").should("contain.text", "K7NGS");
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");
  });

  it("hydrates cockpit telemetry, heard badges, header toggles, and DataStream views", () => {
    cy.get("#hdr-locator").should("contain.text", "CN86rx");
    cy.get("#vfo-cf-badge").should("contain.text", "ON CALLING FREQ");
    cy.get("#led-link").should("contain.text", "DISCONNECTED");

    cy.get("#heard-list")
      .should("contain.text", "KH7JF")
      .and("contain.text", "KD0REX")
      .and("contain.text", "W0TRM")
      .and("contain.text", "VMail")
      .and("contain.text", "BBS");

    cy.get("#broadcast-list").should("contain.text", "20m XarAC net check-ins open");

    // UI mode switcher with genuine layout differentiation
    cy.get('button[data-uimode="Simple"]').click().should("have.class", "active");
    cy.get("body").should("have.attr", "data-ui-mode", "Simple");
    cy.contains("nav button", "Path Analyzer").should("not.be.visible");
    cy.get("#emcomm-mode-banner").should("not.be.visible");

    cy.get('button[data-uimode="EmComm"]').click().should("have.class", "active");
    cy.get("body").should("have.attr", "data-ui-mode", "EmComm");
    cy.get("#emcomm-mode-banner").should("be.visible").and("contain.text", "EMCOMM TACTICAL MODE");
    cy.get("#chk-emcomm-filter").check({ force: true });
    cy.get("#heard-list").should("contain.text", "KD0REX").and("not.contain.text", "KH7JF");
    cy.get("#chk-emcomm-filter").uncheck({ force: true });
    cy.contains("button", "Insert EmComm SITREP").click();
    cy.get("#chat-input").should("contain.value", "EMCOMM SITREP de <CALL>").clear();

    cy.get('button[data-uimode="Advanced"]').click().should("have.class", "active");
    cy.get("body").should("have.attr", "data-ui-mode", "Advanced");
    cy.contains("nav button", "Path Analyzer").should("be.visible");

    // In-UI ? Help modal & topic search + ? toggletip
    cy.get('button[popovertarget="tip-autoband"]').click();
    cy.get("#tip-autoband").should("be.visible").and("contain.text", "Allowed Bands");
    cy.get(".brand-badge").click({ force: true });

    cy.get("nav").contains("button", "Help").click();
    cy.get("#modal-title").should("contain.text", "OPERATOR HELP");
    cy.get("#help-search-input").type("Postfix");
    cy.get("#help-sections-list .help-section:not(.hidden)").should("contain.text", "Postfix");
    cy.get("#help-search-input").clear();
    cy.contains("button", "Expand All").click();
    cy.get(".modal-header button").click();

    // Away & PTT Disabled safety toggles
    cy.get("#btn-away").click().should("contain.text", "Away: ON");
    cy.get("#btn-away").click().should("contain.text", "Away: OFF");
    cy.get("#btn-ptt-disable").click().should("contain.text", "PTT Disabled: ON");
    cy.get("#btn-ptt-disable").click().should("contain.text", "PTT Disabled: OFF");

    // Chat Bubbles <-> Classic terminal view toggle & on-demand DataStream modal
    cy.get("#btn-chat-classic").click();
    cy.get("#chat-messages-classic").should("not.have.class", "hidden");
    cy.get("#chat-messages-feed").should("have.class", "hidden");
    cy.get("#btn-chat-classic").click();
    cy.get("#chat-messages-feed").should("not.have.class", "hidden");

    cy.get("#btn-nav-datastream").click();
    cy.get("#modal-title").should("contain.text", "DATASTREAM");
    cy.get(".modal-header button").click();
  });

  it("drives Band selector, Auto Band checkbox, Slot tuning, Init Radio, Slot Sniffer & Return CF", () => {
    // Auto-Band checkbox defaults OFF, toggles cleanly ON/OFF
    cy.get("#chk-autoband").should("not.be.checked").check({ force: true });
    cy.get("#autoband-status-pill").should("contain.text", "Auto-Band: ON");
    cy.get("#chk-autoband").uncheck({ force: true });
    cy.get("#autoband-status-pill").should("contain.text", "Auto-Band: OFF");

    cy.get("#band-select").select("40m");
    cy.get("#vfo-freq").should("contain.text", "7.105000 MHz");
    cy.get("#band-select").select("20m");
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");

    cy.get("#slot-select").select("2");
    cy.get("#vfo-freq").should("contain.text", "14.106500 MHz");
    cy.get("#vfo-cf-badge").should("contain.text", "WORKING FREQ");

    cy.contains("button", "Return CF").click();
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");
    cy.get("#vfo-cf-badge").should("contain.text", "ON CALLING FREQ");

    cy.contains("button", "Init Radio").click();
    cy.get("#toast-container").should("contain.text", "Radio conditioned");

    // Hold Slot Sniffer mousedown/mouseup
    cy.contains("button", "Hold Slot Sniffer").trigger("mousedown");
    cy.get("#vfo-freq").should("contain.text", "14.105750 MHz");
    cy.contains("button", "Hold Slot Sniffer").trigger("mouseup");
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");
  });

  it("navigates all 5 Settings tabs, verifies Postfix/AI/Grid Buster cleanup, and persists across reload", () => {
    cy.contains("button", "Settings").click();
    cy.get("#modal-title").should("contain.text", "SETTINGS");

    cy.get('button[data-tabtarget="cfg-tab-rig"]').click();
    cy.get("#cfg-tab-rig").should("have.class", "active");
    cy.get("#cfg-rigctld_ptt_enabled").should("not.be.checked");

    cy.get('button[data-tabtarget="cfg-tab-modem"]').click();
    cy.get("#cfg-tab-modem").should("have.class", "active");

    cy.get('button[data-tabtarget="cfg-tab-slots"]').click();
    cy.get("#cfg-tab-slots").should("have.class", "active");

    cy.get('button[data-tabtarget="cfg-tab-integrations"]').click();
    cy.get("#cfg-tab-integrations").should("have.class", "active");
    cy.get("#cfg-smtp_host").should("have.value", "localhost");
    cy.get("#cfg-ai_model_name").should("have.value", "qwen3.5:0.8b");
    cy.get("#cfg-grid_buster_url").should("exist");
    cy.get("#cfg-cluster_enabled").should("exist");
    cy.get("#cfg-adif_udp_host").should("not.exist");
    cy.get("#cfg-dx_cluster_host").should("not.exist");
    cy.get("#cfg-pstrotator_host").should("not.exist");

    cy.get('button[data-tabtarget="cfg-tab-database"]').click();
    cy.get("#cfg-tab-database").should("have.class", "active");
    cy.get("#db-status-summary").should("contain.text", "SQLite");
    cy.get("#db-backend-mysql").check();
    cy.get("#btn-db-use-rig-prefix").click();
    cy.get("#db-prefix-preview").should("contain.text", "qso");
    cy.get("#db-backend-sqlite").check();

    cy.get('button[data-tabtarget="cfg-tab-station"]').click();
    cy.get("#cfg-qth").clear().type("Newington, CT (Cypress Verified)");
    cy.contains("button", "Save Settings").click();
    cy.get("#modal-backdrop").should("have.class", "hidden");

    cy.reload();
    cy.contains("button", "Settings").click();
    cy.get("#cfg-qth").should("have.value", "Newington, CT (Cypress Verified)");
    cy.get(".modal-header button").click();
    cy.get("#modal-backdrop").should("have.class", "hidden");
  });
});
