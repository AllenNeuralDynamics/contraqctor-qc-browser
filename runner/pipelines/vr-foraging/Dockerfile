# QC runner image: `qc-runner` with the VrForaging pipeline, plus Mountpoint for Amazon S3 to mount aind-open-data.
#
#   docker build -f runner/pipelines/vr-foraging/Dockerfile -t qc-runner runner
#   docker run --rm --device /dev/fuse --cap-add SYS_ADMIN -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY qc-runner
#
# The same image runs the runner service with `serve` (see compose.service.yaml).

# Build stage: git is needed here only, to fetch the git dependencies of uv.lock.
FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src/runner
COPY pyproject.toml ./
COPY src ./src
COPY pipelines/vr-foraging/pyproject.toml pipelines/vr-foraging/uv.lock ./pipelines/vr-foraging/
COPY pipelines/vr-foraging/src ./pipelines/vr-foraging/src
WORKDIR /src/runner/pipelines/vr-foraging
RUN uv sync --locked --no-dev --no-editable

# Final stage: the virtual environment, Mountpoint, tini and the libraries opencv needs; no git, no uv.
FROM python:3.12-slim

ARG MOUNTPOINT_VERSION=1.26.0
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl fuse3 libgl1 libglib2.0-0 tini \
    && case "$(dpkg --print-architecture)" in \
         amd64) arch=x86_64 ;; \
         arm64) arch=arm64 ;; \
         *) echo "unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /tmp/mount-s3.deb "https://s3.amazonaws.com/mountpoint-s3-release/${MOUNTPOINT_VERSION}/${arch}/mount-s3-${MOUNTPOINT_VERSION}-${arch}.deb" \
    && apt-get install -y --no-install-recommends /tmp/mount-s3.deb \
    && rm /tmp/mount-s3.deb \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /mnt/aind-open-data

# The user everything but the mount runs as (see docker-entrypoint.sh): a fixed uid/gid, so a host folder or volume
# can be given to it. /data is the service's data folder (compose mounts a volume there; a new volume takes this
# ownership). mount-s3 runs as root with --allow-other, which needs no user_allow_other in /etc/fuse.conf.
RUN groupadd --gid 10001 qcrunner \
    && useradd --uid 10001 --gid qcrunner --create-home --home-dir /home/qcrunner --shell /usr/sbin/nologin qcrunner \
    && mkdir -p /data \
    && chown qcrunner:qcrunner /data

# The commit the image is built from, shown on the service's Settings page.
ARG GIT_SHA=""

COPY --from=build /app/.venv /app/.venv
COPY pipelines/vr-foraging/docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

ENV PATH=/app/.venv/bin:$PATH \
    MPLBACKEND=Agg \
    PYTHONUNBUFFERED=1 \
    QC_RUNNER_COMMIT=$GIT_SHA \
    QC_RUNNER_SERVICE_DATA=/data

WORKDIR /app
EXPOSE 8080
# tini runs as PID 1: it reaps the processes the pipelines leave behind and forwards signals (docker stop) to the
# whole process group of its child (-g), so a `qc-runner run` the service started gets SIGTERM too and releases the
# run lock even if the service could not stop it first (the service also stops it on shutdown).
ENTRYPOINT ["tini", "-g", "--", "/app/docker-entrypoint.sh"]
# One pass of the registry's platform; its pipeline, output (QC_RUNNER_OUTPUT when set) and mount come from the
# registry and the environment, as for the service's passes. The image packages no registry: mount one and set
# QC_RUNNER_PLATFORMS_FILE (or pass --platforms).
CMD ["run"]
