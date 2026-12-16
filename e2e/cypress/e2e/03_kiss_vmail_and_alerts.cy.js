describe("03 — Unconnected KISS, VMail Mailbox & Alerts", () => {
  beforeEach(() => {
    cy.visit("/");
    cy.get("#hdr-callsign").should("contain.text", "K7NGS");
  });

  it("transmits Beacon, EmComm Check-In, Call CQ Slot +1, and Broadcast", () => {
    cy.contains("button", "Send Beacon").click();
    cy.get("#toast-container").should("contain.text", "Transmitted Unconnected Beacon");

    cy.contains("button", "Check-In").click();
    cy.get("#toast-container").should("contain.text", "EmComm Check-In");

    // Call CQ modal -> auto-QSY Slot +1 + countdown banner -> Return CF Now
    cy.contains("button", "Call CQ (Slot)").click();
    cy.get("#modal-title").should("contain.text", "CALL CQ");
    cy.get("#cq-type").select("POTA");
    cy.get("#cq-freetext").type("US-3189");
    cy.contains("button", "Transmit CQ Frame").click();
    cy.get("#modal-backdrop").should("have.class", "hidden");
    cy.get("#vfo-freq").should("contain.text", "14.105750 MHz");
    cy.get("#countdown-banner").should("contain.text", "Waiting on Slot #1");
    cy.contains("button", "Return CF Now").click();
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");

    // Broadcast modal
    cy.contains("button", "Broadcast").click();
    cy.get("#modal-title").should("contain.text", "UNCONNECTED KISS BROADCAST");
    cy.get("#bcast-msg").type("Cypress unconnected broadcast verification");
    cy.contains("button", "Transmit Broadcast").click();
    cy.get("#toast-container").should("contain.text", "Broadcast sent");
    cy.get(".modal-header button").click();
  });

  it("manages VMail folders, Radiogram templates, and Alert archiving", () => {
    cy.get("nav").contains("button", "VMail").click();
    cy.get("#modal-title").should("contain.text", "VMAIL MAILBOX").and("not.contain.text", "PATH FINDER");
    cy.get("#pf-target").should("not.exist");
    cy.get("#modal-body").should("not.contain.text", "Path Finder");

    cy.get("#vm-tpl").select(1);
    cy.get("#vm-to").clear().type("W1AW");
    cy.get("#vm-subj").clear().type("Cypress Offline VMail Recording");
    cy.contains("button", "Queue in Outbox").click();
    cy.get("#modal-body").should("contain.text", "Cypress Offline VMail Recording");

    // Switch folder tabs (Sent -> Outbox)
    cy.get("#modal-body").contains("button", "Sent").click();
    cy.get("#modal-body").should("contain.text", "Sent (");
    cy.get("#modal-body").contains("button", "Outbox").click();
    cy.get("#modal-body").should("contain.text", "Cypress Offline VMail Recording");

    // Delete VMail cleanly
    cy.get("#modal-body").contains("button", "Delete").first().click();
    cy.get("#modal-body").should("not.contain.text", "Cypress Offline VMail Recording");
    cy.get(".modal-header button").click();

    // Alerts modal: update watched tags & archive seeded @ARES alert
    cy.get("nav").contains("button", "Alerts").click();
    cy.get("#modal-title").should("contain.text", "ALERT CENTER");
    cy.get("#modal-body").should("contain.text", "@ARES");
    cy.contains("button", "Save Alert Tags").click();
    cy.get("#toast-container").should("contain.text", "Updated watched Alert Tags");
    cy.get("#modal-body").contains("button", "Archive").first().click();
    cy.get("#modal-body").should("contain.text", "No active unarchived alerts");
    cy.get(".modal-header button").click();
  });
});
