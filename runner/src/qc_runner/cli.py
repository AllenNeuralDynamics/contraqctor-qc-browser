"""Command line entry point: ``qc-runner``."""

import argparse
import sys

from qc_runner.pipelines import ENTRY_POINT_GROUP, Pipeline, load_pipelines

NO_PIPELINES = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qc-runner", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pipelines", help="list the installed QC pipelines")
    run = commands.add_parser("run", help="run a pipeline's QC on the sessions that have none yet")
    run.add_argument("--pipeline", required=True, help="entry point name of the pipeline to run")
    return parser


def _no_pipelines() -> int:
    print(f"No pipelines installed (entry point group '{ENTRY_POINT_GROUP}').", file=sys.stderr)
    return NO_PIPELINES


def _pipelines() -> int:
    installed = load_pipelines()
    if not installed:
        return _no_pipelines()
    for name in sorted(installed):
        print(name)
    return 0


def _select(name: str) -> Pipeline | int:
    """Returns the named pipeline, or an exit code after reporting why it cannot be used."""
    installed = load_pipelines()
    if not installed:
        return _no_pipelines()
    if name not in installed:
        print(
            f"Unknown pipeline '{name}'. Installed pipelines: {', '.join(sorted(installed))}.",
            file=sys.stderr,
        )
        return 1
    return installed[name]


def _run(args: argparse.Namespace) -> int:
    pipeline = _select(args.pipeline)
    if isinstance(pipeline, int):
        return pipeline
    print(f"Pipeline '{args.pipeline}' found; running sessions is not implemented yet.", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "pipelines":
        return _pipelines()
    return _run(args)


if __name__ == "__main__":
    sys.exit(main())
