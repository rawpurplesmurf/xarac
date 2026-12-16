describe("02 — P2P Session, Chat, Dual Queue & QSY Handover", () => {
  beforeEach(() => {
    cy.visit("/");
    cy.get("#hdr-callsign").should("contain.text", "K7NGS");
  });

  it("connects, sends canned & queued chat, edits/clears queue, reacts, and disconnects", () => {
    cy.get("#input-target-call").clear().type("W1AW");
    cy.get("#btn-connect").click();
    cy.get("#led-link").should("contain.text", "CONNECTING");

    // Canned message F1 insertion & send
    cy.get("#canned-quick-select").select("0");
    cy.get("#chat-input").should("contain.value", "<NAME>");
    cy.get(".btn-send").click();
    cy.get("#chat-messages-feed").should("contain.text", "Newington, CT");
    cy.get("#q-currently-sending").should("not.contain.text", "(Idle)");

    // Second message goes to IN QUEUE (Waiting)
    cy.get("#chat-input").type("Queued Cypress follow-up message");
    cy.get(".btn-send").click();
    cy.get("#q-in-queue").should("contain.text", "Queued Cypress follow-up message");

    // EDIT pulls message back into composer
    cy.contains("button", /^EDIT$/).click();
    cy.get("#chat-input").should("have.value", "Queued Cypress follow-up message");
    cy.get("#q-in-queue").should("contain.text", "(Empty)");

    // Re-queue, clear pending, then CLR (MAB) on CURRENTLY SENDING
    cy.get(".btn-send").click();
    cy.get("#q-in-queue").should("contain.text", "Queued Cypress follow-up message");
    cy.contains("button", /^CLR$/).click();
    cy.get("#q-in-queue").should("contain.text", "(Empty)");
    cy.contains("button", "CLR (MAB)").click();
    cy.get("#q-currently-sending").should("contain.text", "(Idle)");

    // Threaded reply badge & emoji reaction
    cy.get("#chat-messages-feed").contains("button", "↩").first().click();
    cy.get("#reply-badge").should("not.have.class", "hidden").click();
    cy.get("#reply-badge").should("have.class", "hidden");
    cy.get("#chat-messages-feed").contains("button", "👍").first().click();
    cy.get("#chat-messages-feed").should("contain.text", "👍");

    // Clear watermark & disconnect
    cy.contains("button", "Clear WM").click();
    cy.get("#toast-container").should("contain.text", "Clear Watermark");
    cy.contains("button", /^DISC$/).click();
    cy.get("#led-link").should("contain.text", "DISCONNECTED");
  });

  it("proposes <Q:+1> QSY via QSY + button and accepts via QSY banner", () => {
    cy.intercept("POST", "/api/qsy/request").as("qsyReq");
    cy.contains("button", "QSY +").click();
    cy.wait("@qsyReq").its("response.body").should((body) => {
      expect(body.wire).to.equal("<Q:+1>");
      expect(body.pending_qsy_offer_hz).to.equal(14105750);
    });

    cy.get("#qsy-invite-banner")
      .should("not.have.class", "hidden")
      .and("contain.text", "14.105750 MHz");
    cy.get("#qsy-invite-banner").contains("button", "Accept QSY").click();
    cy.get("#vfo-freq").should("contain.text", "14.105750 MHz");
    cy.get("#qsy-invite-banner").should("have.class", "hidden");

    // Return cleanly to CF
    cy.contains("button", "Return CF").click();
    cy.get("#vfo-freq").should("contain.text", "14.105000 MHz");
  });
});
