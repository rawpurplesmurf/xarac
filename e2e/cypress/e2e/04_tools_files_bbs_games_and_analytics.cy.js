describe("04 — Files, Image Shrinker, BBS, Inquire, Games, QSL & Analytics Modals", () => {
  beforeEach(() => {
    cy.visit("/");
    cy.get("#hdr-callsign").should("contain.text", "K7NGS");
  });

  it("exercises Files, Image Shrinker, BBS, Inquire, HamPlay Games, and QSL Card", () => {
    // Move to Slot +1 so file & game transfers are permitted off Calling Frequency
    cy.get("#slot-select").select("1");
    cy.get("#vfo-freq").should("contain.text", "14.105750 MHz");

    // File transfer modal
    cy.contains("button", "Send File").click();
    cy.get("#modal-title").should("contain.text", "FILE TRANSFER");
    cy.get("#file-upload-input").selectFile(
      {
        contents: Cypress.Buffer.from("Cypress sample text payload over VARA"),
        fileName: "cypress_note.txt",
        mimeType: "text/plain",
      },
      { force: true }
    );
    cy.contains("button", "Start File Transfer").click();
    cy.get("#toast-container").should("contain.text", "Offered cypress_note.txt");
    cy.contains("button", "Abort Active Transfer").click();
    cy.get(".modal-header button").click();

    // Image Shrinker modal
    cy.contains("button", "Image Shrinker").click();
    cy.get("#modal-title").should("contain.text", "IMAGE SHRINKER");
    cy.get("#shrink-file").selectFile(
      {
        contents: Cypress.Buffer.from("\x89PNG\r\n\x1a\n" + "A".repeat(2048)),
        fileName: "shack_photo.png",
        mimeType: "image/png",
      },
      { force: true }
    );
    cy.contains("button", "Preview Size").click();
    cy.get("#shrink-preview-box")
      .should("not.have.class", "hidden")
      .and("contain.text", "seconds")
      .and("not.contain.text", "undefined");
    cy.get(".modal-header button").click();

    // BBS modal — web upload, download link, and delete
    cy.contains("button", "BBS Files").click();
    cy.get("#modal-title").should("contain.text", "BULLETIN BOARD");
    cy.get("#modal-body").should("contain.text", "ares_bulletin.txt");
    cy.get("#bbs-upload-input").selectFile(
      {
        contents: Cypress.Buffer.from("Western WA XarAC Net Roster 2026\n"),
        fileName: "cypress_bbs_roster.txt",
        mimeType: "text/plain",
      },
      { force: true }
    );
    cy.get("#btn-bbs-upload").click();
    cy.get("#modal-body").should("contain.text", "cypress_bbs_roster.txt");
    cy.contains("tr", "cypress_bbs_roster.txt").contains("button", "Del").click();
    cy.get("#modal-body").should("not.contain.text", "cypress_bbs_roster.txt");
    cy.contains("button", "Query Remote BBS").click();
    cy.get("#toast-container").should("contain.text", "Requested remote BBS catalog");
    cy.get(".modal-header button").click();

    // Inquire / Peek modal
    cy.contains("button", "Inquire / Peek").click();
    cy.get("#modal-title").should("contain.text", "REMOTE INQUIRE");
    cy.contains("button", "Request Station Info").click();
    cy.get("#modal-backdrop").should("have.class", "hidden");

    // HamPlay Tic-Tac-Toe game modal
    cy.contains("button", "HamPlay Game").click();
    cy.get("#modal-title").should("contain.text", "HAMPLAY");
    cy.contains("button", "Invite Partner").click();
    cy.get("#modal-body").should("contain.text", "INVITING");
    cy.get(".game-cell").eq(4).click();
    cy.get(".game-cell").eq(4).should("have.text", "X");
    cy.contains("button", "Abort").click();
    cy.get("#modal-body").should("contain.text", "IDLE");
    cy.get(".modal-header button").click();

    // Visual SVG QSL Card Generator
    cy.contains("button", "QSL Card").click();
    cy.get("#modal-title").should("contain.text", "VISUAL QSL CARD");
    cy.contains("button", "Generate QSL Card").click();
    cy.get("#qsl-preview-box")
      .should("not.have.class", "hidden")
      .and("not.contain.text", "undefined");
    cy.get("#qsl-preview-box svg").should("exist");
    cy.get(".modal-header button").click();

    cy.contains("button", "Return CF").click();
  });

  it("exercises History Dossier, Path Analyzer, Map, Stats, Scheduler, ALE, Canned & Logbook", () => {
    // 5-Tab Callsign History Dossier
    cy.get("nav").contains("button", "History").click();
    cy.get("#modal-title").should("contain.text", "CALLSIGN HISTORY DOSSIER");
    cy.get("#hist-search-call").clear().type("KH7JF");
    cy.contains("button", "Lookup Callsign").click();
    cy.get("#contact-qth").should("have.value", "Ewa Beach, HI");
    cy.get('button[data-tabtarget="hist-tab-qsos"]').click();
    cy.get("#hist-tab-qsos").should("contain.text", "20m");
    cy.get('button[data-tabtarget="hist-tab-summary"]').click();
    cy.contains("button", "Save Contact Record").click();
    cy.get("#toast-container").should("contain.text", "Saved Contact Record for KH7JF");
    cy.get(".modal-header button").click();

    // Path Analyzer 24h UTC heatmap & Live RF Path Finder
    cy.get("nav").contains("button", "Path Analyzer").click();
    cy.get("#modal-body")
      .should("contain.text", "00:00 UTC")
      .and("contain.text", "23:00 UTC")
      .and("not.contain.text", "undefined");
    cy.get("#pf-target").clear().type("KH7JF");
    cy.contains("button", "Broadcast Path Finder").click();
    cy.get("#toast-container").should("contain.text", "Path Finder");
    cy.get(".modal-header button").click();

    // Interactive Leaflet Station & Propagation Map
    cy.get("nav").contains("button", "Map").click();
    cy.get("#modal-title").should("contain.text", "PROPAGATION MAP");
    cy.get("#xarac-leaflet-map.leaflet-container").should("exist");
    cy.get("#map-btn-basemap").should("contain.text", "Dark + Labels").click().should("contain.text", "Clean Dark");
    cy.get("#map-btn-paths").click();
    cy.get("#map-visible-summary").should("contain.text", "plotted");
    cy.contains("summary", "Station Directory Table").click();
    cy.get("#modal-body")
      .should("contain.text", "KH7JF")
      .and("contain.text", "BL01XH")
      .and("contain.text", "N8CMB")
      .and("contain.text", "km")
      .and("not.contain.text", "Aim Rotator");
    cy.get(".modal-header button").click();

    // Statistics KPI Dashboard
    cy.get("nav").contains("button", "Stats").click();
    cy.get("#modal-body")
      .should("contain.text", "20m")
      .and("contain.text", "1 QSOs")
      .and("not.contain.text", "[object Object]");
    cy.get(".modal-header button").click();

    // Auto-Band (PSKReporter), Allowed Bands & Multi-Band Scanner
    cy.get("nav").contains("button", "Auto-Band / Scan").click();
    cy.get("#modal-body")
      .should("contain.text", "PSKREPORTER CORRIDOR BAND SCORES")
      .and("contain.text", "ALLOWED")
      .and("contain.text", "LOCKED");
    cy.contains("button", "Start Multi-Band Scanner").click();
    cy.get("#modal-body").should("contain.text", "SCANNING ACTIVE");
    cy.contains("button", "Stop Scanner").click();
    cy.get("#modal-body").should("contain.text", "IDLE");
    cy.get(".modal-header button").click();

    // ALE Multi-Band Candidate Ranking & Passive Watch
    cy.get("nav").contains("button", "ALE").click();
    cy.get("#ale-call").clear().type("KH7JF");
    cy.contains("button", "Refresh Intel").click();
    cy.get("#modal-body").should("contain.text", "RANKED CANDIDATE BANDS FOR KH7JF").and("contain.text", "ALLOWED");
    cy.get("#ale-mode").select("passive_only");
    cy.contains("button", "Launch ALE Hunt").click();
    cy.get("#ale-banner").should("not.have.class", "hidden").and("contain.text", "KH7JF");
    cy.get("#ale-banner").contains("button", "Stop ALE").click();
    cy.get("#ale-banner").should("have.class", "hidden");

    // Canned Messages Editor
    cy.get("nav").contains("button", "Canned/Gestures").click();
    cy.get("#modal-title").should("contain.text", "CANNED MESSAGES");
    cy.contains("button", "Save Canned Messages").click();
    cy.get("#modal-backdrop").should("have.class", "hidden");

    // Manual QSO Logbook (Grid Buster -> Wavelog, no DX Spotter or PSTRotator)
    cy.contains("button", "Log QSO").click();
    cy.get("#log-call").clear().type("KL7QR");
    cy.contains("button", "Log QSO to Wavelog").click();
    cy.get("#modal-body")
      .should("contain.text", "KL7QR")
      .and("not.contain.text", "Send Telnet DX Spot")
      .and("not.contain.text", "PSTRotator");
    cy.get(".modal-header button").click();
  });
});
