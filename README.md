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
The cache's `manifest.json` is read without the browser's HTTP cache on every load; the Parquet parts it lists are
downloaded whole (six at a time), kept in the browser's Cache Storage (`qc-cache-parts-v1`; a part is immutable and
uniquely named, and one the manifest no longer lists is evicted) and handed to DuckDB-WASM in memory. Without Cache
Storage (outside a secure context) they are downloaded on each page load; a part that cannot be fetched at all (for
example without CORS) is read by DuckDB over HTTP instead.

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
stays out of the cache and is tried again on the next pass. After each append the cache is compacted to one Parquet
file per table (so the viewer reads 3 files); the parts a compaction replaces are deleted 24 hours later. The exit code is non-zero only for a runner failure (an output it cannot write,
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
(the file named by `--platforms` / `QC_RUNNER_PLATFORMS_FILE`; none is packaged, see `runner/examples/platforms.vr-foraging.yaml`) lists each
platform's pipeline, output, mount, metadata `query_filter` (a JSON object passed to the metadata database verbatim;
`--query` or `QC_RUNNER_QUERY` replaces it), `version_code_name` and `supported_versions` rules. A pass uses the
platform named by `--platform`, else the one whose `pipeline` is `--pipeline`, else the registry's only platform, with
the environment's values applied exactly as the service applies them: `--pipeline`, `--output` (`QC_RUNNER_OUTPUT`
when set), `--mount` and `--workers` (`QC_RUNNER_WORKERS`) default to the platform's, so a bare `qc-runner run` runs
what the service's passes run and writes where they write. Before processing, a pass checks that each raw data mount
can be read (its folder and one entry); if not, it logs "Raw data mount unavailable", processes nothing and exits 1,
so no session is cached as a QC error for want of its data. A session whose error comes with an unreadable mount is
not cached or held back, and 5 of them in a row stop the pass. Each runner error (a memory stop included) is recorded in
`<output>/cache/runner-errors.json` with its attempts; with `--back-off` a session is retried 15, 30 and 60 minutes after
its 1st, 2nd and 3rd failure, and flagged after the 4th: never retried automatically again. Only a manual retry (a
`--retry` id, or a run without `--back-off`) clears the flag and resets its attempts. For VR Foraging, the registry's
query (or `QC_RUNNER_QUERY`) finds only the sessions acquired with 1.0 or later, and its `supported_versions` rules
run those; a session of another version is left out unless `--include-unsupported`.

It is a Python 3.12 project managed with [uv](https://docs.astral.sh/uv/) (`runner/`). QC pipelines are found through
the `contraqctor.qc_pipelines` entry point group. Task packages ship no runner glue, so the runner registers its own
adapters (`runner/src/qc_runner/adapters/`) in `runner/pyproject.toml`: `vr_foraging` runs the QC of
`aind-behavior-vr-foraging[data]`.

```
cd runner
uv sync
uv run pytest
uv run qc-runner pipelines                    # list the installed pipelines
uv run qc-runner run --platforms runner/examples/platforms.vr-foraging.yaml --pipeline vr_foraging \
    --session-table <url> --output <s3 url or folder> --mount s3://aind-open-data/=<local mount> --dry-run --limit 3
```

`.github/workflows/runner.yml` lints and tests it on every change under `runner/`.

### Docker image

Every push to `main` that touches `runner/` publishes `ghcr.io/allenneuraldynamics/contraqctor-qc-runner:latest` and
`:<commit sha>`; a manual run of `.github/workflows/runner-image.yml` publishes `:<commit sha>`, and `:latest` only when
run on `main`. Pull requests only build and smoke-check the image, without permission to publish. The image runs
`tini` as PID 1, so `docker stop` reaches the runner and leftover pipeline processes are reaped. The entrypoint mounts
the raw bucket as root and then runs everything else as the unprivileged user `qcrunner` (uid/gid 10001; see
[Deployment](#deployment)). With no arguments, the image runs `run`: one VrForaging pass of the registry's platform,
whose sessions are found in the metadata database and whose results go to `QC_RUNNER_OUTPUT` when it is set, else to
the registry's output (`s3://aind-scratch-data/vr-foraging/contraqctor-qc`).

For `run`, the entrypoint adds `--mount s3://aind-open-data/=/mnt/aind-open-data` unless a `--mount` is given, and
mounts `aind-open-data` read-only at
`/mnt/aind-open-data` with [Mountpoint for Amazon S3](https://github.com/awslabs/mountpoint-s3)
(`mount-s3 --read-only --no-sign-request`) unless something is already mounted there. Mountpoint needs FUSE, so the
container needs `--device /dev/fuse --cap-add SYS_ADMIN`; `pipelines` needs neither.

```
docker run --rm ghcr.io/allenneuraldynamics/contraqctor-qc-runner pipelines
docker run --rm --device /dev/fuse --cap-add SYS_ADMIN \
    -v ./platforms.yaml:/config/platforms.yaml:ro -e QC_RUNNER_PLATFORMS_FILE=/config/platforms.yaml \
    -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION=us-west-2 \
    ghcr.io/allenneuraldynamics/contraqctor-qc-runner                      # one pass with the defaults
docker run --rm --device /dev/fuse --cap-add SYS_ADMIN -v ~/.aws:/home/qcrunner/.aws:ro -e AWS_PROFILE=<profile> \
    -v ./platforms.yaml:/config/platforms.yaml:ro -e QC_RUNNER_PLATFORMS_FILE=/config/platforms.yaml \
    ghcr.io/allenneuraldynamics/contraqctor-qc-runner run --dry-run --limit 3
```

AWS credentials are needed only to read and write the output under `s3://aind-scratch-data` (the raw data is read
without signing). They come from the standard AWS variables (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_SESSION_TOKEN`, `AWS_PROFILE`, ...) passed with `-e`, or from a `~/.aws` folder mounted at `/home/qcrunner/.aws`
(its files readable by uid 10001); on EC2 or ECS the instance or task role is used. The identity needs:

- read on the session table: the default `https://` URL is read anonymously, so this matters only if you pass it as
  `s3://aind-scratch-data/vr-foraging/vr-foraging-dataset/session.parquet` (`s3:GetObject` on that key);
- nothing on `aind-open-data`, which is public and read anonymously;
- on `aind-scratch-data`: `s3:ListBucket` for the output prefix, `s3:GetBucketLocation`, and `s3:GetObject`,
  `s3:PutObject` and `s3:DeleteObject` on the objects under the output prefix. `PutObject` and `DeleteObject` also
  cover the run lock and the probe object in `cache/` (the lock's conditional create is a `PutObject` with
  `If-None-Match`), and the cache is compacted to one Parquet file per table after every batch, so the viewer reads
  3 files; the parts a compaction replaces are deleted 24 hours later.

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

The service (below) runs a pass every 15 minutes. To use the bare CLI without it, schedule the passes yourself (for
example a cron job or an EventBridge scheduled task) and alert on a non-zero exit. A pass only processes new sessions,
so a missed pass is caught up by the next one; `--limit` caps a pass, and `--retry <session_id>` re-runs a session.
The run lock keeps a pass that is still running from overlapping the next scheduled one.

To work through a large backlog (the first passes have thousands of sessions at about 13 s each, more than a day of
work), give each scheduled pass a `--max-runtime` so no single pass holds the run lock for days (the service uses
`QC_RUNNER_MAX_RUNTIME_HOURS`, 6 by default), and use `--limit` to cap the sessions a pass takes on, for example
`run --max-runtime 6 --limit 5000`. Each pass picks up where the last one stopped.

### Service

`qc-runner-service` (in the same package, `runner/src/qc_runner/service/`) is a small web service around the runner:

- four pages for its platform, in the QC viewer's style: the **Overview** at `/p/<platform>` (whether a pass is
  running, idle or paused, with Run now, Pause/Resume and the Teams report Off/On switch; the progress over the
  sessions this runner can read; what needs attention: the flagged sessions, each with Retry, and the sessions that
  newly failed QC, with a link to the viewer; the workers, live; the recent runs), the **Queue** (the sessions to go,
  filtered by new, retrying or queued by hand, and a form to run a session again), **Runs** (each run with its
  sessions and the end of its log) and **Settings** (a preview of the Teams card with "Send a test message", the
  settings in effect with where each comes from, and the `claude mcp add` line);
- a pass every `QC_RUNNER_INTERVAL_MINUTES` (15 by default), when none is going and runs are not paused; the Overview
  shows when the next pass is;
- a daily Microsoft Teams report at `QC_RUNNER_REPORT_TIME` (`08:00[America/Los_Angeles]` by default), sent only when
  a session newly failed QC or was newly flagged since the last report sent;
- a read-only MCP endpoint at `/mcp`.

A deployment runs one platform: the single entry of its platform registry, configured by the environment (see
`runner/.env.example`). Each run is a `qc-runner run` subprocess, so a crash cannot take the service down. A scheduled
pass that found nothing pending, or that another process's run lock kept from starting, leaves no row in the run
history; a manual run is recorded as skipped when the S3 run lock is held. The automatic passes run with `--back-off`, so
broken sessions never block the older ones; the Overview lists the flagged sessions with a Retry button each and a
"Retry all flagged" one. The Teams notifications are off by default: the daily report is evaluated every day but sent
only once they are turned on (the Overview's Teams report switch; its period then starts no earlier than that). "Send
a test message" (Settings) works either way. The state (runs, notification settings, the re-run queue) is a SQLite file in `--data-dir`.
The same data is served as JSON under `/api/` (see `/api/docs`).

**It has no login, so it must only be reachable from the internal network.** It binds to `127.0.0.1` unless `--host`
says otherwise. It answers only to the host names `127.0.0.1`, `localhost`, the `--public-url` host and any
`--allowed-host`, which protects against DNS rebinding. Its pages cannot be framed. Every POST must come from the same
origin and carry the page's form token.

```
cd runner
uv run qc-runner-service --platforms examples/platforms.vr-foraging.yaml --dry-run                     # http://127.0.0.1:8080, runs only list what they would do
uv run qc-runner-service --platforms my-platforms.yaml --data-dir ./service-data --port 8080  # one platform in it
```

To try it against a local output folder, copy `runner/examples/platforms.vr-foraging.yaml`, set `output` to the folder (its cache is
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

The URL is a secret: it is never logged or shown. Use **Send a test message** on the Settings page to check it; a test is
always sent, whatever the day's problems.

### Deployment

The image is public on GHCR (the repository stays private):
`ghcr.io/allenneuraldynamics/contraqctor-qc-runner:<full commit sha>`, published by the runner-image workflow for each
commit on `main`. A deployment pins one of those tags in `QC_RUNNER_TAG`; it never uses `:latest`.

**Configuration.** Everything is read from the `.env` file next to `runner/compose.service.yaml` (git-ignored; start
from [`runner/.env.example`](runner/.env.example)), once at start: restart the container to apply a change. The
Settings page shows the values in effect and where each comes from.

| Variable | Default | What it is |
|---|---|---|
| `QC_RUNNER_OUTPUT` | the registry's (`s3://aind-scratch-data/vr-foraging/contraqctor-qc`) | where the results and the cache go (s3:// or a path) |
| `QC_RUNNER_WORKERS` | the registry's (1) | sessions processed at once |
| `QC_RUNNER_TEAMS_WEBHOOK` | not set | the Teams Workflows webhook URL; a secret, never logged, stored or shown (the page says set or not set) |
| `QC_RUNNER_VIEWER_URL` | the public QC browser | the viewer linked from the pages and reports |
| `QC_RUNNER_QUERY` | the registry's `query_filter` | the metadata-DB filter, a JSON object in single quotes |
| `QC_RUNNER_INTERVAL_MINUTES` | `15` | minutes between the starts of two passes (at least 5; empty or 0: no automatic pass) |
| `QC_RUNNER_MAX_RUNTIME_HOURS` | `6` | a pass starts no new session after this many hours |
| `QC_RUNNER_REPORT_TIME` | `08:00[America/Los_Angeles]` | when the daily report is due; its zone is the "local day" (or `HH:MMZ`, `HH:MM±HH:MM`) |
| `QC_RUNNER_PUBLIC_URL` | not set | the URL people use, with the base path (report links, the MCP line) |
| `QC_RUNNER_BASE_PATH` | empty (served at `/`) | the URL prefix behind a reverse proxy that does not strip it |
| `QC_RUNNER_WORKER_MEMORY_GB` | `1.25` | per-session memory cap |
| `QC_RUNNER_MOUNT_MEMORY_MB` | `512` | mount-s3's memory target (at least 512) |
| `QC_RUNNER_PLATFORMS_FILE` | (required) | the platform registry file; the service needs one with exactly one platform |
| `QC_RUNNER_TAG` | required | the image tag compose runs (a full commit sha) |
| `HOST_AWS_DIR` | required | the host's AWS folder, mounted read-only at the same absolute path |
| `AWS_PROFILE` | required | the profile of the output credentials (`IAmAnywhere` on the VM) |

**Running it.**

```
cp runner/.env.example runner/.env      # then edit it
docker compose -f runner/compose.service.yaml up -d
docker compose -f runner/compose.service.yaml logs -f
```

**The container's user.** The container starts as root, and root does only three things: it mounts
`s3://aind-open-data` with `mount-s3 --read-only --no-sign-request --allow-other` (FUSE needs root and the
`/dev/fuse` device with `SYS_ADMIN`; `--allow-other` lets other users read the mount, and as root it needs no
`user_allow_other` in `/etc/fuse.conf`), checks that `qcrunner` can read the mount, and hands the data folder (`/data`)
to `qcrunner` when it is still owned by root (a volume from an image that ran as root). It then execs the command as
`qcrunner` (uid/gid 10001) through `setpriv` with no inheritable or bounding capabilities, so uvicorn, the MCP
endpoint, the scheduler, `qc-runner run` and the QC processes all run unprivileged. On `docker stop` (or a restart),
tini (`-g`) sends SIGTERM to the service and to the pass it runs, and the service stops the pass before it exits
(SIGTERM, then a kill after 15 s): the pass kills its QC processes and releases the S3 run lock, so the next pass need
not wait hours for the lock to go stale. That fits in the compose `stop_grace_period` of 60 s. Nothing unmounts the
bucket: when tini exits after `docker stop`, the kernel kills the rest of the container, mount-s3 included, and drops
the container's mount namespace with the mount in it. Nothing is mounted on the host, so no stale mount is left, and a
restarted container mounts afresh. `docker compose -f runner/compose.service.yaml top` shows the processes and their
users: only tini and mount-s3 run as root, everything else as uid 10001.

**AWS on the VM.** The output credentials come from the profile `IAmAnywhere`, an IAM Roles Anywhere
`credential_process` (the signing helper with a certificate and a private key, all named by absolute paths in the
AWS config). Compose mounts `HOST_AWS_DIR` read-only at the **same absolute path** in the container and sets
`AWS_CONFIG_FILE=$HOST_AWS_DIR/config`, so those paths resolve inside the container as on the host. Because the runs
are made as uid 10001, the config, the helper, the certificate and the private key must be readable by that uid:
world-readable, as they are on the VM. The raw bucket needs no credentials.

**On the VM.** The service gets its own folder in the VM's infra repository, with this compose file and its `.env`:

1. Pin the image: `QC_RUNNER_TAG=<full commit sha>` in the infra repo's `versions.env`.
2. Set `QC_RUNNER_BASE_PATH=/qc-runner` and `QC_RUNNER_PUBLIC_URL=https://<vm host>/qc-runner`.
3. Route `/qc-runner/` and `/qc-runner/mcp` of the reverse proxy to the container's port 8080 without stripping the
   prefix (the service serves both under its base path).
4. Set `HOST_AWS_DIR` to the AWS folder of the VM user and `AWS_PROFILE=IAmAnywhere`.
5. `docker compose up -d`, open `https://<vm host>/qc-runner/`, turn the Teams report on when the webhook is
   set, and use "Send a test message".

To upgrade, change `QC_RUNNER_TAG` and run `docker compose up -d` again.

**Connecting an assistant.** The Settings page shows the line, for example:

```
claude mcp add --transport http contraqctor-runner https://<vm host>/qc-runner/mcp
```

**Local test.** Before a deployment, with the image to deploy (or one built with
`docker build -t ghcr.io/allenneuraldynamics/contraqctor-qc-runner:local runner` and `QC_RUNNER_TAG=local`):

1. In `runner/.env`: `QC_RUNNER_OUTPUT=s3://aind-scratch-data/bruno.cruz/contraqctor-qc-test`,
   `QC_RUNNER_INTERVAL_MINUTES=` (no automatic pass while testing), `QC_RUNNER_TEAMS_WEBHOOK=<a test channel's
   webhook>`, and `HOST_AWS_DIR` / `AWS_PROFILE` for credentials that can write that prefix.
2. `docker compose -f runner/compose.service.yaml up`, then open http://127.0.0.1:8080.
3. `qc-runner run` takes the pipeline, the output (`QC_RUNNER_OUTPUT`), the query and the mount from the registry
   and `.env`, as the service's passes do, so no option is needed. A dry run (lists what a pass would do):
   `docker compose -f runner/compose.service.yaml exec -u qcrunner qc-runner-service qc-runner run --platform vr-foraging --dry-run --limit 20`
4. A real run of 20 sessions, with its log kept:
   `docker compose -f runner/compose.service.yaml exec -u qcrunner qc-runner-service sh -c 'qc-runner run --platform vr-foraging --limit 20 > /data/run-20.log 2>&1'`;
   while it runs, `docker compose -f runner/compose.service.yaml top` shows the QC processes as uid 10001.
5. `docker compose -f runner/compose.service.yaml cp qc-runner-service:/data/run-20.log .` and
   `cd runner && uv run python scripts/measure.py ../run-20.log` for the p50, p95 and maximum time and memory per
   session; adjust `QC_RUNNER_WORKER_MEMORY_GB` and the compose `mem_limit` if they call for it.
6. "Send a test message" on the Settings page, and check the card in the test channel.
7. `claude mcp add --transport http contraqctor-runner http://127.0.0.1:8080/mcp`, then ask for the backlog status.

**Recovering after an outage.** If the runner itself was broken (expired credentials, an output it could not write, a
broken pipeline), sessions that are fine may have been flagged after their 3 retries. Fix the cause first, then
click "Retry all flagged" on the Overview: it runs them again and clears their flags. Sessions that are still
broken are flagged again after 4 more failures.
