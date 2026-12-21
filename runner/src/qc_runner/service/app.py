"""The web service: the status page of the deployment's platform (its headline, progress, workers, missing and
flagged sessions, the daily Teams report's preview with "Send a test", recent runs, versions and settings), run detail
pages, the Run now / Retry / Pause buttons, and a JSON API with the same data.

There is no login: it is for the internal network only. Every POST checks that it comes from the same origin and
carries the form token of the page.
"""

import asyncio
import datetime
import hmac
import json
import logging
import math
import os
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from qc_runner import config as env
from qc_runner.config import Config, deployment_platform
from qc_runner.platforms import PLATFORMS_FILE_ENV, ConfigError, Platform, config_path, load_platforms
from qc_runner.runner_errors import flagged, read_runner_errors
from qc_runner.service import views
from qc_runner.service.events import Events
from qc_runner.service.mcp_server import create_mcp
from qc_runner.service.mcp_tools import Tools
from qc_runner.service.notify import Notifier
from qc_runner.service.pins import Pins, runner_pins
from qc_runner.service.report import (
    IN_QUEUE,
    PAUSED,
    VERSIONS_BASELINE,
    WAITING,
    Reporter,
    known_versions,
    missing_sessions,
)
from qc_runner.service.runs import (
    LAST_CHECKED,
    Busy,
    NothingToRetry,
    Paused,
    RunManager,
    Scheduler,
    left_running_note,
    lock_holder,
)
from qc_runner.service.stats import (
    Snapshot,
    Snapshots,
    backlog,
    coverage,
    load_snapshot,
    older_runner,
    version_buckets,
)
from qc_runner.service.store import MANUAL, RETRY, RUNNING, STOPPED, Store, now

logger = logging.getLogger(__name__)

HERE = Path(__file__).parent
BACKLOG_ON_PAGE = 50
MISSING_ON_PAGE = 50
BACKLOG_PER_PAGE = 100
RUNS_ON_PAGE = 20
DEFAULT_BROWSER_URL = "https://allenneuraldynamics.github.io/contraqctor-qc-browser/"
NOTES = {
    "started": "Run started.",
    "retry-started": "Retry started.",
    "busy": "A run is going; wait for it to end.",
    "nothing-to-retry": "The last run left nothing to retry.",
    "not-started": "The run did not start; see Recent runs.",
    "queued": "Queued for the next run.",
    "test-sent": "Test report sent.",
    "test-failed": "The test report could not be sent; see the channel line.",
    "test-no-data": "The test report could not be made: the sessions could not be read yet.",
    "paused": "Paused: no run starts until it is resumed. The daily report is still sent.",
    "resumed": "Resumed: the automatic passes start again.",
    "flagged-retry-started": "Retry of the flagged sessions started; each is flagged again only after 4 more failures.",
    "not-flagged": "That session is not flagged (any more).",
    "notifications-on": "Teams notifications on: the next daily report covers the problems from now on.",
    "notifications-off": "Teams notifications off: the daily report is still evaluated, nothing is sent.",
}


@dataclass
class Settings:
    """How the service runs. The platform registry holds what the platform is (it must list one); ``config`` (from
    the environment, see :mod:`qc_runner.config`) gives its deployment values. Without ``config`` the registry's
    platforms are used as they are (tests)."""

    platforms_path: Path | None = None
    config: Config | None = None
    data_dir: Path = Path("qc-runner-service")
    dry_run: bool = False
    scheduler: bool = True
    timezone: str | datetime.tzinfo | None = None
    """The zone of the "local day" (the report time's): an IANA name or a tzinfo; None for the system's."""
    interval_minutes: int | None = 15
    """Minutes between the starts of two automatic passes; None for none."""
    stats_ttl: datetime.timedelta = datetime.timedelta(minutes=5)
    public_url: str | None = None
    base_path: str = ""
    """URL prefix the app is served under (\"\" or \"/prefix\"); the proxy does not strip it."""
    browser_url: str = DEFAULT_BROWSER_URL
    allowed_hosts: tuple[str, ...] = ()
    """Host names the service answers to, besides 127.0.0.1, localhost, ::1 and the ``public_url`` host."""
    report_time: str = "08:00"
    """When the daily report is due (HH:MM in ``timezone``)."""

    def check(self) -> None:
        """Raises :class:`ConfigError` if the public URL does not reach the app: its path must be the base path
        (the links of the daily report are built from it)."""
        if not self.public_url:
            return
        path = urlsplit(self.public_url).path.rstrip("/")
        if path != self.base_path:
            raise ConfigError(
                f"QC_RUNNER_PUBLIC_URL (or --public-url) must end with the base path {self.base_path or '/'!r} "
                f"(QC_RUNNER_BASE_PATH), as the proxy does not strip it; its path is {path or '/'!r}. "
                f"For example {self.public_url.rstrip('/').removesuffix(path)}{self.base_path}"
            )

    def trusted_hosts(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost", "::1", *(host.lower() for host in self.allowed_hosts)}
        if self.public_url:
            name = urlsplit(self.public_url).hostname
            if name:
                hosts.add(name.lower())
        return hosts


class Service:
    """Everything the routes use, built once per app."""

    def __init__(
        self,
        settings: Settings,
        *,
        platforms: dict[str, Platform] | None = None,
        loader: Any = load_snapshot,
        popen: Any = None,
        lock_check: Any = lock_holder,
        notifiers: dict[str, Notifier] | None = None,
        pins: Any = runner_pins,
    ):
        self.settings = settings
        self.platforms_path = config_path(settings.platforms_path)
        if platforms is None:
            platforms = load_platforms(self.platforms_path)
            if settings.config is not None:
                platform = deployment_platform(settings.config, platforms)
                platforms = {platform.id: platform}
        self.platforms = platforms
        tz = ZoneInfo(settings.timezone) if isinstance(settings.timezone, str) else settings.timezone
        self.clock = views.Clock(tz)
        self.store = Store(Path(settings.data_dir) / "state.sqlite")
        for run in self.store.runs_with_status(RUNNING):
            note = left_running_note(run.pid)
            self.store.update_run(run.id, status=STOPPED, ended=now(), note=note)
            logger.warning("Run %d of %s was left going by a previous service: %s", run.id, run.platform, note)
        self.events = Events(self.store, self.platforms, notifiers)
        self.snapshots = Snapshots(self.platforms, settings.stats_ttl, loader, self._on_snapshot)
        extra = {"popen": popen} if popen is not None else {}
        self.manager = RunManager(
            self.store,
            self.platforms,
            self.snapshots,
            data_dir=Path(settings.data_dir),
            platforms_path=self.platforms_path,
            dry_run=settings.dry_run,
            max_runtime_hours=settings.config.max_runtime_hours if settings.config is not None else None,
            worker_memory_gb=settings.config.worker_memory_gb if settings.config is not None else None,
            lock_check=lock_check,
            **extra,
        )
        self.manager.prune()  # runs older than RUNS_KEPT, with their files (also after each run)
        self.pins_of = pins
        self.reporter = Reporter(
            self.store,
            self.platforms,
            self.events,
            self.snapshots,
            report_time=settings.report_time,
            tz=self.clock.tz,
            pins=self.pins,
            link=self.link,
            viewer_url=lambda platform: platform.viewer_url or settings.browser_url,
        )
        every = datetime.timedelta(minutes=settings.interval_minutes) if settings.interval_minutes else None
        self.scheduler = Scheduler(self.manager, self.platforms, every=every, tz=self.clock.tz, reporter=self.reporter)
        token = self.store.setting("*", "csrf")
        if token is None:
            token = secrets.token_urlsafe(32)
            self.store.set_setting("*", "csrf", token)
        self.csrf_token = token

    def platform(self, platform_id: str) -> Platform:
        if platform_id not in self.platforms:
            raise HTTPException(404, f"No platform {platform_id!r}.")
        return self.platforms[platform_id]

    def pins(self, platform: Platform) -> Pins:
        return self.pins_of(platform)

    def link(self, platform_id: str, run_id: int | None = None) -> str | None:
        base = self.settings.public_url
        if not base:
            return None
        base = base.rstrip("/")
        return f"{base}/p/{platform_id}/runs/{run_id}" if run_id is not None else f"{base}/p/{platform_id}"

    def _on_snapshot(self, platform: Platform, snapshot: Snapshot) -> None:
        """After each load: drop the re-run queue entries that were re-run, and record the versions first seen as
        known (the daily report lists the versions that arrive later)."""
        if snapshot.error is not None:
            return
        queued = self.store.queued(platform.id)
        rerun = [
            session_id
            for session_id, queued_at in queued.items()
            if (cached := snapshot.cache.get(session_id)) is not None
            and cached.created is not None
            and cached.created > queued_at
        ]
        if rerun:
            self.store.dequeue(platform.id, rerun)
        if self.store.setting(platform.id, VERSIONS_BASELINE) != "1":
            # The versions seen the first time are the baseline: only the ones that arrive later are news. A version
            # counts as reported once a daily report listing it was sent.
            self.store.add_notified_versions(platform.id, known_versions(snapshot))
            self.store.set_setting(platform.id, VERSIONS_BASELINE, "1")

    # The data of the pages and of the API.

    def stats(self, platform: Platform) -> dict[str, Any]:
        snapshot = self.snapshots.get(platform.id)
        ready = snapshot is not None and snapshot.error is None
        return {
            "snapshot": snapshot if ready else None,
            "ready": ready,
            "loading": self.snapshots.loading(platform.id),
            "updated": snapshot.loaded if snapshot is not None else None,
            "error": snapshot.error if snapshot is not None else None,
        }

    def backlog(self, platform: Platform, snapshot: Snapshot) -> list:
        return backlog(
            platform,
            snapshot,
            queued=self.store.queued(platform.id),
            failing=self.manager.retry_ids(platform.id),
        )

    def status(self, platform: Platform) -> dict[str, Any]:
        stats = self.stats(platform)
        items = self.backlog(platform, stats["snapshot"]) if stats["ready"] else None
        progress = self.manager.progress(platform.id)
        last = self.store.last_run(platform.id)
        if progress is None and last is not None and last.status == "running":
            last = None
        if progress is not None:
            last = self.store.last_run(platform.id, completed=True)
        next_run = self.scheduler.due(platform.id) if self.settings.scheduler else None
        if next_run is not None and progress is not None:
            next_run = None  # the next pass waits for this one
        checked = self.store.setting(platform.id, LAST_CHECKED)
        last_checked = datetime.datetime.fromisoformat(checked) if checked else None
        waiting = len(items) if items is not None else None
        parts = views.verdict(waiting, last, progress, self.clock, stats["error"])
        paused = self.store.paused(platform.id)
        pace = None
        if progress is not None and waiting:
            active = self.manager.active(platform.id)
            if active is not None:
                pace = views.pace(waiting, progress["done"], now() - active.started)
        snapshot = stats["snapshot"]
        return {
            "stats": stats,
            "items": items,
            "progress": progress,
            "last": last,
            "next_run": next_run,
            "last_checked": last_checked,
            "verdict": parts,
            "sub": views.sub_line(last, next_run, self.clock, last_checked),
            "retry_ids": self.manager.retry_ids(platform.id),
            "flagged": self.flagged(platform, stats["snapshot"]) if stats["ready"] else [],
            "pins": self.pins(platform),
            "paused": paused,
            "state": views.state(waiting, last, progress, paused is not None, stats["error"]),
            "pace": pace,
            "coverage": coverage(platform, snapshot) if snapshot is not None else None,
            "missing": missing_sessions(platform, snapshot, self.store, self.clock.now())
            if snapshot is not None
            else [],
            "workers": self.manager.workers(platform.id),
        }

    def flagged(self, platform: Platform, snapshot: Snapshot) -> list[dict[str, Any]]:
        """The sessions flagged after repeated runner errors (never retried automatically), newest failure first."""
        acquired = {row.session_id: row.date for row in snapshot.rows if row.date is not None}
        notifier = self.events.notifier(platform.id)
        items = [
            {
                "session_id": session_id,
                "acquired": acquired.get(session_id),
                "attempts": entry.attempts,
                "last": entry.last,
                "reason": notifier.scrub(entry.reason),
            }
            for session_id, entry in snapshot.flagged.items()
        ]
        oldest = datetime.datetime.min.replace(tzinfo=datetime.UTC)
        return sorted(items, key=lambda item: (item["last"] or oldest, item["session_id"]), reverse=True)

    def versions(self, platform: Platform, snapshot: Snapshot) -> dict[str, Any]:
        pins = self.pins(platform)
        older = older_runner(platform, snapshot, pins.contraqctor_version)
        queued = self.store.queued(platform.id)
        return {
            "buckets": version_buckets(platform, snapshot, own_minor=pins.own_minor),
            "older": older,
            "older_queued": sum(session_id in queued for session_id in older.session_ids),
            "queued": len(queued),
        }

    def report_preview(self, platform: Platform, snapshot: Snapshot | None) -> Any:
        """Today's daily report as it would be sent now (the card), or None while the sessions cannot be read."""
        if snapshot is None:
            return None
        try:
            report = self.reporter.build(platform.id, now(), snapshot)
            return self.reporter.message(report) if report is not None else None
        except Exception:
            logger.exception("Could not make the preview of the daily report of %s.", platform.id)
            return None

    def mcp_url(self, request: Request) -> str:
        """The MCP endpoint's address: under the public URL when there is one, else as this page was reached."""
        if self.settings.public_url:
            return f"{self.settings.public_url.rstrip('/')}/mcp"
        return f"{str(request.base_url).rstrip('/')}{self.settings.base_path}/mcp"

    def effective_settings(self, platform: Platform, environ: Any = None) -> list[dict[str, str]]:
        """The configuration in effect, by variable: each value as the service uses it, marked ``(default)`` or
        ``(registry)`` when the variable is not set and the value comes from the defaults or the platform registry.
        The Teams webhook is only said to be set or not; the metadata query is shown as JSON (not a secret), but
        only here, never in an error."""
        environ = os.environ if environ is None else environ
        config = self.settings.config or Config()
        notifier = self.events.notifier(platform.id)
        interval = self.settings.interval_minutes
        report_time = self.settings.config.report_time.text if self.settings.config else self.settings.report_time
        query = json.dumps(platform.query_filter, separators=(",", ":")) if platform.query_filter else "-"

        def value(name: str, text: str, source: str = "default") -> str:
            return text if (environ.get(name) or "").strip() else f"{text} ({source})"

        rows = [
            (
                PLATFORMS_FILE_ENV,
                value(PLATFORMS_FILE_ENV, str(self.platforms_path), "packaged"),
                f"platform {platform.id} ({platform.name})",
            ),
            (env.OUTPUT, value(env.OUTPUT, platform.output, "registry"), "results and the cache"),
            (
                env.WORKERS,
                value(env.WORKERS, str(self.manager.workers(platform.id)), "registry"),
                "sessions processed at once",
            ),
            (env.QUERY, value(env.QUERY, query, "registry"), "the metadata-DB filter that finds the sessions"),
            (
                env.INTERVAL_MINUTES,
                value(env.INTERVAL_MINUTES, f"{interval}") if interval else "off",
                "minutes between the starts of two passes" if interval else "no automatic pass",
            ),
            (
                env.MAX_RUNTIME_HOURS,
                value(env.MAX_RUNTIME_HOURS, f"{config.max_runtime_hours:g}"),
                "a pass starts no new session after this many hours",
            ),
            (
                env.REPORT_TIME,
                value(env.REPORT_TIME, report_time),
                "when the daily report is due; its zone is the local day",
            ),
            (env.TEAMS_WEBHOOK, "set" if notifier.configured else "not set", "a secret: never shown"),
            (
                env.VIEWER_URL,
                value(env.VIEWER_URL, platform.viewer_url or self.settings.browser_url, "registry or default"),
                "",
            ),
            (env.PUBLIC_URL, self.settings.public_url or "not set", "links in the daily report"),
            (env.BASE_PATH, self.settings.base_path or "not set (served at /)", ""),
            (
                env.WORKER_MEMORY_GB,
                value(env.WORKER_MEMORY_GB, f"{config.worker_memory_gb:g}"),
                "per-session memory cap, in GB",
            ),
            (
                env.MOUNT_MEMORY_MB,
                value(env.MOUNT_MEMORY_MB, f"{config.mount_memory_mb}"),
                "mount-s3 memory target, in MiB",
            ),
            ("AWS_PROFILE", environ.get("AWS_PROFILE") or "not set", "the profile of the output credentials"),
            ("AWS_CONFIG_FILE", environ.get("AWS_CONFIG_FILE") or "not set", "in HOST_AWS_DIR, at the same path"),
        ]
        return [{"name": name, "value": text, "note": note} for name, text, note in rows]

    def channel(self, platform: Platform) -> dict[str, Any]:
        notifier = self.events.notifier(platform.id)
        last = self.events.last(platform.id)
        if not notifier.configured:
            state, tone = f"not connected: {notifier.missing}", "muted"
        elif last is None:
            state, tone = "webhook set, nothing sent yet", "muted"
        elif last.get("error"):
            state, tone = f"last message failed: {last['error']}", "failed"
        else:
            state, tone = "connected", "ok"
        today = self.reporter.local(now()).date()
        return {
            "kind": notifier.kind,
            "name": platform.notifications.name,
            "configured": notifier.configured,
            "notifications_since": self.store.notifications_since(platform.id),
            "state": state,
            "tone": tone,
            "last": last,
            "report_time": self.settings.report_time,
            "today": self.store.report(platform.id, today),
        }


def _hostname(value: str | None) -> str | None:
    """The host name of a ``Host`` header or a URL's netloc (``[::1]:8080`` gives ``::1``)."""
    if not value:
        return None
    try:
        return urlsplit(f"//{value}").hostname
    except ValueError:
        return None


def _same_origin(request: Request) -> bool:
    host = request.headers.get("host")
    source = request.headers.get("origin") or request.headers.get("referer")
    if not host or not source or source == "null":
        return False
    return urlsplit(source).netloc == host


def create_app(settings: Settings | None = None, **overrides: Any) -> FastAPI:
    """Builds the app. ``overrides`` replace the service's parts in tests (see :class:`Service`)."""
    settings = settings or Settings()
    settings.check()
    service = Service(settings, **overrides)
    trusted = settings.trusted_hosts()
    mcp = create_mcp(Tools(service), trusted)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        for platform_id in service.platforms:
            service.snapshots.refresh(platform_id)
        if settings.scheduler:
            service.scheduler.start()
        try:
            # The MCP endpoint is routed inside the mounted app, whose lifespan never runs: its session manager runs
            # here.
            async with mcp.run():
                yield
        finally:
            service.scheduler.stop()
            # A going pass is stopped (SIGTERM: it kills its sessions and releases the S3 run lock) before the
            # service exits; otherwise the container's end would SIGKILL it with the lock held for hours.
            await asyncio.to_thread(service.manager.stop_all)

    base = settings.base_path
    # ``root`` carries the lifespan, the host guard and the redirects outside the prefix; ``app`` holds every route
    # and is mounted at the prefix, so new routes are under it by default.
    root = FastAPI(title="contraqctor runner", lifespan=lifespan, docs_url=None, redoc_url=None)
    root.state.service = service
    app = FastAPI(title="contraqctor runner", docs_url="/api/docs", redoc_url=None)
    app.state.service = service
    root.state.mcp = mcp

    @root.middleware("http")
    async def guard(request: Request, call_next):
        # A request for a host name we do not answer to is refused, so a page on another site whose name was
        # pointed at this address (DNS rebinding) cannot read or drive it.
        if _hostname(request.headers.get("host")) not in trusted:
            return PlainTextResponse("Unknown host. Add it with --allowed-host or --public-url.", status_code=400)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    # Read-only MCP endpoint at {base}/mcp, behind the host guard like every page.
    app.router.add_route("/mcp", mcp.app, include_in_schema=False)
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.globals.update(
        clock=service.clock,
        plural=views.plural,
        result=views.result,
        platforms=service.platforms,
        base=base,
        browser_url=settings.browser_url,
        viewer_url=next(iter(service.platforms.values())).viewer_url or settings.browser_url,
        duration=views.duration,
        megabytes=views.megabytes,
        csrf_token=service.csrf_token,
        dry_run=settings.dry_run,
    )

    def render(request: Request, name: str, **context: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context)

    def check(request: Request, token: str) -> None:
        if not _same_origin(request):
            raise HTTPException(403, "Cross-origin request refused.")
        if not hmac.compare_digest(token.encode(), service.csrf_token.encode()):
            raise HTTPException(403, "Missing or stale form token; reload the page.")

    def back(platform_id: str, note: str) -> RedirectResponse:
        return RedirectResponse(f"{base}/p/{platform_id}?{urlencode({'note': note})}", status_code=303)

    # Pages.

    @app.get("/", include_in_schema=False)
    def home() -> RedirectResponse:
        return RedirectResponse(f"{base}/p/{next(iter(service.platforms))}", status_code=307)

    @app.get("/p/{platform_id}", response_class=HTMLResponse, include_in_schema=False)
    def status_page(request: Request, platform_id: str, note: str | None = None, refresh: bool = False):
        platform = service.platform(platform_id)
        if refresh:
            service.snapshots.expire(platform_id)
            service.snapshots.refresh(platform_id)
            return RedirectResponse(f"{base}/p/{platform_id}", status_code=303)
        status = service.status(platform)
        snapshot = status["stats"]["snapshot"]
        return render(
            request,
            "status.html",
            platform=platform,
            status=status,
            backlog_items=(status["items"] or [])[:BACKLOG_ON_PAGE],
            missing_items=status["missing"][:MISSING_ON_PAGE],
            missing_waiting=(IN_QUEUE, WAITING, PAUSED),
            runs=service.store.runs(platform_id, RUNS_ON_PAGE),
            versions=service.versions(platform, snapshot) if snapshot is not None else None,
            channel=service.channel(platform),
            preview=service.report_preview(platform, snapshot),
            effective=service.effective_settings(platform),
            mcp_line=f"claude mcp add --transport http contraqctor-runner {service.mcp_url(request)}",
            worker_memory_gb=service.manager.worker_memory_gb,
            note=NOTES.get(note or ""),
        )

    @app.get("/p/{platform_id}/backlog", response_class=HTMLResponse, include_in_schema=False)
    def backlog_page(request: Request, platform_id: str, page: int = 1):
        platform = service.platform(platform_id)
        stats = service.stats(platform)
        items = service.backlog(platform, stats["snapshot"]) if stats["ready"] else []
        pages = max(math.ceil(len(items) / BACKLOG_PER_PAGE), 1)
        page_number = min(max(page, 1), pages)
        start = (page_number - 1) * BACKLOG_PER_PAGE
        return render(
            request,
            "backlog.html",
            platform=platform,
            stats=stats,
            items=items[start : start + BACKLOG_PER_PAGE],
            total=len(items),
            page_number=page_number,
            pages=pages,
            first=start + 1,
        )

    @app.get("/p/{platform_id}/runs/{run_id}", response_class=HTMLResponse, include_in_schema=False)
    def run_page(request: Request, platform_id: str, run_id: int):
        platform = service.platform(platform_id)
        run = service.store.run(run_id, platform_id)
        if run is None:
            raise HTTPException(404, f"No run {run_id} of {platform_id}.")
        log = run.log_tail
        if run.status == "running":
            path = Path(settings.data_dir) / "logs" / f"run-{run_id}.log"
            log = (
                "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:])
                if path.exists()
                else ""
            )
        return render(
            request,
            "run.html",
            platform=platform,
            run=run,
            log=log,
            progress=service.manager.progress(platform_id),
            command=service.manager.command(platform),
        )

    # Actions.

    @app.post("/p/{platform_id}/run", include_in_schema=False)
    def run_now(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        try:
            run = service.manager.start(platform_id, MANUAL)
        except Paused:
            raise HTTPException(409, "Paused") from None
        except Busy:
            return back(platform_id, "busy")
        return back(platform_id, "started" if run.status == "running" else "not-started")

    @app.post("/p/{platform_id}/retry", include_in_schema=False)
    def retry(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        try:
            run = service.manager.start(platform_id, RETRY)
        except Paused:
            raise HTTPException(409, "Paused") from None
        except Busy:
            return back(platform_id, "busy")
        except NothingToRetry:
            return back(platform_id, "nothing-to-retry")
        return back(platform_id, "retry-started" if run.status == "running" else "not-started")

    @app.post("/p/{platform_id}/requeue", include_in_schema=False)
    def requeue(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        platform = service.platform(platform_id)
        snapshot = service.snapshots.load(platform_id)
        if snapshot is None or snapshot.error:
            raise HTTPException(503, "The sessions could not be read; try again.")
        older = older_runner(platform, snapshot, service.pins(platform).contraqctor_version)
        service.store.queue(platform_id, older.session_ids)
        return back(platform_id, "queued")

    @app.post("/p/{platform_id}/pause", include_in_schema=False)
    def pause(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        service.store.set_paused(platform_id, True)
        logger.info("Paused %s.", platform_id)
        return back(platform_id, "paused")

    @app.post("/p/{platform_id}/resume", include_in_schema=False)
    def resume(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        service.store.set_paused(platform_id, False)
        logger.info("Resumed %s.", platform_id)
        return back(platform_id, "resumed")

    def retry_flagged(platform_id: str, ids: list[str]) -> RedirectResponse:
        try:
            run = service.manager.start(platform_id, RETRY, ids=ids)
        except Paused:
            raise HTTPException(409, "Paused") from None
        except Busy:
            return back(platform_id, "busy")
        except NothingToRetry:
            return back(platform_id, "not-flagged")
        return back(platform_id, "flagged-retry-started" if run.status == "running" else "not-started")

    def flagged_now(platform: Platform) -> list[str]:
        # Read now, not from the snapshot: it may be minutes old.
        return sorted(flagged(read_runner_errors(platform.cache)))

    @app.post("/p/{platform_id}/flagged/retry", include_in_schema=False)
    def retry_all_flagged(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        platform = service.platform(platform_id)
        return retry_flagged(platform_id, flagged_now(platform))

    @app.post("/p/{platform_id}/flagged/{session_id}/retry", include_in_schema=False)
    def retry_one_flagged(request: Request, platform_id: str, session_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        platform = service.platform(platform_id)
        if session_id not in flagged_now(platform):
            return back(platform_id, "not-flagged")
        return retry_flagged(platform_id, [session_id])

    @app.post("/p/{platform_id}/notifications/{state}", include_in_schema=False)
    def notifications(request: Request, platform_id: str, state: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        if state not in ("on", "off"):
            raise HTTPException(404, "Not found.")
        service.store.set_notifications(platform_id, state == "on")
        logger.info("Teams notifications of %s turned %s.", platform_id, state)
        return back(platform_id, f"notifications-{state}")

    @app.post("/p/{platform_id}/report/test", include_in_schema=False)
    def test_report(request: Request, platform_id: str, csrf: Annotated[str, Form()] = ""):
        check(request, csrf)
        service.platform(platform_id)
        sent = service.reporter.send_test(platform_id, now())
        return back(platform_id, "test-no-data" if sent is None else "test-sent" if sent else "test-failed")

    # JSON API.

    def _time(value: datetime.datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    def _stats_json(stats: dict[str, Any]) -> dict[str, Any]:
        return {
            "ready": stats["ready"],
            "loading": stats["loading"],
            "updated": _time(stats["updated"]),
            "error": stats["error"],
        }

    def _ready(platform: Platform) -> Snapshot:
        stats = service.stats(platform)
        if not stats["ready"]:
            raise HTTPException(503, stats["error"] or "The sessions are being read; try again in a minute.")
        return stats["snapshot"]

    @app.get("/api/platforms")
    def api_platforms() -> dict[str, Any]:
        return {
            "platforms": [
                {"id": platform.id, "name": platform.name, "url": f"{base}/p/{platform.id}"}
                for platform in service.platforms.values()
            ]
        }

    @app.get("/api/p/{platform_id}/status")
    def api_status(platform_id: str) -> dict[str, Any]:
        platform = service.platform(platform_id)
        status = service.status(platform)
        return {
            "platform": {"id": platform.id, "name": platform.name},
            "state": status["state"].text,
            "state_tone": status["state"].tone,
            "pace": status["pace"],
            "verdict": views.plain(status["verdict"]),
            "coverage": status["coverage"].as_json() if status["coverage"] is not None else None,
            "missing_after_24h": len(status["missing"]),
            "running": status["progress"],
            "last_run": status["last"].as_json() if status["last"] is not None else None,
            "next_run": _time(status["next_run"]),
            "last_checked": _time(status["last_checked"]),
            "backlog": {"sessions": len(status["items"])} if status["items"] is not None else None,
            "retry_ids": status["retry_ids"],
            "stats": _stats_json(status["stats"]),
            "pins": status["pins"].as_json(),
            "paused_since": _time(status["paused"]),
        }

    @app.get("/api/p/{platform_id}/backlog")
    def api_backlog(platform_id: str, page: int = 1, per_page: int = BACKLOG_PER_PAGE) -> dict[str, Any]:
        platform = service.platform(platform_id)
        items = service.backlog(platform, _ready(platform))
        per_page = min(max(per_page, 1), 1000)
        page = max(page, 1)
        start = (page - 1) * per_page
        return {
            "total": len(items),
            "page": page,
            "per_page": per_page,
            "items": [item.as_json() for item in items[start : start + per_page]],
        }

    @app.get("/api/p/{platform_id}/runs")
    def api_runs(platform_id: str, limit: int = RUNS_ON_PAGE) -> dict[str, Any]:
        service.platform(platform_id)
        return {"runs": [run.as_json() for run in service.store.runs(platform_id, min(max(limit, 1), 500))]}

    @app.get("/api/p/{platform_id}/runs/{run_id}")
    def api_run(platform_id: str, run_id: int) -> dict[str, Any]:
        service.platform(platform_id)
        run = service.store.run(run_id, platform_id)
        if run is None:
            raise HTTPException(404, f"No run {run_id} of {platform_id}.")
        return {**run.as_json(), "log_tail": run.log_tail}

    @app.get("/api/p/{platform_id}/versions")
    def api_versions(platform_id: str) -> dict[str, Any]:
        platform = service.platform(platform_id)
        versions = service.versions(platform, _ready(platform))
        return {
            "pins": service.pins(platform).as_json(),
            "version_column": platform.version_column,
            "version_code_name": platform.version_code_name or None,
            "buckets": [bucket.as_json() for bucket in versions["buckets"]],
            "older_runner": {**versions["older"].as_json(), "queued": versions["older_queued"]},
            "queued": versions["queued"],
        }

    @app.exception_handler(HTTPException)
    async def errors(request: Request, error: HTTPException):
        if request.url.path.removeprefix(base).startswith("/api/") or request.method != "GET":
            return JSONResponse({"detail": error.detail}, status_code=error.status_code)
        return templates.TemplateResponse(
            request,
            "error.html",
            {"status": error.status_code, "detail": error.detail, "platform": None},
            status_code=error.status_code,
        )

    if base:

        @root.get("/", include_in_schema=False)
        @root.get(base, include_in_schema=False)
        def to_base() -> RedirectResponse:
            return RedirectResponse(f"{base}/", status_code=307)

    root.mount(base or "/", app)
    return root
