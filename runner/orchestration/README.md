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
the deployment parameters.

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
