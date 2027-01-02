# Prefect orchestration

One Prefect flow launches the VR Foraging, Dynamic Foraging, and FIP images as separate batch deployments. Prefect
tracks scheduling, run state, and logs. Each image contains its own pipeline environment and publishes the same QC
format. Pipeline defaults come from the code installed in each image. The static browser reads the published result
roots.

The Prefect deployments and runner platform IDs use the upstream task-logic names `AindVrForaging`,
`AindDynamicForaging`, and `AindPhysioFip`. YAML registry overrides must use these IDs for the corresponding workers.
If the earlier Prefect deployments were already registered under short names, pause those deployments before
enabling schedules on the new names.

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

The worker process can pass through `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, and
`AWS_DEFAULT_REGION` from its environment. Use the worker's normal credential injection and keep credentials out of
the deployment parameters. On an IAM Roles Anywhere host, set `QC_AWS_PROFILE_DIR` to the existing local credential
directory, along with `AWS_PROFILE` and `AWS_CONFIG_FILE` (and `AWS_SHARED_CREDENTIALS_FILE` if used). The worker
and Docker host must see the same absolute path. The pipeline containers bind it read-only, so the absolute helper
and certificate paths in the profile still resolve. `QC_CONTAINER_MEMORY` and `QC_CONTAINER_CPUS` set optional
per-container limits.

```sh
cd runner/orchestration
uv run --locked prefect deploy --all
uv run --locked prefect worker start --pool "$QC_PREFECT_PROCESS_POOL"
```

Each deployment defaults to an on-demand dry run for one session. Set `dry_run` to `false` in Prefect to publish,
and adjust `limit` to control the batch size. Scheduled passes use the runner's existing session backoff.
To rerun specific sessions, run the corresponding deployment with `retry_session_ids` set to the exact IDs.
This run processes only those IDs, bypasses their backoff, and uses the number of requested sessions as its scope.
The dry-run option previews the selection before a write.

For production, use the same output prefix and discovery settings as the legacy service. Use the optional
`platforms_file` parameter to mount an existing deployment's YAML registry when it overrides the worker defaults.
Pause the legacy runner and let any active pass finish before enabling the writing Prefect schedule for that prefix.
Drain its queued sessions or pass their IDs to the Prefect retry input. The 15-minute `AindVrForaging` schedule is
disabled on registration. Set its publishing parameters and enable it during the cutover.

## Daily Teams digest

The `qc-teams-report/daily` deployment collects discovery and cache counts in each pipeline's own image.
It sends one Adaptive Card with separate counts and viewer links for each canonical pipeline. The same session
can contribute to more than one pipeline. A card is sent when at least one pipeline has a newly failed or flagged
session. The last sent report anchors the next reporting period, including days without a card.

Set these variables on the report worker:

- `QC_REPORT_STATE_DIR` is an existing absolute, writable directory on persistent storage. All workers that can
  run the report need to use the same state directory. For a containerized Prefect worker, mount it at the
  same absolute path on the Docker host and in the worker. Keep it separate from the active legacy database.
- `QC_RUNNER_TEAMS_WEBHOOK` is the existing Teams Workflows webhook URL.
- `QC_RUNNER_VIEWER_URL` is the optional static viewer URL used for each pipeline's results link.

The 08:00 America/Los_Angeles schedule is disabled on registration, and an on-demand run defaults to
`dry_run: true`. A preview writes the card payload to the Prefect logs. If an ingest deployment uses a
`platforms_file` override, set the same override on its item in the report's `pipelines` parameter.
Use images built with the digest code.

At cutover, turn off Teams notifications in the legacy service. To carry over its last-sent windows, seed the new
state directory with a consistent backup of the legacy `state.sqlite`. Set `dry_run: false` on the digest deployment
and enable its schedule. If changing the schedule's reporting timezone, update the flow's `timezone` parameter as well.

## Publish a versioned release

On a release workstation with Docker Buildx, GHCR write access, and GitHub release permissions, tag the merged
commit `vX.Y.Z` and push that tag. Run `runner/scripts/publish-release.sh vX.Y.Z` from its clean checkout. The script
checks the tag on GitHub, builds and publishes the three pipeline images and Prefect image for Linux amd64, then
creates the GitHub Release. All four GHCR images carry the same `X.Y.Z` tag. The on-prem Compose rollout pins that
single version in its `versions.env`.
