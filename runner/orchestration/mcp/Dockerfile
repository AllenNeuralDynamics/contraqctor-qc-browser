FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/qc-mcp \
    PATH=/opt/qc-mcp/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PREFECT_MCP_EXPERIMENTAL_EXECUTION_PLANS_ENABLED=false
WORKDIR /opt/mcp
COPY runner/orchestration/mcp/pyproject.toml runner/orchestration/mcp/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY runner/orchestration/mcp/serve.py runner/orchestration/mcp/qc_tools.py ./
COPY src/Qc.App/wwwroot/pipelines.json ./

USER 10001:10001
CMD ["python", "serve.py"]
