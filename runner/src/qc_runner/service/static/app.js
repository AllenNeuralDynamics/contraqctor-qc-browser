// The pages' small script: the Copy buttons, and the live updates while a pass goes.
(function () {
  "use strict";

  // Copy buttons: data-copy names the element whose text is copied.
  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var source = document.getElementById(button.getAttribute("data-copy"));
      if (!source || !navigator.clipboard) return;
      navigator.clipboard.writeText(source.textContent).then(function () {
        button.textContent = "Copied";
        window.setTimeout(function () { button.textContent = "Copy"; }, 2000);
      });
    });
  });

  // While a pass goes (or the sessions are being read), poll the status every few seconds: update the progress and
  // the workers in place, and reload once the pass ends or the sessions are ready. When idle, the Overview checks less
  // often and reloads when a pass starts. The rows are built with textContent and createElement only, never by
  // parsing HTML built from data.
  var body = document.body;
  var base = body.getAttribute("data-base") || "";
  var platform = body.getAttribute("data-platform");
  var watch = body.getAttribute("data-watch");
  if (!platform || !watch) return;
  var every = watch === "idle" ? 15000 : 4000;

  function number(value) {
    return Number(value).toLocaleString("en-US");
  }

  // Same formats as views.duration and views.megabytes.
  function duration(seconds) {
    if (seconds === null || seconds === undefined) return "-";
    var total = Math.max(Math.floor(seconds), 0);
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    var two = function (value) { return (value < 10 ? "0" : "") + value; };
    return hours ? hours + "h" + two(minutes) + "m" + two(secs) + "s" : minutes + "m" + two(secs) + "s";
  }

  function megabytes(value) {
    if (value === null || value === undefined) return "-";
    return value < 1024 ? number(value) + " MB" : (value / 1024).toFixed(1) + " GB";
  }

  function span(text, className) {
    var element = document.createElement("span");
    if (className) element.className = className;
    element.textContent = text;
    return element;
  }

  function setText(id, text) {
    var element = document.getElementById(id);
    if (element) element.textContent = text;
  }

  function showProgress(status) {
    var cover = status.coverage;
    if (cover && cover.readable) {
      var bar = document.getElementById("progress-bar");
      if (bar) bar.style.width = (100 * cover.done / cover.readable).toFixed(1) + "%";
      setText("n-done", number(cover.done));
    }
    if (status.backlog) setText("n-left", number(status.backlog.sessions));
    setText("n-pace", status.pace || "");
  }

  function showWorkers(running) {
    var rows = document.getElementById("workers-rows");
    if (!rows || !running || !running.workers) return;
    var fresh = document.createDocumentFragment();
    running.workers.forEach(function (worker) {
      var row = document.createElement("div");
      row.className = "row";
      row.appendChild(span("worker " + worker.slot, "muted"));
      if (worker.session_id) {
        row.appendChild(span(worker.session_id, "mono"));
        row.appendChild(span(worker.acquired || "-", "muted"));
        row.appendChild(span(duration(worker.seconds), "mono"));
      } else {
        row.appendChild(span("idle", "muted"));
        row.appendChild(span(""));
        row.appendChild(span(""));
      }
      var memory = span("", "mem");
      memory.title = "Peak memory of the last session this worker finished";
      if (worker.memory_share !== null && worker.memory_share !== undefined) {
        var bar = span("", "bar");
        bar.setAttribute("aria-hidden", "true");
        var fill = span("");
        fill.style.width = Math.round(100 * worker.memory_share) + "%";
        bar.appendChild(fill);
        memory.appendChild(bar);
      }
      memory.appendChild(span(worker.last_peak_mb === null ? "" : "last " + megabytes(worker.last_peak_mb), "small muted"));
      row.appendChild(memory);
      fresh.appendChild(row);
    });
    rows.replaceChildren(fresh);
  }

  function reload() {
    window.location.replace(window.location.pathname + window.location.search.replace(/[?&]note=[^&]*/, ""));
  }

  function poll() {
    fetch(base + "/api/p/" + encodeURIComponent(platform) + "/status", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (status) {
        if (!status) return;
        if (watch === "run") {
          var run = document.getElementById("progress");
          var shown = run ? Number(run.getAttribute("data-run")) : null;
          if (!status.running || (shown && status.running.run_id !== shown)) { reload(); return; }
          showProgress(status);
          showWorkers(status.running);
        } else if (watch === "stats" && (status.stats.ready || status.stats.error)) {
          reload();
          return;
        } else if (watch === "idle" && status.running) {
          reload();
          return;
        }
        window.setTimeout(poll, every);
      })
      .catch(function () { window.setTimeout(poll, 2 * every); });
  }
  window.setTimeout(poll, every);
})();
