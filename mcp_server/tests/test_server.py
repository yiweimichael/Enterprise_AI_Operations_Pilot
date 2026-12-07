"""The MCP server: its tools, and who may call them."""

import anyio
import pytest
from mcp import Client
from starlette.testclient import TestClient

from config import get_settings
from server import mcp

LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def http():
    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    # The transport checks the Host header against the address it serves on.
    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def test_healthz_returns_ok_without_a_token(http):
    response = http.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "headers",
    [
        MCP_HEADERS,
        bearer("not-the-shared-secret"),
        bearer(""),
        {**MCP_HEADERS, "Authorization": "Basic YmFja2VuZDpzZWNyZXQ="},
    ],
    ids=["no-token", "wrong-token", "empty-token", "not-bearer"],
)
def test_the_mcp_endpoint_rejects_callers_without_the_shared_secret(http, headers):
    response = http.post("/mcp", json=LIST_TOOLS, headers=headers)

    assert response.status_code == 401


def test_the_mcp_endpoint_accepts_the_shared_secret(http):
    token = get_settings().mcp_auth_token.get_secret_value()

    response = http.post("/mcp", json=LIST_TOOLS, headers=bearer(token))

    assert response.status_code == 200
    assert "analytics_query" in response.text


def test_the_tools_are_registered_with_typed_arguments():
    async def list_tools():
        async with Client(mcp) as client:
            return (await client.list_tools()).tools

    tools = {tool.name: tool for tool in anyio.run(list_tools)}

    assert set(tools) == {
        "analytics_schema",
        "analytics_query",
        "crm_create_ticket",
        "crm_update_ticket",
    }
    assert tools["crm_create_ticket"].input_schema["required"] == ["approval_id", "payload"]
    query = tools["analytics_query"]
    assert query.input_schema["required"] == ["sql", "role"]
    # Only the three app roles are accepted, so a caller cannot name a database role.
    assert query.input_schema["properties"]["role"]["enum"] == ["analyst", "manager", "admin"]
    assert set(query.output_schema["properties"]) >= {"sql", "columns", "rows", "truncated"}


def test_a_refused_query_is_a_tool_error_that_says_why():
    async def call():
        async with Client(mcp) as client:
            return await client.call_tool(
                "analytics_query", {"sql": "DROP TABLE users", "role": "analyst"}
            )

    result = anyio.run(call)

    assert result.is_error
    assert result.content[0].text == (
        "Error executing tool analytics_query: Only SELECT statements are allowed."
    )
