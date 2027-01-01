# Dynamic Foraging QC pilot

This image pins the upstream Contraqctor 0.7 port at `304fe91`. The adapter calls upstream `DataQcCli` and the
shared runner publishes its results and Parquet cache. The pilot uses a dedicated Dynamic Foraging result root.

## Build and preview

Run from the repository root. The raw data path on the Docker host must contain the mounted `aind-open-data` bucket
and be readable by UID 10001. Supply AWS credentials through the deployment's normal mechanism if its output
root requires them.

```sh
docker build -f runner/pipelines/dynamic-foraging/Dockerfile -t qc-dynamic-foraging:pilot runner
docker run --rm -v /absolute/path/to/aind-open-data:/mnt/aind-open-data:ro qc-dynamic-foraging:pilot
```

The default container command previews up to one pending session. To publish QC for a known asset, run the command
below with the target asset name and a dedicated writable results root. Pass through AWS credentials for an S3 root.

```sh
docker run --rm -v /absolute/path/to/aind-open-data:/mnt/aind-open-data:ro \
  -v /absolute/path/to/writable-results:/results qc-dynamic-foraging:pilot \
  qc-runner run --platform dynamic-foraging --limit 1 --output /results \
  --query '{"name":"ASSET_NAME","data_description.data_level":"raw","acquisition.data_streams.code.name":"aind-behavior-dynamic-foraging"}'
```

To open published results, serve the results root over HTTP and pass its URL as `?root=` to the existing viewer.
For browser access across origins, configure the results host to allow requests from the viewer.

## Prefect

Use an existing Docker work pool and worker. The image must be available to that worker, and the mount path must
exist on the worker's Docker host. Configure AWS credentials on the work pool for a writable S3 results root.

```sh
cd runner/pipelines/dynamic-foraging
export QC_DYNAMIC_IMAGE=qc-dynamic-foraging:pilot
export QC_PREFECT_DOCKER_POOL=qc-docker
export QC_RAW_DATA_MOUNT=/absolute/path/to/aind-open-data
export QC_DYNAMIC_OUTPUT=s3://your-bucket/dynamic-foraging/qc
uv run --locked prefect deploy --name pilot
```

The deployment is on demand, with a one-session dry run by default. To publish, start a run in the Prefect UI and set
`dry_run` to `false`. Prefect records the pass status and runner logs. The published QC results show the individual
session outcomes, including failed checks.
