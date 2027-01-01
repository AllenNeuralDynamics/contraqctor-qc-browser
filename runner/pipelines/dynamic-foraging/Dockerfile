# Build with runner/ as the context.
FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/qc
WORKDIR /src/runner
COPY pyproject.toml ./
COPY src ./src
COPY pipelines/dynamic-foraging/pyproject.toml pipelines/dynamic-foraging/uv.lock ./pipelines/dynamic-foraging/
COPY pipelines/dynamic-foraging/src ./pipelines/dynamic-foraging/src
WORKDIR /src/runner/pipelines/dynamic-foraging
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home qcrunner

COPY --from=build /opt/qc /opt/qc
WORKDIR /app
COPY pipelines/dynamic-foraging/flow.py pipelines/dynamic-foraging/platforms.yaml ./
ENV PATH=/opt/qc/bin:$PATH \
    MPLBACKEND=Agg \
    PYTHONUNBUFFERED=1 \
    QC_RUNNER_PLATFORMS_FILE=/app/platforms.yaml

USER qcrunner
ENTRYPOINT ["tini", "-g", "--"]
CMD ["qc-runner", "run", "--platform", "dynamic-foraging", "--dry-run", "--limit", "1"]
