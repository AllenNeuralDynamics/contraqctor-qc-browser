FROM docker:28.5.2-cli AS docker
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=uv /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/qc-prefect \
    PATH=/opt/qc-prefect/bin:$PATH \
    PREFECT_HOME=/home/qcrunner/.prefect \
    PYTHONUNBUFFERED=1
WORKDIR /opt/qc-orchestration
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project \
    && groupadd --gid 10001 qcrunner \
    && useradd --uid 10001 --gid 10001 --create-home qcrunner \
    && install -d -o qcrunner -g qcrunner /home/qcrunner/.prefect
COPY flow.py prefect.yaml ./

USER 10001:10001
CMD ["prefect", "server", "start", "--host", "0.0.0.0"]
