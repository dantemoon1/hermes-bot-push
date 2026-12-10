// Nothing to show in the dashboard, which expects every plugin to register something.
(function () {
  var sdk = window.__HERMES_PLUGINS__;
  if (sdk && typeof sdk.register === "function") {
    sdk.register("hermes-bot-push", function HermesBotPush() { return null; });
  }
})();
