# QC runner image: `qc-runner` with the VrForaging pipeline, plus Mountpoint for Amazon S3 to mount aind-open-data.
#
#   docker build -t qc-runner runner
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

WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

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

# The commit the image is built from, shown on the service's status page.
ARG GIT_SHA=""

COPY --from=build /app/.venv /app/.venv
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

ENV PATH=/app/.venv/bin:$PATH \
    MPLBACKEND=Agg \
    PYTHONUNBUFFERED=1 \
    QC_RUNNER_COMMIT=$GIT_SHA

WORKDIR /app
EXPOSE 8080
# tini runs as PID 1: it forwards signals (docker stop) and reaps the processes the pipelines leave behind.
ENTRYPOINT ["tini", "--", "/app/docker-entrypoint.sh"]
CMD ["run", "--pipeline", "vr_foraging", "--session-table", "https://aind-scratch-data.s3.amazonaws.com/vr-foraging/vr-foraging-dataset/session.parquet", "--output", "s3://aind-scratch-data/vr-foraging/contraqctor-qc", "--mount", "s3://aind-open-data/=/mnt/aind-open-data"]
