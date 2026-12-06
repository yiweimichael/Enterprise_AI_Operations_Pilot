"""The backend's client for the MCP analytics tools.

A stand-in MCP server, called in-process, plays the real one: it is built with the
same SDK, so results and errors arrive in the shapes the real server sends.
"""

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.config import Settings
from app.integrations.mcp_client import (
    AnalyticsSchema,
    AnalyticsUnavailable,
    MCPAnalyticsClient,
    QueryRejected,
    QueryResult,
    get_analytics_client,
)

RESULT = {
    "sql": "SELECT priority, COUNT(*) FROM analytics.v_ticket_facts GROUP BY priority",
    "columns": [{"name": "priority", "type": "text"}, {"name": "count", "type": "bigint"}],
    "rows": [["P1", 2], ["P2", 23]],
    "row_count": 2,
    "truncated": False,
    "duration_ms": 12,
}
SCHEMA = {
    "as_of_date": "2026-12-01",
    "window_start": "2025-12-01",
    "views": [
        {
            "name": "analytics.v_ticket_facts",
            "description": "One row per customer ticket.",
            "columns": [{"name": "priority", "type": "text", "description": "P1 to P4."}],
        }
    ],
}


@pytest.fixture
def server() -> MCPServer:
    """A stand-in for the MCP server that records the arguments it is called with."""
    stand_in = MCPServer(name="stand-in")
    stand_in.calls = []

    @stand_in.tool()
    def analytics_schema(role: str) -> AnalyticsSchema:
        stand_in.calls.append(("analytics_schema", role))
        return AnalyticsSchema.model_validate(SCHEMA)

    @stand_in.tool()
    def analytics_query(sql: str, role: str) -> QueryResult:
        stand_in.calls.append(("analytics_query", sql, role))
        if sql == "DROP TABLE users":
            raise ToolError("Only SELECT statements are allowed.")
        if sql == "crash":
            raise RuntimeError("connection to postgresql://analytics_reader:hunter2@db failed")
        return QueryResult.model_validate(RESULT)

    return stand_in


def test_a_query_returns_typed_rows_and_sends_the_sessions_role(server):
    result = MCPAnalyticsClient(server).query("SELECT 1", "manager")

    assert result.rows == [["P1", 2], ["P2", 23]]
    assert [column.name for column in result.columns] == ["priority", "count"]
    assert (result.row_count, result.truncated, result.sql) == (2, False, RESULT["sql"])
    assert server.calls == [("analytics_query", "SELECT 1", "manager")]


def test_describe_returns_the_roles_views_and_the_as_of_date(server):
    schema = MCPAnalyticsClient(server).describe("analyst")

    assert str(schema.as_of_date) == "2026-12-01"
    assert schema.views[0].name == "analytics.v_ticket_facts"
    assert schema.views[0].columns[0].description == "P1 to P4."
    assert server.calls == [("analytics_schema", "analyst")]


def test_refused_sql_raises_query_rejected_with_the_servers_reason(server):
    with pytest.raises(QueryRejected) as error:
        MCPAnalyticsClient(server).query("DROP TABLE users", "analyst")

    # Exactly the reason, without the SDK's "Error executing tool" prefix.
    assert str(error.value) == "Only SELECT statements are allowed."


def test_a_server_crash_is_unavailable_and_shows_no_details(server):
    with pytest.raises(AnalyticsUnavailable) as error:
        MCPAnalyticsClient(server).query("crash", "analyst")

    assert "hunter2" not in str(error.value)
    assert not isinstance(error.value, QueryRejected)


def test_a_result_of_the_wrong_shape_is_unavailable():
    other = MCPServer(name="other")

    @other.tool()
    def analytics_query(sql: str, role: str) -> dict[str, str]:
        return {"rows": "none"}

    with pytest.raises(AnalyticsUnavailable, match="unexpected analytics_query result"):
        MCPAnalyticsClient(other).query("SELECT 1", "analyst")


def test_an_unreachable_server_is_unavailable():
    # Port 9 (discard) is closed: the connection is refused at once.
    client = MCPAnalyticsClient("http://127.0.0.1:9/mcp", "token", timeout_seconds=5)

    with pytest.raises(AnalyticsUnavailable, match="could not be reached"):
        client.query("SELECT 1", "analyst")


@pytest.mark.parametrize("token", [None, ""], ids=["unset", "empty"])
def test_the_client_needs_the_shared_secret(token):
    settings = Settings(jwt_secret="x" * 32, mcp_auth_token=token, _env_file=None)

    with pytest.raises(ValueError, match="MCP_AUTH_TOKEN is not set"):
        get_analytics_client(settings)


def test_the_client_is_built_from_the_settings():
    settings = Settings(
        jwt_secret="x" * 32,
        mcp_auth_token="s" * 32,
        mcp_server_url="http://mcp.internal:8001/mcp",
        _env_file=None,
    )

    client = get_analytics_client(settings)

    assert isinstance(client, MCPAnalyticsClient)
    assert (client._server, client._auth_token) == ("http://mcp.internal:8001/mcp", "s" * 32)
