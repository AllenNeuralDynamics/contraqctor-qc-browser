# contraqctor-qc-browser

Browse [contraqctor](https://github.com/AllenNeuralDynamics/contraqctor) QC results across sessions:
<https://allenneuraldynamics.github.io/contraqctor-qc-browser/>

## Deploy

Prefect schedules QC jobs and runs each pipeline in a separate container. The pipelines publish Parquet results
and artifacts to S3. The static Blazor WebAssembly viewer reads those results directly from S3 and deploys to
GitHub Pages on pushes to `main`.

See the [Prefect project](runner/orchestration/README.md) for deployment, Teams reporting, and release instructions.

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
uv run qc-runner run --platform AindVrForaging --dry-run --limit 1
```

