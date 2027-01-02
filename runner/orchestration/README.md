# Prefect orchestration

Each pipeline has its own named Prefect flow and batch deployment, backed by a shared implementation. Prefect
tracks scheduling, run state, and logs. Each image contains its own pipeline environment and publishes the same QC
format. Pipeline defaults come from the code installed in each image. The static browser reads the published result
roots.

The Prefect deployments and runner platform IDs use the upstream task-logic names `AindVrForaging`,
`AindDynamicForaging`, and `AindPhysioFip`. YAML registry overrides must use these IDs for the corresponding workers.

## Register a deployment

Use a Prefect process work pool on a host with Docker and the repository checkout. Mount `aind-open-data` on the host
before starting a run. The flow bind-mounts that path read-only into each worker. Run image builds from the
repository root with `runner/` as the context and the respective pipeline Dockerfile.

Set these variables in the environment used to register deployments:

- `QC_PREFECT_PROCESS_POOL` names the process work pool.
- `QC_ORCHESTRATION_DIR` is the absolute path to this directory on the worker host.
- `QC_RAW_DATA_MOUNT` is the absolute host path of the mounted raw bucket.
- `QC_VR_IMAGE`, `QC_DYNAMIC_IMAGE`, and `QC_FIP_IMAGE` are the image tags or digests available to Docker.
- `QC_VR_OUTPUT`, `QC_DYNAMIC_OUTPUT`, and `QC_FIP_OUTPUT` are separate writable S3 prefixes.

For IAM Roles Anywhere, set `AWS_PROFILE`, `AWS_CONFIG_FILE`, and `AWS_DEFAULT_REGION` on the worker.
On-prem these select the existing `IAmAnywhere` profile. The worker mounts the directory containing
`AWS_CONFIG_FILE` read-only into each pipeline container at the same absolute path, so the signing helper and
certificate paths still resolve. Set these values in the worker environment. `QC_CONTAINER_MEMORY` and
`QC_CONTAINER_CPUS` set optional per-container limits.

```sh
cd runner/orchestration
uv run --locked prefect deploy --all
uv run --locked prefect worker start --pool "$QC_PREFECT_PROCESS_POOL"
```

Registering makes the deployments live. Every 15 minutes `find-sessions` lists the newest sessions that need QC, up to
`limit` per pipeline, and queues one run of the pipeline's deployment for each that has none waiting or running. Each
session therefore has its own run, container, log and status. Sessions with runner errors use the runner's backoff.
A run started from the UI publishes too unless you set `dry_run` to `true` for it; without `session_ids` it processes
up to `limit` sessions in one run. Change parameters and schedules in `prefect.yaml`, because registering again
overwrites edits made in the UI.
To rerun specific sessions, run the corresponding deployment with `retry_session_ids` set to the exact IDs.
This run processes only those IDs, bypasses their backoff, and uses the number of requested sessions as its scope.
The dry-run option previews the selection before a write.

On a new output prefix, set `dry_run: true` in `prefect.yaml` first and check that the deployment selects the
expected sessions.

## QC in the Prefect UI

- **Flows** lists the three canonical pipelines and `qc-teams-report`. Use each pipeline's deployment to preview, run, or retry sessions.
- **Runs** are named after the session they process, such as `876404_2026-12-18_20-26-49`
  (`+2` when there are two more; previews and retries start with `preview ·` or `retry ·`), and tagged with its
  subject, rig and outcome, such as `qc:failed`. They go from **Queued** to **Running** to the QC outcome (**QC passed**,
  **QC warning**, **QC failed**...); **Failed** means that the job itself crashed. **Retry** on a run processes its
  session again. Filter by the tag `ingestion` to hide the `find-sessions` runs. Each
  run's **Artifacts** tab has a table of its sessions: QC outcome, viewer link, subject, rig, date and experimenters,
  from the session and rig files that the data contracts read.
- **Deployments** can be filtered by `ingestion` or `reporting`.
- **Artifacts** shows the most recent `qc-status` table with viewer links and counts for each pipeline. The Teams
  report flow refreshes it whenever it collects a digest, including days with no new problems. Run that deployment
  in preview mode to populate `qc-status-preview`.

## Daily Teams digest

The `qc-teams-report/daily` deployment collects discovery and cache counts in each pipeline's own image.
It sends one Adaptive Card with separate counts and viewer links for each canonical pipeline. The same session
can contribute to more than one pipeline. A card is sent when at least one pipeline has a newly failed or flagged
session. The last sent report anchors the next reporting period, including days without a card.

Set these variables on the report worker:

- `QC_REPORT_STATE_DIR` is an existing absolute, writable directory on persistent storage. All workers that can
  run the report need to use the same state directory. For a containerized Prefect worker, mount it at the
  same absolute path on the Docker host and in the worker.
- `QC_RUNNER_TEAMS_WEBHOOK` is the existing Teams Workflows webhook URL.
- `QC_RUNNER_VIEWER_URL` is the optional static viewer URL used for each pipeline's results link.

The digest posts to Teams at 08:00 America/Los_Angeles, and so does a run started from the UI unless you set
`dry_run` to `true` for it. A preview writes the card payload to the Prefect logs. If an ingest deployment uses a
`platforms_file` override, set the same override on its item in the report's `pipelines` parameter.

If changing the schedule's reporting timezone, update the flow's `timezone` parameter as well.

## Prefect MCP

The on-prem stack runs the [upstream Prefect MCP server](https://github.com/PrefectHQ/prefect-mcp-server)
in a dedicated container. It inspects deployments, flow runs, and logs through the Prefect API.
The status artifact lists the MCP endpoint when `QC_PREFECT_MCP_ENDPOINT` is configured. On-prem it is
`http://127.0.0.1:4201/mcp` over the operator's SSH tunnel. Configure that URL as a Streamable HTTP
server in the MCP client.

The same endpoint offers five QC result tools. Use canonical pipeline IDs such as `AindVrForaging`.

- `find_sessions`, `get_session`, and `failing_check` query the latest session and check results in the viewer's
  published Parquet caches. A session without QC may also have a runner error or a missing-session entry in
  the latest report.
- `daily_report` and `backlog_status` read snapshots collected by the Teams digest flow. Run the digest preview
  to seed them. The latest real report takes precedence over previews. Use `report_date` for a particular
  published day. The report includes up to 500 missing-session records per pipeline.

## Publish a versioned release

Push a `vX.Y.Z` tag from the merged commit. GitHub Actions builds and smoke-tests the three pipeline images and
the Prefect and Prefect MCP images for Linux amd64. It pushes the images to GHCR with the same `X.Y.Z` tag, then
creates the GitHub Release after all five pushes succeed. The on-prem Compose deployment pins that version in `versions.env`.
