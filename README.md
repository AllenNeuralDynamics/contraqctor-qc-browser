# contraqctor-qc-browser

Browse [contraqctor](https://github.com/AllenNeuralDynamics/contraqctor) QC results across sessions: which tests fail
often, and on which rigs and days.

- **contraqctor viewer** (`src/`): a static Blazor WebAssembly app published to GitHub Pages. It reads the QC cache and each
  session's results folder (`<asset name>/results.json` and `<asset name>/assets/`) straight from S3.
- **Runner** (`runner/`): a Docker image that finds raw sessions without QC, runs their pipeline's QC, writes the
  results to `s3://aind-scratch-data/vr-foraging/contraqctor-qc/` and appends them to the cache.

The two never talk to each other; S3 is the only interface.

## contraqctor viewer

The viewer is a .NET 10 Blazor WebAssembly app (`QcBrowser.slnx`): `src/Qc.Core` (models and logic, no IO), `src/Qc.Data` (reading
the cache and results), `src/Qc.App` (the UI), with xUnit tests in `tests/`. It reads from the `DataRoot` set in
`src/Qc.App/wwwroot/appsettings.json` (`https://aind-scratch-data.s3.amazonaws.com/vr-foraging/contraqctor-qc/`).
A session's results folder is the `location` column of the cache's `sessions` table, relative to that root: `<asset
name>` (so `<root><asset name>/results.json`), or `<asset name>/contraqctor_qc` for results written before the folder
was flattened, which still read. A session without a location is read from `<root><asset name>/`.

```
dotnet build QcBrowser.slnx
dotnet test QcBrowser.slnx
node scripts/vendor-duckdb.mjs          # DuckDB-WASM into src/Qc.App/wwwroot/lib/duckdb (not committed)
node scripts/vendor-monty.mjs           # Monty (the chat's Python sandbox) into src/Qc.App/wwwroot/lib/monty (not committed)
dotnet run --project src/Qc.App          # http://localhost:5113
```

Add `?root=<address>` to the page address to read another data root, for example a local folder served with
`node scripts/serve-published.mjs <folder> 8081 --data --cors` and opened with `?root=http://127.0.0.1:8081/`.

The **chat** panel (top right) answers questions about the results with Claude, called from the browser with the
user's own Anthropic API key. The key is kept in the browser's localStorage and sent only to `api.anthropic.com`. The
model can run read-only SQL over the cache, read one session's `results.json`, run Python over what it fetched (in
Monty, without network or files), and set the matrix filters.

The browser tests (`tests/e2e`, Playwright, Node 22) publish the app and run it against the synthetic fixtures in
`tests/fixtures/results` (three sessions on two rigs and their cache, made by `tests/fixtures/make-fixtures.py`; never commit real session
results there, they can hold people's names):

```
cd tests/e2e && npm ci && npx playwright-core install chromium
npm test
uv run tests/fixtures/make-fixtures.py   # rebuild the fixtures
```

Every push to `main` publishes the app to GitHub Pages
(<https://allenneuraldynamics.github.io/contraqctor-qc-browser/>) through `.github/workflows/pages.yml`.

## Runner

The runner produces the QC results the viewer reads. Each pass reads the session table, leaves out the sessions
already in the cache at `<output>/cache`, runs a contraqctor QC pipeline on each remaining raw session (read through a
mount of its raw bucket), writes `results.json` and `assets/` directly into `<output>/<asset name>/` (the cache row's
`location` is `<asset name>`), and appends the results to the cache every `--batch-size` sessions. A session that fails QC is still a processed session; a session the runner could not process
stays out of the cache and is tried again on the next pass. After each append the cache is compacted once a table has
more than `--compact-parts` parts. The exit code is non-zero only for a runner failure (an output it cannot write,
5 runner errors in a row, or runner errors with no session processed in the whole pass), so a scheduler can alert on
it. Sessions that failed QC still exit 0. At the end of a pass, the sessions that timed out or hit runner errors are
logged as a `--retry ...` line. `--retry-file <path>` reads more ids to re-run, one per line.

Before it starts, a pass writes and deletes a probe object under `<output>/cache/` (and exits 1 if it cannot), then
takes the run lock `<output>/cache/runner.lock`, a small JSON file with the host, pid, start time and heartbeat time of
the pass. The lock is created only if absent (a conditional `PutObject` on S3), its heartbeat is refreshed after each
session and each batch, and it is deleted at the end. If another pass holds it, with a heartbeat newer than `--lock-stale-after`
(default 6 hours), the new pass logs that and exits 0 without doing anything; an older lock is taken over with a
warning. `--max-runtime <hours>` stops a pass from starting new sessions after that long; it then appends what it
processed, compacts and exits.

Sessions acquired with a version the platform's pipeline cannot read are left out. The platform registry
(`runner/src/qc_runner/platforms.yaml`, or the file named by `--platforms` / `QC_RUNNER_PLATFORMS_FILE`) lists each
platform's pipeline, output, mount, metadata `query_filter` (a JSON object passed to the metadata database verbatim;
`--query` or `QC_RUNNER_QUERY` replaces it), `version_code_name` and `supported_versions` rules. A pass uses the
platform named by `--platform`, else the one whose `pipeline` is `--pipeline`. Each runner error (a memory stop included) is recorded in
`<output>/cache/runner-errors.json` with its attempts; with `--back-off` a session is retried 15, 30 and 60 minutes after
its 1st, 2nd and 3rd failure, and flagged after the 4th: never retried automatically again. Only a manual retry (a
`--retry` id, or a run without `--back-off`) clears the flag and resets its attempts. For VR Foraging, sessions from 1.0 on are read natively, 0.6 sessions through the v1 contract, and the
sessions before 0.6 (3,553 today) are not run. `--include-unsupported` runs them anyway.

It is a Python 3.12 project managed with [uv](https://docs.astral.sh/uv/) (`runner/`). QC pipelines are found through
the `contraqctor.qc_pipelines` entry point group; VrForaging's `aind-behavior-vr-foraging[data]` registers
`vr_foraging`.

```
cd runner
uv sync
uv run pytest
uv run qc-runner pipelines                    # list the installed pipelines
uv run qc-runner run --pipeline vr_foraging --session-table <url> --output <s3 url or folder> \
    --mount s3://aind-open-data/=<local mount> --dry-run --limit 3
```

`.github/workflows/runner.yml` lints and tests it on every change under `runner/`.

### Docker image

Every push to `main` that touches `runner/` publishes `ghcr.io/allenneuraldynamics/contraqctor-qc-runner:latest` and
`:<commit sha>`; a manual run of `.github/workflows/runner-image.yml` publishes `:<commit sha>`, and `:latest` only when
run on `main`. Pull requests only build and smoke-check the image, without permission to publish. The image runs
`tini` as PID 1, so `docker stop` reaches the runner and leftover pipeline processes are reaped. With no arguments,
the image runs the VrForaging pass against S3:

```
run --pipeline vr_foraging
    --session-table https://aind-scratch-data.s3.amazonaws.com/vr-foraging/vr-foraging-dataset/session.parquet
    --output s3://aind-scratch-data/vr-foraging/contraqctor-qc
    --mount s3://aind-open-data/=/mnt/aind-open-data
```

For `run`, the entrypoint fills in any of those four options you leave out, and mounts `aind-open-data` read-only at
`/mnt/aind-open-data` with [Mountpoint for Amazon S3](https://github.com/awslabs/mountpoint-s3)
(`mount-s3 --read-only --no-sign-request`) unless something is already mounted there. Mountpoint needs FUSE, so the
container needs `--device /dev/fuse --cap-add SYS_ADMIN`; `pipelines` needs neither.

```
docker run --rm ghcr.io/allenneuraldynamics/contraqctor-qc-runner pipelines
docker run --rm --device /dev/fuse --cap-add SYS_ADMIN \
    -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION=us-west-2 \
    ghcr.io/allenneuraldynamics/contraqctor-qc-runner                      # the nightly pass
docker run --rm --device /dev/fuse --cap-add SYS_ADMIN -v ~/.aws:/root/.aws:ro -e AWS_PROFILE=<profile> \
    ghcr.io/allenneuraldynamics/contraqctor-qc-runner run --dry-run --limit 3
```

AWS credentials are needed only to read and write the output under `s3://aind-scratch-data` (the raw data is read
without signing). They come from the standard AWS variables (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_SESSION_TOKEN`, `AWS_PROFILE`, ...) passed with `-e`, or from a `~/.aws` folder mounted at `/root/.aws`; on EC2 or
ECS the instance or task role is used. The identity needs:

- read on the session table: the default `https://` URL is read anonymously, so this matters only if you pass it as
  `s3://aind-scratch-data/vr-foraging/vr-foraging-dataset/session.parquet` (`s3:GetObject` on that key);
- nothing on `aind-open-data`, which is public and read anonymously;
- on `aind-scratch-data`: `s3:ListBucket` for the output prefix, `s3:GetBucketLocation`, and `s3:GetObject`,
  `s3:PutObject` and `s3:DeleteObject` on the objects under the output prefix. `PutObject` and `DeleteObject` also
  cover the run lock and the probe object in `cache/` (the lock's conditional create is a `PutObject` with
  `If-None-Match`), and compaction deletes the cache parts it retires.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::aind-scratch-data",
      "Condition": {"StringLike": {"s3:prefix": ["vr-foraging/contraqctor-qc", "vr-foraging/contraqctor-qc/*"]}}
    },
    {
      "Effect": "Allow",
      "Action": "s3:GetBucketLocation",
      "Resource": "arn:aws:s3:::aind-scratch-data"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::aind-scratch-data/vr-foraging/contraqctor-qc/*"
    }
  ]
}
```

`s3:GetBucketLocation` is needed because s3fs's `mkdir` checks that the bucket exists: it calls `HeadBucket`, and then
`GetBucketLocation` if that fails. `HeadBucket` is allowed by `s3:ListBucket` on the bucket itself, which a
`ListBucket` statement with an `s3:prefix` condition does not grant (a `HeadBucket` request has no prefix), so with the
policy above the check goes through `GetBucketLocation`.

Schedule it once a night (for example a cron job or an EventBridge scheduled task at 02:00, after the session table
is refreshed), and alert on a non-zero exit. A pass only processes new sessions, so a missed night is caught up by the
next one; `--limit` caps a pass, and `--retry <session_id>` re-runs a session. The run lock keeps a pass that is still
running from overlapping the next night's.

To work through a large backlog (the first passes have thousands of sessions at about 13 s each, more than a day of
work), give each nightly pass `--max-runtime 20` so it finishes before the next one starts, and use `--limit` to cap
the sessions a pass takes on, for example `run --max-runtime 20 --limit 5000`. Each pass picks up where the last one
stopped.

### Service

`qc-runner-service` (in the same package, `runner/src/qc_runner/service/`) is a small web service around the runner:

- the status page of its platform at `/p/<platform>`: the backlog, the recent runs, the versions and the daily report;
- Run now, Retry failed and Pause buttons;
- a pass every `QC_RUNNER_INTERVAL_MINUTES` (15 by default), when none is going and runs are not paused;
- a daily Microsoft Teams report at `QC_RUNNER_REPORT_TIME` (`08:00[America/Los_Angeles]` by default), sent only when
  a session newly failed QC or hit a runner error since the last report sent;
- a read-only MCP endpoint at `/mcp`.

A deployment runs one platform: the single entry of its platform registry, configured by the environment (see
`runner/.env.example`). Each run is a `qc-runner run` subprocess, so a crash cannot take the service down. A scheduled
pass that found nothing pending, or that another process's run lock kept from starting, leaves no row in the run
history; a manual run is recorded as skipped when the S3 run lock is held. The automatic passes run with `--back-off`, so
broken sessions never block the older ones; the status page lists the flagged sessions with a Retry button each and a
"Retry all flagged" one. The Teams notifications are off by default: the daily report is evaluated every day but sent
only once they are turned on (status page toggle; its period then starts no earlier than that). "Send a test" works
either way. The state (runs, notification settings, the re-run queue) is a SQLite file in `--data-dir`.
The same data is served as JSON under `/api/` (see `/api/docs`).

**It has no login, so it must only be reachable from the internal network.** It binds to `127.0.0.1` unless `--host`
says otherwise. It answers only to the host names `127.0.0.1`, `localhost`, the `--public-url` host and any
`--allowed-host`, which protects against DNS rebinding. Its pages cannot be framed. Every POST must come from the same
origin and carry the page's form token.

```
cd runner
uv run qc-runner-service --dry-run                     # http://127.0.0.1:8080, runs only list what they would do
uv run qc-runner-service --platforms my-platforms.yaml --data-dir ./service-data --port 8080  # one platform in it
```

To try it against a local output folder, copy `platforms.yaml`, set `output` to the folder (its cache is
`<output>/cache`) and `mount` to a local folder, and pass the copy with `--platforms`.

In Docker, `serve` mounts `aind-open-data` like `run` does (without credentials: the bucket is public) and starts the
service. `runner/compose.service.yaml` is an example: `docker compose -f runner/compose.service.yaml up -d`. It mounts
the host's AWS folder `HOST_AWS_DIR` read-only at the same absolute path in the container and sets
`AWS_CONFIG_FILE=$HOST_AWS_DIR/config`, so a profile whose `credential_process` names absolute paths (IAM Roles
Anywhere) works as on the host; `AWS_PROFILE` is passed through.

Notifications go to a Teams channel through a Workflows webhook:

1. In Teams, open the channel's **...** menu, choose **Workflows**, then the template **Post to a channel when a
   webhook request is received**.
2. Name it, pick the team and the channel, and create it.
3. Copy the URL the last step shows.
4. Give that URL to the service in `QC_RUNNER_TEAMS_WEBHOOK` (the variable named by the platform's
   `notifications.webhook_env`), for example in the untracked `.env` file next to the compose file.

The URL is a secret: it is never logged or shown. Use **Send a test** on the status page to check it; a test is
always sent, whatever the day's problems.
