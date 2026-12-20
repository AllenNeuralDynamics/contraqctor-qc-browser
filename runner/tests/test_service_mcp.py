"""The read-only MCP endpoint: its tools over a synthetic cache, through an MCP client over the ASGI app."""

import datetime
import json
from contextlib import asynccontextmanager, contextmanager

import anyio
import anyio.from_thread
import httpx2
import pytest
from contraqctor.qc.results import ResultsFile, append_to_cache
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from service_fakes import PINS, platform, row, snapshot

from qc_runner.runner_errors import RunnerError
from qc_runner.service import mcp_tools
from qc_runner.service.app import Settings, create_app
from qc_runner.service.mcp_tools import (
    CacheData,
    CacheTables,
    QueryError,
    find_sessions,
    read_table_part,
    session_viewer_url,
)
from qc_runner.service.notify import TeamsNotifier
from qc_runner.service.store import now

UTC = datetime.UTC
VIEWER = "https://viewer.example/"
TOOLS = {"daily_report", "find_sessions", "get_session", "failing_check", "backlog_status"}
WEBHOOK = "https://example.invalid/webhook/not-a-real-secret-4815"
AWS = {"AWS_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKE1623", "AWS_SECRET_ACCESS_KEY": "fake/secret/key/value/42"}


def _at(day: int, hour: int = 10) -> datetime.datetime:
    return datetime.datetime(2026, 1, day, hour, tzinfo=UTC)


def _results(created, *, subject, rig, experimenters, acquired, statuses) -> ResultsFile:
    counts = {status: list(statuses.values()).count(status) for status in set(statuses.values())}
    return ResultsFile.model_validate(
        {
            "created": created,
            "contraqctor_version": "0.6.1",
            "contract": {"name": "VrForagingDataset", "version": "1.0.0"},
            "session": {
                "subject": subject,
                "session_name": "synthetic",
                "date": acquired,
                "experimenter": experimenters,
            },
            "rig": {"rig_name": rig},
            "summary": counts,
            "results": [
                {
                    "group": None,
                    "suite": "pkg.Qc",
                    "test": test,
                    "stream": None,
                    "status": status,
                    "message": f"{test} {status}" if status != "passed" else None,
                    "description": None,
                }
                for test, status in statuses.items()
            ],
        }
    )


# s1: failed test_a; s2: a warning; s3: all passed; s4: an error. s1 was QC'd twice: only its latest QC counts.
SESSIONS = {
    "s1": dict(subject="900001", rig="rig-a", experimenters=["Tester A"], acquired=_at(2)),
    "s2": dict(subject="900002", rig="rig-b", experimenters=["Tester B"], acquired=_at(5)),
    "s3": dict(subject="900001", rig="rig-b", experimenters=["Tester A", "Tester B"], acquired=_at(8)),
    "s4": dict(subject="900003", rig="rig-a", experimenters=["Tester C"], acquired=_at(9)),
}
STATUSES = {
    "s1": {"test_a": "failed", "test_b": "passed"},
    "s2": {"test_a": "passed", "test_b": "warning"},
    "s3": {"test_a": "passed", "test_b": "passed"},
    "s4": {"test_a": "error", "test_b": "passed"},
}


def _write_cache(cache, sessions=SESSIONS) -> None:
    old = _results(_at(3), **sessions["s1"], statuses={"test_a": "passed", "test_b": "passed"})
    append_to_cache(cache, [(old, "s1", "a_s1", "a_s1")])
    append_to_cache(
        cache,
        [
            (_results(_at(10, 2), **sessions[sid], statuses=STATUSES[sid]), sid, f"a_{sid}", f"a_{sid}")
            for sid in sessions
        ],
    )


class McpApp:
    def __init__(self, tmp_path, *, base_path="", notifier=None, timezone="UTC", sessions=SESSIONS, runner_errors=None):
        self.platform = platform(tmp_path, viewer_url=VIEWER)
        _write_cache(self.platform.cache, sessions)
        rows = [row(sid, "1.3.2", sessions[sid]["acquired"]) for sid in sessions] + [row("s5", "1.3.2", _at(9, 12))]
        self.base = base_path
        self.app = create_app(
            Settings(
                data_dir=tmp_path / "data",
                scheduler=False,
                timezone=timezone,
                allowed_hosts=("testserver",),
                base_path=base_path,
            ),
            platforms={self.platform.id: self.platform},
            loader=lambda p: snapshot(rows, [], runner_errors=runner_errors),
            lock_check=lambda p: None,
            notifiers={self.platform.id: notifier(self.platform)} if notifier is not None else None,
            pins=lambda p: PINS,
        )
        self.service = self.app.state.service
        self.service.snapshots.load(self.platform.id)

    @asynccontextmanager
    async def _client(self):
        async with self.app.router.lifespan_context(self.app):
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url="http://testserver")
            async with http, Client(streamable_http_client(f"http://testserver{self.base}/mcp", http_client=http)) as c:
                yield c

    @contextmanager
    def connected(self):
        """An MCP client connected to ``{base}/mcp`` while the app's lifespan runs (it runs once per app)."""
        with (
            anyio.from_thread.start_blocking_portal() as portal,
            portal.wrap_async_context_manager(self._client()) as c,
        ):
            self.portal, self.client = portal, c
            yield self

    def tools(self):
        return self.portal.call(self.client.list_tools).tools

    def call(self, name, **arguments):
        """``(is_error, answer)``: the tool's JSON answer, or its error text."""
        result = self.portal.call(self.client.call_tool, name, arguments)
        text = "".join(block.text for block in result.content if hasattr(block, "text"))
        return result.is_error, (text if result.is_error else json.loads(text))


@pytest.fixture
def mcp_app(tmp_path):
    with McpApp(tmp_path).connected() as app:
        yield app


def _ids(answer):
    return [session["session_id"] for session in answer["sessions"]]


def test_tools_listed(mcp_app):
    tools = mcp_app.tools()
    assert {tool.name for tool in tools} == TOOLS
    assert all(tool.annotations.read_only_hint for tool in tools)
    # A deployment serves one platform: no tool takes a platform.
    assert not [tool.name for tool in tools if "platform" in (tool.input_schema.get("properties") or {})]


def test_find_sessions_filters(mcp_app):
    def ids(**filters):
        error, answer = mcp_app.call("find_sessions", **filters)
        assert not error, answer
        return _ids(answer)

    assert ids() == ["s4", "s3", "s2", "s1"]  # newest acquisition first
    assert ids(subject="900001") == ["s3", "s1"]
    assert ids(rig="RIG-A") == ["s4", "s1"]  # whole value, any case
    assert ids(experimenter="Tester B") == ["s3", "s2"]
    assert ids(date_from="2026-01-05", date_to="2026-01-08") == ["s3", "s2"]
    assert ids(status="failed") == ["s1"]  # the latest QC of s1, not the older passing one
    assert ids(status="error") == ["s4"]
    assert ids(status="warning") == ["s2"]
    assert ids(status="has-problems") == ["s4", "s1"]
    assert ids(status="passed") == ["s3"]
    assert ids(check="Qc.test_a", status="failed") == ["s1"]
    assert ids(check="test_b", status="warning") == ["s2"]
    assert ids(check="Qc.test_a", status="has-problems") == ["s4", "s1"]
    assert ids(check="Qc.test_a") == ["s4", "s3", "s2", "s1"]
    assert ids(check="Qc.no_such_check") == []
    assert ids(subject="900001", rig="rig-b") == ["s3"]
    _, answer = mcp_app.call("find_sessions", subject="900001", limit=1)
    assert _ids(answer) == ["s3"] and answer["truncated"] is True and answer["total"] == 2
    first = answer["sessions"][0]
    assert first == {
        "session_id": "s3",
        "subject_id": "900001",
        "rig_name": "rig-b",
        "experimenter": ["Tester A", "Tester B"],
        "session_date": _at(8).isoformat(),
        "failed": 0,
        "error": 0,
        "warnings": 0,
        "viewer_url": f"{VIEWER}?session=s3",
    }


def test_find_sessions_input_hardening(mcp_app):
    for hostile in ({"subject": "x' OR 1=1 --"}, {"rig": "%"}, {"experimenter": "*"}, {"check": "' OR ''='"}):
        error, answer = mcp_app.call("find_sessions", **hostile)
        assert not error and answer["sessions"] == [] and answer["truncated"] is False, hostile
    long = "x" * 10_000
    error, text = mcp_app.call("find_sessions", subject=long)
    assert error and "too long" in text and "200" in text and long not in text
    for bad in ({"date_from": "2026-1-5"}, {"date_to": "yesterday"}, {"status": "broken"}):
        error, text = mcp_app.call("find_sessions", **bad)
        assert error and "Traceback" not in text, bad
    error, answer = mcp_app.call("find_sessions", limit=10_000)
    assert not error and len(answer["sessions"]) == 4


def test_limit_is_clamped_to_500():
    many = {
        f"x{index:04d}": {"session_id": f"x{index:04d}", "run_id": f"x{index:04d}@1", "session_date": _at(1)}
        for index in range(600)
    }
    data = CacheData(many, mcp_tools._empty_results())
    answer = find_sessions(platform_stub(), data, {}, None, limit=10_000)
    assert len(answer["sessions"]) == 500 and answer["truncated"] is True and answer["total"] == 600
    assert len(find_sessions(platform_stub(), data, {}, None, limit=0)["sessions"]) == 1
    with pytest.raises(QueryError):
        find_sessions(platform_stub(), data, {}, None, limit="many")


def platform_stub():
    class Stub:
        id = "stub"
        output = "s3://bucket/qc"

    return Stub()


def test_session_viewer_url_carries_the_output_root():
    assert session_viewer_url(VIEWER, platform_stub(), "a b") == (
        f"{VIEWER}?root=https%3A%2F%2Fbucket.s3.amazonaws.com%2Fqc%2F&session=a%20b"
    )
    assert session_viewer_url(None, platform_stub(), "s1") is None


def test_get_session_paths(mcp_app):
    output = mcp_app.platform.output
    error, answer = mcp_app.call("get_session", session_id="s1")
    assert not error, answer
    assert answer["results_url"] == f"{output}/a_s1/results.json"
    assert answer["raw_data"] == "s3://aind-open-data/s1"
    assert answer["viewer_url"] == f"{VIEWER}?session=s1"
    assert answer["qc"]["summary"]["failed"] == 1 and answer["qc"]["rig_name"] == "rig-a"
    assert [(item["test"], item["status"]) for item in answer["results"]] == [("test_a", "failed")]
    assert answer["results"][0]["message"] == "test_a failed"
    _, everything = mcp_app.call("get_session", session_id="s1", include_passed=True)
    assert sorted((item["test"], item["status"]) for item in everything["results"]) == [
        ("test_a", "failed"),
        ("test_b", "passed"),
    ]
    _, waiting = mcp_app.call("get_session", session_id="s5")
    assert waiting["qc"] is None and waiting["raw_data"] == "s3://aind-open-data/s5"
    error, text = mcp_app.call("get_session", session_id="s-unknown")
    assert error and "s-unknown" in text


def test_failing_check(mcp_app):
    error, answer = mcp_app.call("failing_check", check="Qc.test_a")
    assert not error, answer
    assert _ids(answer) == ["s4", "s1"]
    assert answer["sessions"][1]["results"] == [
        {
            "key": "Qc.test_a @ ungrouped",
            "instance": "",
            "stream_path": None,
            "status": "failed",
            "message": "test_a failed",
        }
    ]
    _, answer = mcp_app.call("failing_check", check="test_a", date_to="2026-01-03")
    assert _ids(answer) == ["s1"]
    error, text = mcp_app.call("failing_check", check="")
    assert error and "required" in text


def test_daily_report_past_and_today(mcp_app):
    service, platform_id = mcp_app.service, mcp_app.platform.id
    today = service.reporter.local(now()).date()
    past = today - datetime.timedelta(days=3)
    stored = service.reporter.build(platform_id, now() - datetime.timedelta(days=3)).as_json()
    stored["qc_since_previous"] = 1234  # a figure only the stored report has
    service.store.save_report(platform_id, past, json.dumps(stored), now() - datetime.timedelta(days=3))
    error, answer = mcp_app.call("daily_report", date=past.isoformat())
    assert not error, answer
    assert answer["live"] is False and answer["report"] == stored and answer["sent_at"] is not None
    error, answer = mcp_app.call("daily_report")
    assert not error and answer["live"] is True
    assert answer["report"]["day"] == today.isoformat() and answer["report"]["qc_since_previous"] != 1234
    assert mcp_app.call("daily_report", date=today.isoformat())[1]["live"] is True
    error, text = mcp_app.call("daily_report", date=(today - datetime.timedelta(days=9)).isoformat())
    assert error and "No daily report" in text
    assert mcp_app.call("daily_report", date=(today + datetime.timedelta(days=1)).isoformat())[0]


def test_backlog_status(mcp_app):
    error, answer = mcp_app.call("backlog_status")
    assert not error, answer
    assert answer["discovered"] == 5 and answer["paused"] is False
    assert answer["versions"] and answer["versions"][0]["sessions"] == 5
    assert answer["flagged"] == 0


def test_flagged_sessions_in_backlog_status_and_get_session(tmp_path):
    last = datetime.datetime(2026, 1, 9, 12, tzinfo=datetime.UTC)
    errors = {
        "s5": RunnerError(attempts=4, last=last, reason="could not process the session", flagged=True),
        "s1": RunnerError(attempts=2, last=last, reason="stopped at 1.25 GB"),
    }
    with McpApp(tmp_path, runner_errors=errors).connected() as app:
        _, answer = app.call("backlog_status")
        assert answer["flagged"] == 1
        _, waiting = app.call("get_session", session_id="s5")
        assert waiting["flagged"] is True and waiting["attempts"] == 4
        _, done = app.call("get_session", session_id="s1")
        assert done["flagged"] is False and done["attempts"] == 2
        _, clean = app.call("get_session", session_id="s4")
        assert clean["flagged"] is False and clean["attempts"] == 0


def test_no_write_tools_and_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("QC_RUNNER_TEAMS_WEBHOOK", WEBHOOK)
    for name, value in AWS.items():
        monkeypatch.setenv(name, value)
    teams = []

    def real_teams(platform):
        teams.append(TeamsNotifier(platform.notifications.webhook_env))
        return teams[-1]

    with McpApp(tmp_path, notifier=real_teams).connected() as app:
        assert teams[0].configured  # the webhook is set in the environment, where the notifier reads it
        names = {tool.name for tool in app.tools()}
        answers = [
            app.call("daily_report"),
            app.call("find_sessions"),
            app.call("get_session", session_id="s1", include_passed=True),
            app.call("failing_check", check="test_a"),
            app.call("backlog_status"),
            app.call("find_sessions", date_from="nope"),
        ]
    assert names == TOOLS
    assert not [name for name in names if any(word in name for word in ("run", "retry", "pause", "resume"))]
    text = json.dumps(answers)
    for secret in (WEBHOOK, *AWS.values()):
        assert secret not in text


@pytest.mark.parametrize("base", ["", "/qc-runner"])
def test_mcp_under_base_path(tmp_path, base):
    app = McpApp(tmp_path, base_path=base)
    with app.connected():
        assert {tool.name for tool in app.tools()} == TOOLS
    client = TestClient(app.app, follow_redirects=False)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    refused = client.post(f"{base}/mcp", json=body, headers={"Host": "rebound.example"})
    assert refused.status_code == 400 and "Unknown host" in refused.text
    if base:
        assert client.post("/mcp", json=body).status_code == 404  # not reachable outside the prefix


def test_mcp_checks_the_origin(tmp_path):
    app = McpApp(tmp_path, base_path="/qc-runner")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream", "Mcp-Protocol-Version": "2025-11-25"}
    with TestClient(app.app, follow_redirects=False) as client:
        foreign = client.post("/qc-runner/mcp", json=body, headers={**headers, "Origin": "https://rebound.example"})
        assert foreign.status_code == 403
        same = client.post("/qc-runner/mcp", json=body, headers={**headers, "Origin": "http://testserver"})
        assert same.status_code == 200, same.text


def test_dates_are_local_days(tmp_path):
    # 2026-01-05 18:30 in Los Angeles is 2026-01-06 02:30 UTC; 2026-01-02 18:30 there is 2026-01-03 02:30 UTC.
    sessions = {
        **SESSIONS,
        "s1": {**SESSIONS["s1"], "acquired": datetime.datetime(2026, 1, 3, 2, 30, tzinfo=UTC)},
        "s2": {**SESSIONS["s2"], "acquired": datetime.datetime(2026, 1, 6, 2, 30, tzinfo=UTC)},
    }
    with McpApp(tmp_path / "la", timezone="America/Los_Angeles", sessions=sessions).connected() as app:
        assert _ids(app.call("find_sessions", date_from="2026-01-05", date_to="2026-01-05")[1]) == ["s2"]
        assert _ids(app.call("find_sessions", date_from="2026-01-06", date_to="2026-01-06")[1]) == []
        assert _ids(app.call("failing_check", check="test_a", date_to="2026-01-02")[1]) == ["s1"]
    with McpApp(tmp_path / "utc", timezone="UTC", sessions=sessions).connected() as app:
        assert _ids(app.call("find_sessions", date_from="2026-01-05", date_to="2026-01-05")[1]) == []
        assert _ids(app.call("find_sessions", date_from="2026-01-06", date_to="2026-01-06")[1]) == ["s2"]


def test_cache_parts_are_read_once(tmp_path, monkeypatch):
    stub = platform(tmp_path)
    _write_cache(stub.cache)
    reads = []

    def reader(root, table, part):
        reads.append((table, part))
        return read_table_part(root, table, part)

    tables = CacheTables(reader=reader)
    first = tables.get(stub)
    assert len(reads) == 4 and first.sessions["s1"]["failed"] == 1  # 2 parts x (sessions, results)
    assert tables.get(stub) is first and len(reads) == 4  # same manifest: nothing read
    newer = _results(_at(11), **SESSIONS["s1"], statuses={"test_a": "passed", "test_b": "passed"})
    append_to_cache(stub.cache, [(newer, "s1", "a_s1", "a_s1")])
    second = tables.get(stub)
    assert len(reads) == 6 and second.sessions["s1"]["failed"] == 0  # only the new part was read
    real = mcp_tools.cache_parts
    root, listed = real(stub.cache)
    kept = {name: parts[-1:] for name, parts in listed.items()}  # as if a compaction left the newest part only
    monkeypatch.setattr(mcp_tools, "cache_parts", lambda cache: (root, kept))
    third = tables.get(stub)
    assert len(reads) == 6 and set(third.sessions) == {"s1"}
    assert set(tables._parts[stub.id]) == {(name, parts[0]) for name, parts in kept.items() if name != "metrics"}
