module.exports = {
  allowCypressEnv: false,
  video: true,
  videoCompression: 32,
  videosFolder: "cypress/videos",
  screenshotsFolder: "cypress/screenshots",
  screenshotOnRunFailure: true,
  viewportWidth: 1440,
  viewportHeight: 900,
  defaultCommandTimeout: 8000,
  e2e: {
    baseUrl: process.env.XARAC_BASE_URL || "http://127.0.0.1:8198",
    supportFile: false,
    specPattern: "cypress/e2e/**/*.cy.js",
    chromeWebSecurity: false,
  },
};
