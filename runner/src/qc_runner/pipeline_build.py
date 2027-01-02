"""Provenance for the last pipeline build that appended to a cache."""

import json
from importlib.metadata import PackageNotFoundError, distribution

from qc_runner.lock import store_for
from qc_runner.platforms import Platform


def publish_pipeline_build(cache: str, platform: Platform) -> None:
    """Write the pipeline identity and available installed package metadata under the run lock."""
    build = {"id": platform.id, "name": platform.name}
    if platform.package:
        build["package"] = platform.package
        try:
            installed = distribution(platform.package)
        except PackageNotFoundError:
            installed = None
        if installed is not None:
            build["version"] = installed.version
            direct_url = installed.read_text("direct_url.json")
            if direct_url:
                try:
                    commit = json.loads(direct_url)["vcs_info"]["commit_id"]
                except (KeyError, TypeError, ValueError):
                    commit = None
                if isinstance(commit, str) and commit:
                    build["commit"] = commit
    store_for(cache).write("pipeline.json", json.dumps(build, indent=2).encode("utf-8"))
