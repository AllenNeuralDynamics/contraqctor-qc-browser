"""The runner's configuration from the environment (``.env``)."""

import dataclasses
import datetime
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from service_fakes import EXAMPLE_REGISTRY

from qc_runner import config as config_module
from qc_runner.config import ConfigError, deployment_platform, load_config, parse_report_time
from qc_runner.platforms import load_platforms

ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"
DEFAULT_QUERY = (
    '{"data_description.data_level":"raw","acquisition.acquisition_type":"AindVrForaging",'
    '"acquisition.data_streams.code":{"$elemMatch":{"name":"aind-behavior-vr-foraging",'
    '"version":{"$gte":"1.0.0","$regex":"\\\\."}}}}'
)
"""The packaged registry's filter, as the brief gives it (JSON text)."""


def registry():
    return load_platforms(EXAMPLE_REGISTRY)


def test_defaults():
    config = load_config({})
    assert config.interval_minutes == 15
    assert config.max_runtime_hours == 6
    assert config.report_time.text == "08:00[America/Los_Angeles]"
    assert config.tz == ZoneInfo("America/Los_Angeles")
    assert config.public_url is None
    assert config.worker_memory_gb == 1.25
    assert config.mount_memory_mb == 512
    assert config.base_path == ""
    assert config.output is None and config.workers is None and config.viewer_url is None and config.query is None
    assert config.webhook_set is False
    vrf = deployment_platform(config, registry())
    assert vrf.id == "AindVrForaging" and vrf.workers == 1
    assert vrf.query_filter == json.loads(DEFAULT_QUERY)


def test_single_platform_env_names(tmp_path):
    environ = {
        "QC_RUNNER_OUTPUT": "s3://b/x",
        "QC_RUNNER_WORKERS": "2",
        "QC_RUNNER_VIEWER_URL": "https://viewer.example/",
        "QC_RUNNER_TEAMS_WEBHOOK": "https://hook.example/x",
    }
    config = load_config(environ)
    vrf = deployment_platform(config, registry())
    assert (vrf.output, vrf.workers, vrf.viewer_url) == ("s3://b/x", 2, "https://viewer.example")
    assert config.webhook_set is True
    assert vrf.notifications.webhook_env == "QC_RUNNER_TEAMS_WEBHOOK"
    # The removed per-platform names are not read.
    old = load_config({"QC_RUNNER_VR_FORAGING_OUTPUT": "s3://b/old", "QC_RUNNER_VR_FORAGING_WORKERS": "3"})
    assert deployment_platform(old, registry()).output == registry()["AindVrForaging"].output
    # A registry with two platforms is refused, naming the variable that points at it.
    two = {**registry(), "other": dataclasses.replace(registry()["AindVrForaging"], id="other")}
    with pytest.raises(ConfigError, match="QC_RUNNER_PLATFORMS_FILE"):
        deployment_platform(load_config({}), two)


def test_query_json_verbatim_and_invalid():
    query = '{"acquisition.acquisition_type": "Other", "subject.subject_id": {"$in": ["1", "2"]}}'
    config = load_config({"QC_RUNNER_QUERY": query})
    assert config.query == json.loads(query)
    assert deployment_platform(config, registry()).query_filter == json.loads(query)
    secret_ish = '{"acquisition.acquisition_type": "VerySpecificValue", oops}'
    for bad, why in ((secret_ish, "not valid JSON"), ('["VerySpecificValue"]', "expected a JSON object")):
        with pytest.raises(ConfigError, match="QC_RUNNER_QUERY") as error:
            load_config({"QC_RUNNER_QUERY": bad})
        assert why in str(error.value)
        assert "VerySpecificValue" not in str(error.value)
    with pytest.raises(ConfigError, match="line 1 column"):
        load_config({"QC_RUNNER_QUERY": secret_ish})
    assert "VerySpecificValue" not in repr(load_config({"QC_RUNNER_QUERY": '{"x": "VerySpecificValue"}'}))


def test_registry_query_filter_is_the_filter_verbatim():
    assert json.dumps(registry()["AindVrForaging"].query_filter, separators=(",", ":")) == DEFAULT_QUERY


def test_report_time_parsing():
    la = parse_report_time("08:00[America/Los_Angeles]")
    assert (la.hour, la.minute, la.tz, la.clock) == (8, 0, ZoneInfo("America/Los_Angeles"), "08:00")
    fixed = parse_report_time("8:30-08:00")
    assert fixed.text == "08:30-08:00"
    assert fixed.tz.utcoffset(None) == datetime.timedelta(hours=-8)
    assert parse_report_time("07:00Z").tz == datetime.UTC
    assert parse_report_time("07:00+05:30").tz.utcoffset(None) == datetime.timedelta(hours=5, minutes=30)
    assert load_config({"QC_RUNNER_REPORT_TIME": "09:15[Europe/Lisbon]"}).tz == ZoneInfo("Europe/Lisbon")
    for bad in ("08:00", "8am", "25:00Z", "08:00[Mars/Olympus]", "08:00+24:00", "08:00 UTC", "08:00[America/LA"):
        with pytest.raises(ConfigError, match="QC_RUNNER_REPORT_TIME"):
            load_config({"QC_RUNNER_REPORT_TIME": bad})


def test_config_interval():
    assert load_config({}).interval_minutes == 15
    assert load_config({"QC_RUNNER_INTERVAL_MINUTES": "5"}).interval_minutes == 5
    assert load_config({"QC_RUNNER_INTERVAL_MINUTES": "60"}).interval_minutes == 60
    assert load_config({"QC_RUNNER_INTERVAL_MINUTES": ""}).interval_minutes is None
    assert load_config({"QC_RUNNER_INTERVAL_MINUTES": "0"}).interval_minutes is None
    for bad in ("4", "-1", "fifteen", "7.5"):
        with pytest.raises(ConfigError, match="QC_RUNNER_INTERVAL_MINUTES"):
            load_config({"QC_RUNNER_INTERVAL_MINUTES": bad})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QC_RUNNER_WORKERS", "0"),
        ("QC_RUNNER_WORKERS", "two"),
        ("QC_RUNNER_REPORT_TIME", "25:00[UTC]"),
        ("QC_RUNNER_REPORT_TIME", "\u00b2:00Z"),
        ("QC_RUNNER_REPORT_TIME", "02:\u0663\u0660Z"),
        ("QC_RUNNER_BASE_PATH", "no-slash"),
        ("QC_RUNNER_PUBLIC_URL", "ftp://x"),
        ("QC_RUNNER_MAX_RUNTIME_HOURS", "-1"),
        ("QC_RUNNER_WORKER_MEMORY_GB", "nan"),
        ("QC_RUNNER_MOUNT_MEMORY_MB", "0"),
        ("QC_RUNNER_MOUNT_MEMORY_MB", "511"),  # mount-s3 --memory-target's minimum is 512 MiB
        ("QC_RUNNER_OUTPUT", "http://example.org/x"),
        ("QC_RUNNER_VIEWER_URL", "nope"),
        ("QC_RUNNER_QUERY", "{"),
    ],
)
def test_invalid_values_name_the_variable(name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({name: value})


def test_webhook_value_never_in_errors_or_repr():
    secret = "https://secret.example/abc"
    with pytest.raises(ConfigError) as error:
        load_config({"QC_RUNNER_TEAMS_WEBHOOK": secret, "QC_RUNNER_WORKERS": "0"})
    assert "secret.example" not in str(error.value)
    config = load_config({"QC_RUNNER_TEAMS_WEBHOOK": secret})
    assert "secret.example" not in repr(config)
    assert "secret.example" not in repr(deployment_platform(config, registry()))
    assert config.webhook_set is True


def test_blank_webhook_is_not_set():
    assert load_config({"QC_RUNNER_TEAMS_WEBHOOK": "  "}).webhook_set is False


def test_base_path_normalised():
    assert load_config({"QC_RUNNER_BASE_PATH": "/qc-runner/"}).base_path == "/qc-runner"
    assert load_config({"QC_RUNNER_BASE_PATH": ""}).base_path == ""


def test_env_example_lists_every_variable():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    lines = text.splitlines()
    names = [*config_module.VARIABLES, "QC_RUNNER_TAG", "HOST_AWS_DIR", "AWS_PROFILE"]  # the last three: compose
    assert len(names) > 3, "config.py names no variables"
    missing = [name for name in names if not any(re.match(rf"^#?\s*{name}=", line) for line in lines)]
    assert not missing
    removed = ["QC_RUNNER_PLATFORMS=", "QC_RUNNER_SCHEDULE", "QC_RUNNER_TIMEZONE", "QC_RUNNER_VR_FORAGING_"]
    assert not [name for name in removed if name in text]


def test_registry_workers_are_kept_unless_the_environment_sets_them():
    base = registry()["AindVrForaging"]
    custom = {"AindVrForaging": dataclasses.replace(base, workers=3)}
    assert deployment_platform(load_config({}), custom).workers == 3
    assert deployment_platform(load_config({"QC_RUNNER_WORKERS": "2"}), custom).workers == 2


def test_the_developer_environment_is_cleared(monkeypatch):
    import os

    assert [name for name in os.environ if name.startswith("QC_RUNNER_")] == ["QC_RUNNER_PLATFORMS_FILE"]


def test_the_service_runs_the_registry_platform_with_the_config(tmp_path):
    from qc_runner.service.app import Service, Settings

    config = load_config({"QC_RUNNER_OUTPUT": str(tmp_path / "out"), "QC_RUNNER_MAX_RUNTIME_HOURS": "6.5"})
    service = Service(Settings(data_dir=tmp_path / "data", scheduler=False, config=config), notifiers={})
    vrf = service.platforms["AindVrForaging"]
    assert list(service.platforms) == ["AindVrForaging"]
    assert vrf.output == str(tmp_path / "out")
    command = service.manager.command(vrf)
    assert command[command.index("--output") + 1] == str(tmp_path / "out")
    assert command[command.index("--max-runtime") + 1] == "6.5"
    assert "--back-off" in command


def test_the_service_refuses_a_registry_of_two_platforms(tmp_path):
    from qc_runner.service.app import Service, Settings

    text = EXAMPLE_REGISTRY.read_text(encoding="utf-8")
    entry = text[text.index("  - id: AindVrForaging") :].replace("id: AindVrForaging", "id: other", 1)
    two = tmp_path / "platforms.yaml"
    two.write_text(text + entry, encoding="utf-8")
    settings = Settings(data_dir=tmp_path / "data", scheduler=False, config=load_config({}), platforms_path=two)
    with pytest.raises(ConfigError, match="QC_RUNNER_PLATFORMS_FILE"):
        Service(settings, notifiers={})


def test_env_example_tag_is_a_placeholder_not_a_real_commit():
    tags = [line for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines() if line.startswith("QC_RUNNER_TAG=")]
    assert tags == ["QC_RUNNER_TAG=<full commit sha>"]  # compose fails loudly until it is set


def test_the_image_signals_the_process_group_and_runs_the_registry_platform_by_default():
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert 'ENTRYPOINT ["tini", "-g", "--", "/app/docker-entrypoint.sh"]' in dockerfile
    # No --output in the default command: QC_RUNNER_OUTPUT (or the registry's output) decides where results go.
    assert 'CMD ["run"]' in dockerfile
