"""Configuration shared by pipeline runners and the Teams report."""

import json

import pytest
from conftest import EXAMPLE_REGISTRY

from qc_runner.config import apply_env, load_config
from qc_runner.platforms import ConfigError, load_platforms


def test_pipeline_environment_overrides():
    platform = load_platforms(EXAMPLE_REGISTRY)["AindVrForaging"]
    assert apply_env(platform, load_config({})) == platform
    assert load_config({}).worker_memory_gb == 1.25

    query = {"x": {"$gte": "1.0"}}
    config = load_config(
        {
            "QC_RUNNER_OUTPUT": "/tmp/qc-output",
            "QC_RUNNER_WORKERS": "3",
            "QC_RUNNER_QUERY": json.dumps(query),
            "QC_RUNNER_VIEWER_URL": "https://viewer.example/",
            "QC_RUNNER_WORKER_MEMORY_GB": "2.5",
        }
    )
    overridden = apply_env(platform, config)
    assert overridden.output == "/tmp/qc-output"
    assert overridden.workers == 3
    assert overridden.query_filter == query
    assert overridden.viewer_url == "https://viewer.example"
    assert config.worker_memory_gb == 2.5


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QC_RUNNER_OUTPUT", "https://viewer.example"),
        ("QC_RUNNER_WORKERS", "0"),
        ("QC_RUNNER_VIEWER_URL", "s3://bucket"),
        ("QC_RUNNER_WORKER_MEMORY_GB", "inf"),
        ("QC_RUNNER_QUERY", "[]"),
    ],
)
def test_invalid_values_name_the_variable(name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({name: value})


def test_query_value_omitted_from_errors_and_repr():
    with pytest.raises(ConfigError, match="QC_RUNNER_QUERY") as error:
        load_config({"QC_RUNNER_QUERY": '{"x": "VerySpecificValue",'})
    assert "VerySpecificValue" not in str(error.value)
    assert "VerySpecificValue" not in repr(load_config({"QC_RUNNER_QUERY": '{"x": "VerySpecificValue"}'}))
