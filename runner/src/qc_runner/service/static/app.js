// Platform switcher, auto-saving notification toggles, and progress polling while a run goes.
(function () {
  "use strict";

  var base = document.body.getAttribute("data-base") || "";
  var select = document.getElementById("platform");
  if (select) {
    select.addEventListener("change", function () {
      window.location.href = base + "/p/" + encodeURIComponent(select.value);
    });
  }

  var toggles = document.getElementById("toggles");
  if (toggles) {
    toggles.addEventListener("change", function () {
      toggles.submit();
    });
  }

  // While a run goes (or the sessions are being read), poll the status every few seconds: update the progress in
  // place and reload once the run ends or the sessions are ready.
  var body = document.body;
  var platform = body.getAttribute("data-platform");
  var watch = body.getAttribute("data-watch");
  if (!platform || !watch) return;
  var progress = document.getElementById("progress");

  function poll() {
    fetch(base + "/api/p/" + encodeURIComponent(platform) + "/status", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (status) {
        if (!status) return;
        if (watch === "run") {
          if (!status.running) { window.location.replace(window.location.pathname); return; }
          if (progress) progress.textContent = status.verdict;
        } else if (watch === "stats" && (status.stats.ready || status.stats.error)) {
          window.location.replace(window.location.pathname + window.location.search.replace(/[?&]note=[^&]*/, ""));
          return;
        }
        window.setTimeout(poll, 4000);
      })
      .catch(function () { window.setTimeout(poll, 8000); });
  }
  window.setTimeout(poll, 4000);
})();
