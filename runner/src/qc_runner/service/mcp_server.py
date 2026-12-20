"""The read-only MCP endpoint of the service (streamable HTTP, official ``mcp`` SDK), served at ``{base}/mcp``.

Its five tools only read: none starts, retries or pauses a run (those stay buttons on the status page). The queries are
in :mod:`qc_runner.service.mcp_tools`. Every request goes through the service's host guard first; the SDK's own check
then only validates the ``Origin`` header (when a request has one) against the same host names.

The endpoint is stateless and answers in JSON (no session to keep behind the proxy). Its session manager has to run
for the life of the app: :func:`qc_runner.service.app.create_app` enters :meth:`McpEndpoint.run` in its lifespan.
"""

from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from qc_runner.service.mcp_tools import DEFAULT_LIMIT, QueryError, Tools

NAME = "contraqctor-runner"
INSTRUCTIONS = (
    "Read-only QC state of the contraqctor runner: the daily report, the QC'd sessions and their check results, the "
    "checks that fail, and the backlog, of the one platform this runner serves. Dates are YYYY-MM-DD, counted in the "
    "zone of the daily report time. Nothing here starts, retries or pauses a run."
)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _answer(call: Callable[..., dict[str, Any]], **arguments: Any) -> dict[str, Any]:
    try:
        return call(**arguments)
    except QueryError as error:
        raise ToolError(str(error)) from None


def _origins(hosts: Iterable[str]) -> list[str]:
    origins = []
    for host in sorted(hosts):
        name = f"[{host}]" if ":" in host else host
        for scheme in ("http", "https"):
            origins += [f"{scheme}://{name}", f"{scheme}://{name}:*"]
    return origins


@dataclass
class McpEndpoint:
    server: MCPServer
    app: StreamableHTTPASGIApp
    """The ASGI app to route ``{base}/mcp`` to."""

    def run(self) -> AbstractAsyncContextManager[None]:
        """Runs the session manager; enter it once, in the app's lifespan."""
        return self.server.session_manager.run()


def create_mcp(tools: Tools, trusted_hosts: Iterable[str]) -> McpEndpoint:
    """The MCP server with the five read-only tools over ``tools``."""
    server = MCPServer(NAME, instructions=INSTRUCTIONS, log_level=None)

    @server.tool(annotations=READ_ONLY)
    def daily_report(date: str | None = None) -> dict[str, Any]:
        """The daily QC report, as sent to the Teams channel on the days with new problems. For a past date
        (YYYY-MM-DD) it is the report stored that day (sent_at null when nothing was sent); for today (or no date) it
        is computed now from the latest sessions and QC results. It lists the sessions QC'd since the last sent
        report, the ones with failed checks or errors (and by rig), the
        runner errors, the sessions missing QC 24 h after acquisition with why, the backlog and new versions."""
        return _answer(tools.daily_report, date=date)

    @server.tool(annotations=READ_ONLY)
    def find_sessions(
        subject: str | None = None,
        rig: str | None = None,
        experimenter: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        status: str | None = None,
        check: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """QC'd sessions matching every filter given, newest first (latest QC of each session).

        subject, rig and experimenter match whole values, ignoring case. date_from and date_to (YYYY-MM-DD, inclusive)
        bound the local acquisition date (the day in the daily report time's zone, as the daily report counts days).
        status is one of passed (no failed, error or warning result), failed, error, warning or has-problems (a
        failed or error result). With check (a check's name `Suite.test_name`, its test name, or its full key), only
        sessions whose latest QC has that check are kept, and status applies to that check's result.
        limit is 1 to 500 (default 50); `truncated` says whether more sessions matched."""
        return _answer(
            tools.find_sessions,
            subject=subject,
            rig=rig,
            experimenter=experimenter,
            date_from=date_from,
            date_to=date_to,
            status=status,
            check=check,
            limit=limit,
        )

    @server.tool(annotations=READ_ONLY)
    def get_session(session_id: str, include_passed: bool = False) -> dict[str, Any]:
        """One session's latest QC: its summary, its failed, error and warning check results (all results with
        include_passed), the URL of its results.json, where its raw data is, and its link in the QC viewer. A session
        found by discovery but not QC'd yet is answered with qc null. attempts is the number of runner errors since
        it was last processed; flagged is true when, after 4 of them, it is no longer retried automatically."""
        return _answer(tools.get_session, session_id=session_id, include_passed=include_passed)

    @server.tool(annotations=READ_ONLY)
    def failing_check(
        check: str,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """The sessions whose latest QC has a check failed or errored, newest first, with the check's messages.
        check is the check's name `Suite.test_name`, its test name, or its full key. date_from and date_to
        (YYYY-MM-DD, inclusive) bound the local acquisition date (in the daily report time's zone); limit is 1 to 500
        (default 50). Each result names its instance and stream, to tell per-camera or per-stream checks apart."""
        return _answer(tools.failing_check, check=check, date_from=date_from, date_to=date_to, limit=limit)

    @server.tool(annotations=READ_ONLY)
    def backlog_status() -> dict[str, Any]:
        """Where the platform's QC stands: sessions discovered, QC'd, waiting for a run, of unsupported versions, and
        that the last run could not process (runner errors), flagged after repeated runner errors (never retried
        automatically until retried by hand); the sessions by acquisition version with the share
        QC'd; and whether runs are paused."""
        return _answer(tools.backlog_status)

    # Our host guard checks the Host header before any request gets here; the SDK checks the Origin header.
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        validate_host=False,
        allowed_origins=_origins(trusted_hosts),
    )
    server.streamable_http_app(stateless_http=True, json_response=True, transport_security=security)
    return McpEndpoint(server, StreamableHTTPASGIApp(server.session_manager))
