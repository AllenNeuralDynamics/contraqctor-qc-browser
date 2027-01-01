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
  qc-runner run --platform AindDynamicForaging --limit 1 --output /results \
  --query '{"name":"ASSET_NAME","data_description.data_level":"raw","acquisition.data_streams.code.name":"aind-behavior-dynamic-foraging"}'
```

To open published results, serve the results root over HTTP and pass its URL as `?root=` to the existing viewer.
For browser access across origins, configure the results host to allow requests from the viewer.

See [shared Prefect deployments](../../orchestration/README.md) to run this image from Prefect.
