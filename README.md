# contraqctor-qc-browser

Browse [contraqctor](https://github.com/AllenNeuralDynamics/contraqctor) QC results across sessions: which tests fail
often, and on which rigs and days.

- **Browser** (`src/`): a static Blazor WebAssembly app published to GitHub Pages. It reads the QC cache and each
  session's `contraqctor_qc/` folder straight from S3.
- **Runner** (`runner/`): a Docker image that finds raw sessions without QC, runs their pipeline's QC, writes the
  results to `s3://aind-scratch-data/vr-foraging/contraqctor-qc/` and appends them to the cache.

The two never talk to each other; S3 is the only interface.

## Browser

A .NET 10 Blazor WebAssembly app (`QcBrowser.slnx`): `src/Qc.Core` (models and logic, no IO), `src/Qc.Data` (reading
the cache and results), `src/Qc.App` (the UI), with xUnit tests in `tests/`. It reads from the `DataRoot` set in
`src/Qc.App/wwwroot/appsettings.json` (`https://aind-scratch-data.s3.amazonaws.com/vr-foraging/contraqctor-qc/`).

```
dotnet build QcBrowser.slnx
dotnet test QcBrowser.slnx
node scripts/vendor-duckdb.mjs          # DuckDB-WASM into src/Qc.App/wwwroot/lib/duckdb (not committed)
dotnet run --project src/Qc.App          # http://localhost:5113
```

Every push to `main` publishes the app to GitHub Pages
(<https://allenneuraldynamics.github.io/contraqctor-qc-browser/>) through `.github/workflows/pages.yml`.
