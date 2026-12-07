"""MCP server for analytics and CRM tools, served over streamable HTTP.

HTTP (not stdio) because the server runs as its own container next to the backend.

Only the backend may call it. The analytics tools take the signed-in user's role
as an argument and trust it, so every request to the MCP endpoint must carry the
shared secret MCP_AUTH_TOKEN as a bearer token. /healthz needs no token. The CRM
tools trust no argument: they check the approval request in the database themselves.
"""

import hmac

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

import analytics_tool
import crm_tool
from config import get_settings


class BackendTokenVerifier:
    """Accepts one bearer token: the secret shared with the backend."""

    async def verify_token(self, token: str) -> AccessToken | None:
        expected = get_settings().mcp_auth_token.get_secret_value()
        # Compared in constant time, so response timing does not reveal the secret.
        if not hmac.compare_digest(token.encode(), expected.encode()):
            return None
        return AccessToken(token=token, client_id="backend", scopes=[])


mcp = MCPServer(
    name="ops-pilot-tools",
    token_verifier=BackendTokenVerifier(),
    # The SDK's auth settings describe an OAuth setup. There is no authorization
    # server here, only the shared secret, so the issuer is a required placeholder
    # and no resource metadata is published.
    auth=AuthSettings(issuer_url="http://localhost", resource_server_url=None),
)
mcp.add_tool(analytics_tool.analytics_schema)
mcp.add_tool(analytics_tool.analytics_query)
mcp.add_tool(crm_tool.crm_create_ticket)
mcp.add_tool(crm_tool.crm_update_ticket)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    # Fails here, before serving anything, if MCP_AUTH_TOKEN is missing or too short.
    settings = get_settings()
    mcp.run(
        transport="streamable-http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        # Each tool call is one request and one JSON response: no sessions to keep,
        # so any replica can serve any call.
        stateless_http=True,
        json_response=True,
    )
