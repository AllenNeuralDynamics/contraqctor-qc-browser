"""Expose Prefect's inspection tools to operators connecting over an SSH tunnel."""

import uvicorn
from prefect_mcp_server.server import build_prefect_mcp_server
from qc_tools import register_qc_tools
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse

mcp = build_prefect_mcp_server(include_docs_proxy=False, include_cloud_tools=False)
register_qc_tools(mcp)


@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    return PlainTextResponse("ok")


app = mcp.http_app(
    stateless_http=True,
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
)


async def fixed_prefect_api(scope, receive, send):
    """Use the deployment's Prefect API and credentials for every MCP request."""
    if scope["type"] == "http" and any(name.lower().startswith(b"x-prefect-api-") for name, _ in scope["headers"]):
        await PlainTextResponse("Prefect connection headers are configured on the server.", status_code=400)(
            scope, receive, send
        )
        return
    await app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(fixed_prefect_api, host="0.0.0.0", port=8000, proxy_headers=False)
