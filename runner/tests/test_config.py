"""The runner's configuration from the environment (``.env``)."""

import dataclasses
import re
from pathlib import Path

import pytest

from qc_runner import config as config_module
from qc_runner.config import ConfigError, enabled_platforms, env_prefix, load_config
from qc_runner.platforms import DEFAULT_CONFIG, load_platforms

ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"
P = "QC_RUNNER_VR_FORAGING_"


def registry():
    return load_platforms(DEFAULT_CONFIG)


def test_env_prefix():
    assert env_prefix("vr-foraging") == "QC_RUNNER_VR_FORAGING_"


def test_defaults():
    config = load_config({})
    assert config.platforms == ("vr-foraging",)
    assert config.schedule == "02:00"
    assert config.max_runtime_hours == 20
    assert config.report_time == "08:00"
    assert config.timezone == "America/Los_Angeles"
    assert config.public_url is None
    assert config.worker_memory_gb == 1.25
    assert config.mount_memory_mb == 512
    assert config.base_path == ""
    vrf = config.per_platform["vr-foraging"]
    assert vrf.workers is None  # unset: the registry's value is kept
    assert enabled_platforms(config, registry())["vr-foraging"].workers == 1
    assert vrf.output is None and vrf.acquisition_type is None and vrf.viewer_url is None
    assert vrf.webhook_set is False


def test_empty_schedule_means_no_nightly_run():
    assert load_config({"QC_RUNNER_SCHEDULE": ""}).schedule is None


def test_platform_overrides():
    environ = {f"{P}OUTPUT": "s3://b/x", f"{P}ACQUISITION_TYPE": "Foo", f"{P}WORKERS": "2"}
    vrf = enabled_platforms(load_config(environ), registry())["vr-foraging"]
    assert vrf.output == "s3://b/x"
    assert vrf.acquisition_type == "Foo"
    assert vrf.workers == 2


def test_enabled_platforms_keeps_registry_values_and_applies_the_global_schedule():
    base = registry()["vr-foraging"]
    vrf = enabled_platforms(load_config({"QC_RUNNER_SCHEDULE": "03:30"}), registry())["vr-foraging"]
    assert vrf.output == base.output
    assert vrf.acquisition_type == "AindVrForaging"
    assert vrf.schedule == "03:30"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QC_RUNNER_PLATFORMS", "nope"),
        (f"{P}WORKERS", "0"),
        (f"{P}WORKERS", "two"),
        ("QC_RUNNER_REPORT_TIME", "25:00"),
        ("QC_RUNNER_REPORT_TIME", "\u00b2:00"),
        ("QC_RUNNER_SCHEDULE", "02:\u0663\u0660"),
        ("QC_RUNNER_SCHEDULE", "2am"),
        ("QC_RUNNER_BASE_PATH", "no-slash"),
        ("QC_RUNNER_PUBLIC_URL", "ftp://x"),
        ("QC_RUNNER_TIMEZONE", "Mars/Olympus"),
        ("QC_RUNNER_MAX_RUNTIME_HOURS", "-1"),
        ("QC_RUNNER_WORKER_MEMORY_GB", "nan"),
        ("QC_RUNNER_MOUNT_MEMORY_MB", "0"),
        ("QC_RUNNER_MOUNT_MEMORY_MB", "511"),  # mount-s3 --memory-target's minimum is 512 MiB
        (f"{P}OUTPUT", "http://example.org/x"),
        (f"{P}VIEWER_URL", "nope"),
    ],
)
def test_invalid_values_name_the_variable(name, value):
    with pytest.raises(ConfigError, match=name):
        enabled_platforms(load_config({name: value}), registry())


def test_webhook_value_never_in_errors_or_repr():
    secret = "https://secret.example/abc"
    with pytest.raises(ConfigError) as error:
        load_config({f"{P}TEAMS_WEBHOOK": secret, f"{P}WORKERS": "0"})
    assert "secret.example" not in str(error.value)
    config = load_config({f"{P}TEAMS_WEBHOOK": secret})
    assert "secret.example" not in repr(config)
    assert "secret.example" not in repr(enabled_platforms(config, registry()))
    assert config.per_platform["vr-foraging"].webhook_set is True


def test_blank_webhook_is_not_set():
    assert load_config({f"{P}TEAMS_WEBHOOK": "  "}).per_platform["vr-foraging"].webhook_set is False


def test_base_path_normalised():
    assert load_config({"QC_RUNNER_BASE_PATH": "/qc-runner/"}).base_path == "/qc-runner"
    assert load_config({"QC_RUNNER_BASE_PATH": ""}).base_path == ""


def test_several_platforms_get_their_own_variables():
    config = load_config({"QC_RUNNER_PLATFORMS": "vr-foraging, other", "QC_RUNNER_OTHER_WORKERS": "3"})
    assert config.platforms == ("vr-foraging", "other")
    assert config.per_platform["other"].workers == 3


def test_env_example_lists_every_variable():
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    names = [*config_module.VARIABLES, *(f"{P}{suffix}" for suffix in config_module.PLATFORM_VARIABLES)]
    names.append("QC_RUNNER_TAG")  # read by compose.service.yaml
    assert len(names) > 1, "config.py names no variables"
    missing = [name for name in names if not any(re.match(rf"^#?\s*{name}=", line) for line in lines)]
    assert not missing


def test_registry_workers_are_kept_unless_the_environment_sets_them():
    base = registry()["vr-foraging"]
    custom = {"vr-foraging": dataclasses.replace(base, workers=3)}
    assert enabled_platforms(load_config({}), custom)["vr-foraging"].workers == 3
    assert enabled_platforms(load_config({f"{P}WORKERS": "2"}), custom)["vr-foraging"].workers == 2


def test_the_developer_environment_is_cleared(monkeypatch):
    import os

    assert not [name for name in os.environ if name.startswith("QC_RUNNER_")]


def test_the_service_runs_the_enabled_platforms_with_the_config(tmp_path):
    from qc_runner.service.app import Service, Settings

    config = load_config(
        {f"{P}OUTPUT": str(tmp_path / "out"), "QC_RUNNER_MAX_RUNTIME_HOURS": "6.5", "QC_RUNNER_SCHEDULE": "03:00"}
    )
    service = Service(Settings(data_dir=tmp_path / "data", scheduler=False, config=config), notifiers={})
    vrf = service.platforms["vr-foraging"]
    assert list(service.platforms) == ["vr-foraging"]
    assert vrf.output == str(tmp_path / "out") and vrf.schedule == "03:00"
    command = service.manager.command(vrf)
    assert command[command.index("--output") + 1] == str(tmp_path / "out")
    assert command[command.index("--max-runtime") + 1] == "6.5"
