# FIP QC

The worker discovers raw sessions with FIP acquisition code metadata in the AIND index. For each session it
selects the longest `fib/fip_*` recording by elapsed acquisition time. It uses start/end software events,
falling back to camera metadata timestamps. Equal durations are resolved by recording name. If any recording
doesn't have usable timing yet, the worker leaves the session out of the cache for a later pass.

The worker imports the selected recording's rig-generated Contraqctor result and referenced artifacts from
`fib/contraqctor_qc/<recording>/`. If there is no rig result, it runs the pinned FIP QC on that recording.
Each published result includes `fip-recording.json` with the selected input and its duration.

Build from the repository root. Bind a mounted copy of the raw bucket that is readable by UID 10001.

```sh
docker build -f runner/pipelines/fip/Dockerfile -t qc-fip:pilot runner
docker run --rm -v /absolute/path/to/aind-open-data:/mnt/aind-open-data:ro qc-fip:pilot
```

The default command previews up to one session. For a publishing pass, append
`qc-runner run --platform AindPhysioFip --limit 1 --output <dedicated-results-root>`. Use a writable mounted directory or
an S3 results root with credentials. Open the published root in the static viewer with `?root=<results-URL>`.
The FIP and VR Foraging outputs use separate roots even when they refer to the same raw session.

See [shared Prefect deployments](../../orchestration/README.md) to run FIP from Prefect.
