# contraqctor-qc-browser

Browse [contraqctor](https://github.com/AllenNeuralDynamics/contraqctor) QC results across sessions:
<https://allenneuraldynamics.github.io/contraqctor-qc-browser/>

## How it works

- The **runner** (`runner/`) is a Docker service that looks for new raw sessions every 15 minutes, runs their QC, and
  writes the results to an S3 bucket
- The **viewer** (`src/`) is a static Blazor WebAssembly app that reads those results straight from S3.

## Deploy

**Viewer:** every push to `main` publishes it to GitHub Pages.

**Runner:** every push to `main` that changes `runner/` publishes
`ghcr.io/allenneuraldynamics/contraqctor-qc-runner:<commit sha>`. Check `./runner/.env.example` for configuration settings.
A second `yaml` file is also necessary to configure the platform we are ingest data from. This file is passed as input to the `compose` command.

The VR Foraging image builds from `runner/pipelines/vr-foraging/Dockerfile` with `runner/` as the build context.
The existing `runner/Dockerfile` path is a symlink to the pipeline's Dockerfile.

```
cp runner/.env.example runner/.env      # then edit it: every setting is explained there
cp runner/examples/platforms.vr-foraging.yaml runner/platforms.yaml
docker compose -f runner/compose.service.yaml up -d
```

When upgrading an existing VR Foraging deployment, set its registry ID to `AindVrForaging` and update status-page
links to use that ID. Service history and settings are keyed by ID in SQLite, so data under the previous ID stays
under that ID. The S3 results root is configured separately.

The runner needs AWS credentials that can list, read, write, and delete under the output prefix. It has no login, so
keep it on the internal network. I strongly recommend adding prefix scoping to the credentials to prevent unwanted modifications.

The [Dynamic Foraging](runner/pipelines/dynamic-foraging/README.md) and [FIP](runner/pipelines/fip/README.md)
workers publish the same cache and artifact format for the static viewer. The
[Prefect project](runner/orchestration/README.md) can run all three pipeline images.

### Browse multiple QC pipelines

Publish `pipelines.json` alongside the viewer's `appsettings.json` to populate the Pipeline selector.
List each canonical pipeline ID and the HTTP results root that contains its `cache/` directory.
The viewer displays the pipeline ID in the selector and coverage table.
Relative roots resolve against the viewer's base URL. `DataRoot` in `appsettings.json` still sets the
initial root, and links can override it with `?root=`.

```json
[
  { "id": "AindVrForaging", "root": "results/AindVrForaging/" },
  { "id": "AindDynamicForaging", "root": "results/AindDynamicForaging/" },
  { "id": "AindPhysioFip", "root": "results/AindPhysioFip/" }
]
```

Under **Settings → Data source**, the viewer reads the package version and Git commit of the last
pipeline build that appended to the cache from `cache/pipeline.json`. Git installs report their exact
commit when it is present in the installation metadata. A cache can contain older runs or imported
results from other builds. Existing caches also work without this file.
For a deployment that supplies its own platform registry, set `package` to the installed QC distribution
to include its version.

## Develop

Viewer (.NET 10 and Node 22):

```
node scripts/vendor-duckdb.mjs && node scripts/vendor-monty.mjs     # once: libraries that are not committed
dotnet run --project src/Qc.App                                     # http://localhost:5113
dotnet test QcBrowser.slnx
```

Runner:

```
cd runner
uv run pytest
uv run qc-runner-service --platforms examples/platforms.vr-foraging.yaml --dry-run     # http://127.0.0.1:8080
```

