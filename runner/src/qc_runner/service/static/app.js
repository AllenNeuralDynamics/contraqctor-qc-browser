// Progress polling while a run goes.
(function () {
  "use strict";

  var base = document.body.getAttribute("data-base") || "";

  // While a run goes (or the sessions are being read), poll the status every few seconds: update the headline, the
  // progress bar and the workers in place, and reload once the run ends or the sessions are ready. The page is built
  // with textContent and createElement only, never by parsing HTML built from data.
  var body = document.body;
  var platform = body.getAttribute("data-platform");
  var watch = body.getAttribute("data-watch");
  if (!platform || !watch) return;
  var progress = document.getElementById("progress");

  function number(value) {
    return Number(value).toLocaleString("en-US");
  }

  function plural(count, word) {
    return number(count) + " " + word + (count === 1 ? "" : "s");
  }

  // Same formats as views.duration and views.megabytes.
  function duration(seconds) {
    if (seconds === null || seconds === undefined) return "-";
    var total = Math.max(Math.floor(seconds), 0);
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    var two = function (value) { return (value < 10 ? "0" : "") + value; };
    return hours ? hours + ":" + two(minutes) + ":" + two(secs) : minutes + ":" + two(secs);
  }

  function megabytes(value) {
    if (value === null || value === undefined) return "-";
    return value < 1024 ? number(value) + " MB" : (value / 1024).toFixed(1) + " GB";
  }

  function cell(text, className) {
    var td = document.createElement("td");
    if (className) td.className = className;
    td.textContent = text;
    return td;
  }

  function showState(status) {
    var state = document.getElementById("state");
    if (!state || !status.state) return;
    state.className = "state " + (status.state_tone || "");
    state.textContent = status.state + ".";
  }

  function showProgress(status) {
    var bar = document.getElementById("progress-bar");
    var label = document.getElementById("progress-label");
    var cover = status.coverage;
    if (!cover || !cover.readable) return;
    if (bar) bar.style.width = (100 * cover.done / cover.readable).toFixed(1) + "%";
    if (label) {
      var text = number(cover.done) + " of " + plural(cover.readable, "session") + " this runner can read " +
        (cover.done === 1 ? "is" : "are") + " QC'd";
      var left = status.backlog ? status.backlog.sessions : 0;
      if (left) text += "; " + number(left) + " left" + (status.pace ? ", " + status.pace : "");
      label.textContent = text + ".";
    }
  }

  function showWorkers(running) {
    var rows = document.getElementById("workers-rows");
    if (!rows || !running || !running.workers) return;
    var fresh = document.createDocumentFragment();
    running.workers.forEach(function (worker) {
      var tr = document.createElement("tr");
      var first = document.createElement("td");
      var dot = document.createElement("span");
      dot.className = "dot" + (worker.session_id ? "" : " off");
      dot.setAttribute("aria-hidden", "true");
      first.appendChild(dot);
      first.appendChild(document.createTextNode(String(worker.slot)));
      tr.appendChild(first);
      if (worker.session_id) {
        tr.appendChild(cell(worker.session_id, "mono"));
        tr.appendChild(cell(duration(worker.seconds), "n"));
      } else {
        tr.appendChild(cell("Idle", "muted"));
        tr.appendChild(cell("", ""));
      }
      var peak = cell(megabytes(worker.last_peak_mb), "n");
      peak.title = "Peak memory of the last session this worker finished";
      tr.appendChild(peak);
      fresh.appendChild(tr);
    });
    rows.replaceChildren(fresh);
    var highest = document.getElementById("workers-peak");
    if (highest) {
      highest.textContent = running.peak_mb === null || running.peak_mb === undefined
        ? "" : "Highest peak of a session in this run: " + megabytes(running.peak_mb) + ".";
    }
  }

  function poll() {
    fetch(base + "/api/p/" + encodeURIComponent(platform) + "/status", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (status) {
        if (!status) return;
        if (watch === "run") {
          if (!status.running) { window.location.replace(window.location.pathname); return; }
          if (progress) progress.textContent = status.verdict;
          showState(status);
          showProgress(status);
          showWorkers(status.running);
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
