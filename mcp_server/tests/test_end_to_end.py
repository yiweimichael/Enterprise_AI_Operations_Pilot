"""The backend's client against this server over real HTTP, with the real database.

This is the path a chat message will take: the backend's MCPAnalyticsClient, the
bearer token, the streamable HTTP transport, the SQL checks, and a read-only role.
It needs the backend package installed alongside this one, as CI and the README's
setup both do.
"""

import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn

import analytics_tool
from server import mcp

mcp_client = pytest.importorskip("app.integrations.mcp_client")


@pytest.fixture(scope="module")
def server_url(settings) -> Iterator[str]:
    """The MCP server on a free local port, in a background thread."""
    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            pytest.fail("The MCP server did not start.")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def client(server_url, settings, monkeypatch):
    monkeypatch.setattr(analytics_tool, "get_settings", lambda: settings)
    return mcp_client.MCPAnalyticsClient(server_url, settings.mcp_auth_token.get_secret_value())


def test_a_manager_gets_rows_and_an_analyst_is_refused(client):
    sql = "SELECT count(*) AS at_risk, sum(arr_usd) AS arr FROM v_account_health WHERE at_risk"

    result = client.query(sql, "manager")

    assert result.rows == [[9, 4673000]]
    assert [column.name for column in result.columns] == ["at_risk", "arr"]
    assert "analytics.v_account_health" in result.sql
    with pytest.raises(mcp_client.QueryRejected, match="v_account_health cannot be queried"):
        client.query(sql, "analyst")


def test_the_schema_differs_by_role(client):
    analyst = [view.name for view in client.describe("analyst").views]
    admin = [view.name for view in client.describe("admin").views]

    assert "analytics.v_account_health" not in analyst
    assert set(admin) - set(analyst) == {"analytics.v_account_health"}
    assert str(client.describe("analyst").as_of_date) == "2026-12-01"


def test_a_write_is_rejected_with_its_reason(client):
    with pytest.raises(mcp_client.QueryRejected) as error:
        client.query("DELETE FROM analytics.tickets", "admin")

    assert str(error.value) == "Only SELECT statements are allowed."


@pytest.mark.parametrize("token", ["not-the-shared-secret", None], ids=["wrong-token", "no-token"])
def test_a_caller_without_the_shared_secret_gets_nothing(server_url, token):
    stranger = mcp_client.MCPAnalyticsClient(server_url, token, timeout_seconds=10)

    with pytest.raises(mcp_client.AnalyticsUnavailable):
        stranger.query("SELECT count(*) FROM v_ticket_facts", "admin")
