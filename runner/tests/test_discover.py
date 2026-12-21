import dataclasses
import datetime
import json
import logging
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from contraqctor.qc.results import (
    ResultsFile,
    append_to_cache,
    build_cache,
    compact_cache,
    read_manifest,
    write_results,
)
from service_fakes import EXAMPLE_REGISTRY

from qc_runner.discover import (
    SessionRow,
    local_session_path,
    mounted_sessions,
    pending_sessions,
    processed_session_ids,
    read_session_table,
)

UTC = datetime.UTC
MOUNTS = {"s3://aind-open-data/": "/mnt/aod"}


def _write_table(path: Path, rows: list[dict]) -> Path:
    schema = pa.schema(
        [
            pa.field("session_id", pa.large_string()),
            pa.field("subject_id", pa.large_string()),
            pa.field("date", pa.timestamp("us", tz="UTC")),
            pa.field("data_contract_version", pa.large_string()),
            pa.field("raw_s3_location", pa.string()),
        ]
    )
    full = [{"subject_id": "1", "data_contract_version": "1.2.6", **row} for row in rows]
    pq.write_table(pa.Table.from_pylist(full, schema=schema), path)
    return path


def _day(day: int) -> datetime.datetime:
    return datetime.datetime(2026, 1, day, 10, 0, tzinfo=UTC)


THREE = [
    {"session_id": "s1", "raw_s3_location": "s3://aind-open-data/a_1", "date": _day(1)},
    {"session_id": "s2", "raw_s3_location": "s3://aind-open-data/a_2", "date": _day(2)},
    {"session_id": "s3", "raw_s3_location": "s3://aind-open-data/a_3/", "date": _day(3)},
]


def _results_file(created: datetime.datetime) -> ResultsFile:
    return ResultsFile.model_validate(
        {
            "created": created,
            "contraqctor_version": "0.6.1",
            "contract": {"name": "VrForaging", "version": "1.2.6"},
            "session": None,
            "rig": None,
            "summary": {"passed": 1},
            "results": [
                {
                    "group": None,
                    "suite": "pkg.Qc",
                    "test": "test_a",
                    "stream": None,
                    "status": "passed",
                    "message": None,
                    "description": None,
                },
            ],
        }
    )


def _cache_with(cache: Path, *session_ids: str) -> Path:
    entries = [(_results_file(_day(5)), sid, f"asset_{sid}", f"asset_{sid}") for sid in session_ids]
    append_to_cache(cache, entries)
    return cache


def test_sessions_cached_from_flat_results_folders_are_processed(tmp_path):
    output = tmp_path / "out"
    for asset in ("a_1", "a_2"):
        write_results({}, output / asset)
        assert (output / asset / "results.json").exists()
    cache = output / "cache"

    build_cache([output / "a_1", output / "a_2"], cache)

    assert processed_session_ids(cache) == {"a_1", "a_2"}
    rows = pq.read_table(cache / read_manifest(cache)["tables"]["sessions"][0]).to_pylist()
    assert {row["asset_name"]: row["location"] for row in rows} == {"a_1": "a_1", "a_2": "a_2"}


def test_read_session_table_reads_rows(tmp_path):
    table = read_session_table(str(_write_table(tmp_path / "session.parquet", THREE)))
    assert [row.session_id for row in table] == ["s1", "s2", "s3"]
    assert table[0] == SessionRow(
        session_id="s1",
        raw_s3_location="s3://aind-open-data/a_1",
        asset_name="a_1",
        data_contract_version="1.2.6",
        date=_day(1),
    )


def test_asset_name_strips_trailing_slash(tmp_path):
    table = read_session_table(str(_write_table(tmp_path / "session.parquet", THREE)))
    assert table[2].asset_name == "a_3"


def test_rows_without_location_or_id_are_dropped_with_reason(tmp_path, caplog):
    rows = [
        *THREE,
        {"session_id": "no_location", "raw_s3_location": None, "date": _day(4)},
        {"session_id": "", "raw_s3_location": "s3://aind-open-data/a_5", "date": _day(5)},
        {"session_id": None, "raw_s3_location": "s3://aind-open-data/a_6", "date": _day(6)},
        {"session_id": "bucket_only", "raw_s3_location": "s3://aind-open-data/", "date": _day(7)},
        {"session_id": "named_cache", "raw_s3_location": "s3://aind-open-data/Cache/", "date": _day(8)},
        {"session_id": "dot_dot", "raw_s3_location": "s3://aind-open-data/x/..", "date": _day(9)},
    ]
    with caplog.at_level(logging.INFO, logger="qc_runner.discover"):
        table = read_session_table(str(_write_table(tmp_path / "session.parquet", rows)))
    assert [row.session_id for row in table] == ["s1", "s2", "s3"]
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "6" in warnings[0]
    assert "no_location" in caplog.text and "raw_s3_location" in caplog.text
    assert "a_5" in caplog.text and "a_6" in caplog.text and "session_id" in caplog.text
    assert "bucket_only" in caplog.text
    assert "named_cache" in caplog.text and "dot_dot" in caplog.text


def test_null_date_and_version_are_kept(tmp_path):
    rows = [{"session_id": "s1", "raw_s3_location": "s3://aind-open-data/a_1", "date": None}]
    path = _write_table(tmp_path / "session.parquet", rows)
    data = pq.read_table(path)
    data = data.set_column(3, "data_contract_version", pa.nulls(1, pa.large_string()))
    pq.write_table(data, path)
    (row,) = read_session_table(str(path))
    assert row.date is None and row.data_contract_version is None


def test_string_dates_are_parsed(tmp_path):
    path = tmp_path / "session.parquet"
    pq.write_table(
        pa.table(
            {
                "session_id": ["s1", "s2", "s3"],
                "raw_s3_location": ["s3://b/a_1", "s3://b/a_2", "s3://b/a_3"],
                "data_contract_version": ["1", "1", "1"],
                "date": ["2026-01-01T10:00:00Z", "2026-01-02T10:00:00", "not a date"],
            }
        ),
        path,
    )
    table = read_session_table(str(path))
    assert [row.date for row in table] == [_day(1), _day(2), None]


def test_unreadable_table_raises_runtime_error_naming_url(tmp_path):
    missing = str(tmp_path / "nope.parquet")
    with pytest.raises(RuntimeError, match="nope.parquet"):
        read_session_table(missing)


def test_table_missing_columns_raises(tmp_path):
    path = tmp_path / "session.parquet"
    pq.write_table(pa.table({"session_id": ["s1"]}), path)
    with pytest.raises(RuntimeError, match="raw_s3_location"):
        read_session_table(str(path))


def test_no_manifest_means_nothing_processed(tmp_path):
    assert processed_session_ids(tmp_path / "cache") == set()
    assert processed_session_ids(str(tmp_path / "cache")) == set()


def test_processed_session_ids_reads_all_session_parts(tmp_path):
    cache = _cache_with(tmp_path / "cache", "s1")
    _cache_with(cache, "s2", "s3")
    assert processed_session_ids(cache) == {"s1", "s2", "s3"}


def test_processed_session_ids_ignores_retired_parts(tmp_path):
    cache = _cache_with(tmp_path / "cache", "s1")
    compact_cache(cache)
    manifest = json.loads((cache / "manifest.json").read_text())
    retired = [item["path"] for item in manifest["retired"] if item["path"].startswith("sessions/")]
    assert retired
    (cache / retired[0]).write_bytes(b"not parquet")
    assert processed_session_ids(cache) == {"s1"}


def test_unreadable_manifest_raises(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "manifest.json").write_text("{not json")
    with pytest.raises(RuntimeError, match="manifest"):
        processed_session_ids(cache)


def test_missing_listed_part_raises(tmp_path):
    cache = _cache_with(tmp_path / "cache", "s1")
    manifest = json.loads((cache / "manifest.json").read_text())
    (cache / manifest["tables"]["sessions"][0]).unlink()
    with pytest.raises(RuntimeError, match="sessions/"):
        processed_session_ids(cache)


def test_pending_newest_first_skipping_processed(tmp_path):
    table = read_session_table(str(_write_table(tmp_path / "session.parquet", THREE)))
    done = processed_session_ids(_cache_with(tmp_path / "cache", "s2"))
    assert [row.session_id for row in pending_sessions(table, done)] == ["s3", "s1"]


def test_retry_re_adds_processed(tmp_path):
    table = read_session_table(str(_write_table(tmp_path / "session.parquet", THREE)))
    done = processed_session_ids(_cache_with(tmp_path / "cache", "s2"))
    pending = pending_sessions(table, done, retry={"s2"})
    assert [row.session_id for row in pending] == ["s3", "s2", "s1"]


def test_retry_unknown_session_is_logged(tmp_path, caplog):
    table = read_session_table(str(_write_table(tmp_path / "session.parquet", THREE)))
    with caplog.at_level(logging.WARNING, logger="qc_runner.discover"):
        pending_sessions(table, set(), retry={"ghost"})
    assert "ghost" in caplog.text


def test_pending_limit_and_undated_last():
    rows = [
        SessionRow("old", "s3://b/old", "old", None, _day(1)),
        SessionRow("undated", "s3://b/undated", "undated", None, None),
        SessionRow("new", "s3://b/new", "new", None, _day(9)),
    ]
    assert [row.session_id for row in pending_sessions(rows, set())] == ["new", "old", "undated"]
    assert [row.session_id for row in pending_sessions(rows, set(), limit=2)] == ["new", "old"]
    assert pending_sessions(rows, set(), limit=0) == []


def test_local_session_path():
    assert local_session_path("s3://aind-open-data/a_1/", MOUNTS) == Path("/mnt/aod/a_1")
    assert local_session_path("s3://aind-open-data/a_1", {"s3://aind-open-data": "/mnt/aod"}) == Path("/mnt/aod/a_1")
    assert local_session_path("s3://aind-open-data/x/a_1", MOUNTS) == Path("/mnt/aod/x/a_1")


@pytest.mark.parametrize(
    "location",
    ["s3://other-bucket/a_1", "s3://aind-open-data-2/a_1", "s3://aind-open-data/", "s3://aind-open-data/../etc"],
)
def test_local_session_path_none_when_not_under_a_mount(location):
    assert local_session_path(location, MOUNTS) is None


def test_mounted_sessions_drops_unmounted_with_reason(caplog):
    rows = [
        SessionRow("s1", "s3://aind-open-data/a_1", "a_1", None, _day(1)),
        SessionRow("s2", "s3://other-bucket/a_2", "a_2", None, _day(2)),
    ]
    with caplog.at_level(logging.INFO, logger="qc_runner.discover"):
        mounted = mounted_sessions(rows, MOUNTS)
    assert mounted == [(rows[0], Path("/mnt/aod/a_1"))]
    infos = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert any("s2" in line for line in infos)
    assert len(warnings) == 1 and "1 of 2" in warnings[0]
    assert "s2" in caplog.text and "s3://other-bucket/a_2" in caplog.text and "mount" in caplog.text


def test_duplicate_session_ids_keep_the_newest_date(tmp_path):
    rows = [
        {"session_id": "s1", "raw_s3_location": "s3://aind-open-data/old", "date": _day(1)},
        {"session_id": "s1", "raw_s3_location": "s3://aind-open-data/new", "date": _day(4)},
        {"session_id": "s1", "raw_s3_location": "s3://aind-open-data/undated", "date": None},
        {"session_id": "s2", "raw_s3_location": "s3://aind-open-data/a_2", "date": _day(2)},
    ]

    table = read_session_table(str(_write_table(tmp_path / "session.parquet", rows)))

    assert sorted((row.session_id, row.asset_name) for row in table) == [("s1", "new"), ("s2", "a_2")]


def test_date_values_become_midnight_utc(tmp_path):
    schema = pa.schema(
        [
            pa.field("session_id", pa.string()),
            pa.field("date", pa.date32()),
            pa.field("data_contract_version", pa.string()),
            pa.field("raw_s3_location", pa.string()),
        ]
    )
    rows = [{"session_id": "s1", "date": datetime.date(2026, 1, 2), "raw_s3_location": "s3://aind-open-data/a_1"}]
    path = tmp_path / "session.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)

    (row,) = read_session_table(str(path))

    assert row.date == datetime.datetime(2026, 1, 2, tzinfo=UTC)


# Discovery in the metadata database, through a fake client (no network). Synthetic records only.


class FakeClient:
    """Records the query it is given and returns ``records``, or raises ``error``."""

    def __init__(self, records=(), error: Exception | None = None, **kwargs):
        self.records = list(records)
        self.error = error
        self.kwargs = kwargs
        self.calls: list[dict] = []

    def retrieve_docdb_records(self, filter_query=None, projection=None, sort=None, **kwargs):
        self.calls.append({"filter_query": filter_query, "projection": projection, "sort": sort, **kwargs})
        if self.error is not None:
            raise self.error
        return list(self.records)


def _record(name="900001_2026-01-05_10-00-00", start="2026-01-05T10:00:00Z", code=None, location=True):
    record = {"name": name, "acquisition": {"acquisition_start_time": start, "data_streams": [{"code": code or []}]}}
    if location:
        record["location"] = f"s3://aind-open-data/{name}"
    return record


def _db_platform(**changes):
    from qc_runner.platforms import load_platforms

    base = load_platforms(EXAMPLE_REGISTRY)["vr-foraging"]
    return dataclasses.replace(base, **changes)


def test_query_maps_records():
    from qc_runner.discover import query_metadata_db

    code = [
        {"name": "Aind.Behavior.VrForaging", "version": "1.3.6"},
        {"name": "aind-behavior-vr-foraging", "version": "1.3.6"},
    ]
    client = FakeClient([_record(code=code)])
    (row,) = query_metadata_db(_db_platform(), client=client)
    assert row.session_id == row.asset_name == "900001_2026-01-05_10-00-00"
    assert row.raw_s3_location == "s3://aind-open-data/900001_2026-01-05_10-00-00"
    assert row.version == "1.3.6"
    assert row.data_contract_version is None
    assert row.date == datetime.datetime(2026, 1, 5, 10, tzinfo=UTC)
    assert row.date.tzinfo is not None


def test_query_filter_and_database(monkeypatch):
    from aind_data_access_api import document_db

    from qc_runner.discover import query_metadata_db

    made: list[FakeClient] = []

    def factory(**kwargs):
        made.append(FakeClient([_record()], **kwargs))
        return made[-1]

    monkeypatch.setattr(document_db, "MetadataDbClient", factory)
    assert len(query_metadata_db(_db_platform())) == 1
    (client,) = made
    assert client.kwargs["database"] == "metadata_index_v2"
    assert client.kwargs["collection"] == "data_assets"
    assert client.kwargs["host"] == "api.allenneuraldynamics.org"
    (call,) = client.calls
    # vr-foraging finds only sessions from 1.0.0 on, compared in the database; the "." guard leaves out commit hashes.
    assert call["filter_query"] == {
        "data_description.data_level": "raw",
        "acquisition.acquisition_type": "AindVrForaging",
        "acquisition.data_streams.code": {
            "$elemMatch": {"name": "aind-behavior-vr-foraging", "version": {"$gte": "1.0.0", "$regex": "\\."}}
        },
    }
    assert set(call["projection"]) == {
        "name",
        "location",
        "acquisition.acquisition_start_time",
        "acquisition.data_streams.code",
    }
    # Pages are fetched with skip; a sort on _id keeps them stable (paginate_batch_size is ignored by the client).
    assert call["sort"] == {"_id": 1}
    assert "paginate_batch_size" not in call


def test_version_ignores_curricula_entries():
    from qc_runner.discover import query_metadata_db

    code = [{"name": "aind_behavior_vr_foraging_curricula.depletion", "version": "0.1.0"}]
    (row,) = query_metadata_db(_db_platform(), client=FakeClient([_record(code=code)]))
    assert row.version is None


def test_query_skips_incomplete_records(caplog):
    from qc_runner.discover import query_metadata_db

    good = _record()
    no_name = _record(name="900002_2026-01-06_10-00-00")
    del no_name["name"]
    no_location = _record(name="900003_2026-01-07_10-00-00", location=False)
    no_start = _record(name="900004_2026-01-08_10-00-00", start=None)
    client = FakeClient([good, no_name, no_location, no_start])
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        rows = query_metadata_db(_db_platform(), client=client)
    assert [row.session_id for row in rows] == [good["name"]]
    assert "no name" in caplog.text
    assert "900003_2026-01-07_10-00-00" in caplog.text and "location" in caplog.text
    assert "900004_2026-01-08_10-00-00" in caplog.text and "acquisition_start_time" in caplog.text


def test_query_errors_raise_a_runtime_error():
    from qc_runner.discover import query_metadata_db

    with pytest.raises(RuntimeError, match="metadata_index_v2"):
        query_metadata_db(_db_platform(), client=FakeClient(error=ConnectionError("unreachable")))


def test_read_session_table_takes_a_platform(tmp_path):
    path = _write_table(tmp_path / "session.parquet", THREE)
    platform = _db_platform(session_table=str(path), query="qc_runner.discover:read_session_table")
    assert {row.session_id for row in platform.read_sessions()} == {
        row.session_id for row in read_session_table(str(path))
    }


def test_a_commit_hash_version_is_unknown():
    from qc_runner.discover import query_metadata_db

    sha = "c4a1" + "0" * 36
    code = [{"name": "aind-behavior-vr-foraging", "version": sha}]
    (row,) = query_metadata_db(_db_platform(), client=FakeClient([_record(code=code)]))
    assert row.version is None


def test_a_session_table_version_that_is_not_a_version_is_unknown(tmp_path):
    rows = [
        {
            "session_id": "s1",
            "date": datetime.datetime(2026, 1, 1, tzinfo=UTC),
            "data_contract_version": "1.3.2",
            "raw_s3_location": "s3://aind-open-data/a_1",
            "dataset_version": "c4a1" + "0" * 36,
        }
    ]
    path = tmp_path / "t.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    (row,) = read_session_table(str(path), "dataset_version")
    assert row.version is None


def test_the_query_filter_is_passed_verbatim():
    from qc_runner.discover import query_metadata_db

    client = FakeClient([_record()])
    custom = {"acquisition.acquisition_type": "Other", "subject.subject_id": {"$in": ["1"]}}
    query_metadata_db(_db_platform(query_filter=custom), client=client)
    assert client.calls[0]["filter_query"] == custom
    assert client.calls[0]["sort"] == {"_id": 1}


def test_a_platform_without_a_query_filter_cannot_be_queried_and_errors_never_show_the_filter():
    from qc_runner.discover import query_metadata_db

    with pytest.raises(RuntimeError, match="query_filter"):
        query_metadata_db(_db_platform(query_filter=None), client=FakeClient([_record()]))
    custom = {"acquisition.acquisition_type": "VerySpecificValue"}
    with pytest.raises(RuntimeError) as error:
        query_metadata_db(_db_platform(query_filter=custom), client=FakeClient(error=ConnectionError("unreachable")))
    assert "VerySpecificValue" not in str(error.value) and "vr-foraging" in str(error.value)


def test_a_query_error_shows_its_type_and_http_status_only():
    from qc_runner.discover import query_metadata_db

    class HttpError(Exception):
        status_code = 503

    filter_text = 'filter {"acquisition.acquisition_type": "VerySpecificValue"} rejected'
    with pytest.raises(RuntimeError) as error:
        query_metadata_db(_db_platform(), client=FakeClient(error=HttpError(filter_text)))
    assert "HttpError (HTTP 503)" in str(error.value)
    assert "VerySpecificValue" not in str(error.value) and error.value.__cause__ is None
    with pytest.raises(RuntimeError) as error:
        query_metadata_db(_db_platform(), client=FakeClient(error=ValueError(filter_text)))
    assert str(error.value).endswith(": ValueError")
