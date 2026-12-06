"""The analytics tools against the real database, signed in as the read-only roles.

These need the migrated database with the analytics dataset loaded and the roles
able to sign in (`python -m scripts.seed` from backend/).
"""

from datetime import date
from decimal import Decimal

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import analytics_tool
from analytics_tool import (
    ACCOUNT_READER,
    APPROVED_VIEWS,
    READER,
    _json_value,
    analytics_query,
    analytics_schema,
    connect,
    run_select,
)

ROLES = (READER, ACCOUNT_READER)


@pytest.fixture(autouse=True)
def use_settings(settings, monkeypatch):
    """Every test needs the database; this fails early with instructions if it is not set up."""
    monkeypatch.setattr(analytics_tool, "get_settings", lambda: settings)


def rows(sql: str, role: str = "analyst") -> list[list]:
    return analytics_query(sql, role).rows


# The demo questions, asked through the tool


def test_tickets_opened_last_month_by_priority():
    result = analytics_query(
        "SELECT priority, count(*) AS tickets FROM v_ticket_facts "
        "WHERE opened_month = '2026-11-01' GROUP BY priority ORDER BY priority",
        "analyst",
    )

    assert result.rows == [["P1", 2], ["P2", 23], ["P3", 57], ["P4", 54]]
    assert [(column.name, column.type) for column in result.columns] == [
        ("priority", "text"),
        ("tickets", "bigint"),
    ]
    assert (result.row_count, result.truncated) == (4, False)
    # The SQL that ran is returned: rebuilt, with the view schema-qualified.
    assert "FROM analytics.v_ticket_facts" in result.sql


def test_share_of_p1_tickets_answered_within_target_last_quarter():
    sql = (
        "SELECT round(100.0 * count(*) FILTER (WHERE first_response_sla_met) / count(*), 1) "
        "FROM v_ticket_facts "
        "WHERE priority = 'P1' AND opened_date >= '2026-07-01' AND opened_date < '2026-10-01'"
    )

    assert rows(sql) == [[92.9]]


def test_median_p2_resolution_time_over_the_last_six_months():
    sql = (
        "SELECT to_char(month, 'YYYY-MM'), median_resolution_hours FROM v_ticket_monthly "
        "WHERE priority = 'P2' AND month >= (SELECT (date_trunc('month', as_of_date) "
        "- interval '6 months')::date FROM v_data_window) ORDER BY month"
    )

    assert rows(sql) == [
        ["2026-06", 13.39],
        ["2026-07", 17.63],
        ["2026-08", 17.47],
        ["2026-09", 21.63],
        ["2026-10", 21.01],
        ["2026-11", 28.43],
    ]


@pytest.mark.parametrize("role", ["manager", "admin"])
def test_at_risk_accounts_and_the_arr_they_renew_in_the_next_90_days(role):
    result = analytics_query(
        "SELECT account_id, arr_usd, renewal_date, risk_reasons FROM v_account_health "
        "WHERE at_risk AND days_to_renewal BETWEEN 0 AND 90 ORDER BY account_id",
        role,
    )

    assert result.rows == [
        ["ACC-1004", 49000, "2026-12-21", ["usage_drop"]],
        ["ACC-1011", 193000, "2027-01-17", ["usage_drop", "sponsor_departed"]],
        ["ACC-1027", 1188000, "2027-01-20", ["usage_drop"]],
        ["ACC-1030", 740000, "2027-02-14", ["ticket_volume"]],
        ["ACC-1036", 503000, "2027-01-31", ["ticket_volume", "sponsor_departed"]],
    ]
    assert [column.type for column in result.columns] == ["text", "integer", "date", "text[]"]
    assert rows("SELECT sum(arr_usd) FROM v_account_health WHERE at_risk", role) == [[4673000]]


def test_the_same_question_from_an_analyst_is_refused():
    with pytest.raises(ToolError, match="analytics.v_account_health cannot be queried"):
        analytics_query("SELECT sum(arr_usd) FROM v_account_health WHERE at_risk", "analyst")


# The limits


def test_rows_past_the_limit_are_dropped_and_the_result_is_marked(settings):
    limited = settings.model_copy(update={"analytics_max_rows": 25})

    cut_off = run_select("SELECT ticket_id FROM analytics.v_ticket_facts", READER, limited)
    exact = run_select("SELECT ticket_id FROM analytics.v_ticket_facts LIMIT 25", READER, limited)

    assert (cut_off.row_count, len(cut_off.rows), cut_off.truncated) == (25, 25, True)
    assert (exact.row_count, exact.truncated) == (25, False)


def test_a_query_that_runs_too_long_is_stopped(settings):
    impatient = settings.model_copy(update={"analytics_statement_timeout_ms": 200})
    # A legitimate statement that is simply too big: 1,500 x 1,500 x 1,500 rows.
    sql = (
        "SELECT count(*) FROM analytics.v_ticket_facts a "
        "CROSS JOIN analytics.v_ticket_facts b CROSS JOIN analytics.v_ticket_facts c"
    )

    with pytest.raises(ToolError, match="ran longer than 0.2 seconds and was stopped"):
        run_select(sql, READER, impatient)


def test_a_database_error_is_reported_so_the_sql_can_be_corrected():
    with pytest.raises(ToolError, match='column "no_such_column" does not exist'):
        analytics_query("SELECT no_such_column FROM v_ticket_facts", "analyst")


# The database refuses what the SQL checks would have, if they are bypassed.
# run_select and connect take SQL without checking it, as a bug in safety.py would.


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "sql, refusal",
    [
        ("SELECT name, arr_usd FROM analytics.accounts", "permission denied for table accounts"),
        ("SELECT email FROM public.users", "permission denied for table users"),
        ("SELECT * FROM public.audit_logs", "permission denied for table audit_logs"),
        ("SELECT 1; DROP VIEW analytics.v_ticket_facts", "multiple commands"),
        ("DELETE FROM analytics.v_data_window", "syntax error"),
    ],
)
def test_unchecked_sql_still_cannot_leave_the_approved_views(settings, role, sql, refusal):
    with pytest.raises(ToolError, match=refusal):
        run_select(sql, role, settings)


def test_unchecked_sql_as_the_analyst_role_cannot_read_account_health(settings):
    with pytest.raises(ToolError, match="permission denied for view v_account_health"):
        run_select("SELECT name, arr_usd FROM analytics.v_account_health", READER, settings)


@pytest.mark.parametrize("role", ROLES)
def test_the_tools_connection_is_read_only(settings, role):
    """A temporary table is the one thing the role's privileges would let it create."""
    with connect(role, settings) as connection:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connection.execute("CREATE TEMP TABLE scratch (id integer)")


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO analytics.v_data_window (window_start, as_of_date) "
        "VALUES ('2020-01-01', '2030-01-01')",
        "UPDATE analytics.v_data_window SET as_of_date = '2030-01-01'",
        "DELETE FROM analytics.v_data_window",
        "TRUNCATE analytics.tickets",
        "DROP VIEW analytics.v_ticket_facts",
        "CREATE TABLE analytics.scratch (id integer)",
        "INSERT INTO public.audit_logs (event_type) VALUES ('forged')",
    ],
)
def test_the_role_cannot_write_even_on_a_plain_connection(settings, role, statement):
    """Signed in as the role with no read-only setting, no SQL checks, and no cursor:
    only the role's privileges are left, and they are enough."""
    url = getattr(settings, analytics_tool._URL_SETTING[role]).get_secret_value()
    with psycopg.connect(url, autocommit=True) as connection:
        assert connection.execute("SELECT current_user").fetchone() == (role,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(statement)


def test_the_analyst_role_cannot_switch_to_the_account_role(settings):
    url = settings.analytics_reader_url.get_secret_value()
    with psycopg.connect(url, autocommit=True) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SET ROLE analytics_account_reader")


@pytest.mark.parametrize("role", ROLES)
def test_the_approved_list_matches_what_the_database_grants(settings, role):
    with connect(role, settings) as connection:
        readable = connection.execute(
            """
            SELECT n.nspname || '.' || c.relname
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND has_table_privilege(c.oid, 'SELECT')
            """
        ).fetchall()

    assert {name for (name,) in readable} == set(APPROVED_VIEWS[role])


def test_a_url_for_another_user_is_refused(settings):
    """Pointing the tool at the database owner would run model-written SQL as the owner."""
    owner_url = settings.analytics_reader_url.get_secret_value().replace(
        "analytics_reader:", "copilot:"
    )
    misconfigured = settings.model_copy(
        update={"analytics_reader_url": type(settings.analytics_reader_url)(owner_url)}
    )

    with pytest.raises(RuntimeError, match="must sign in as analytics_reader"):
        run_select("SELECT 1", READER, misconfigured)


# The schema tool


def test_the_schema_lists_the_roles_views_with_their_descriptions():
    analyst = analytics_schema("analyst")
    manager = analytics_schema("manager")

    assert (analyst.window_start, analyst.as_of_date) == (date(2025, 12, 1), date(2026, 12, 1))
    assert [view.name for view in analyst.views] == [
        "analytics.v_ticket_facts",
        "analytics.v_ticket_monthly",
        "analytics.v_data_window",
    ]
    assert [view.name for view in manager.views] == [
        "analytics.v_ticket_facts",
        "analytics.v_ticket_monthly",
        "analytics.v_account_health",
        "analytics.v_data_window",
    ]
    assert analytics_schema("admin") == manager
    # Nothing about account health reaches the analyst's schema, so the model
    # writing SQL for an analyst never learns the view exists.
    assert "account_health" not in analyst.model_dump_json()

    facts = analyst.views[0]
    assert facts.description.startswith("One row per customer ticket")
    columns = {column.name: column for column in facts.columns}
    assert list(columns)[:3] == ["ticket_id", "account_id", "segment"]
    assert columns["first_response_sla_met"].type == "boolean"
    assert "met the target" in columns["first_response_sla_met"].description
    assert columns["opened_at"].type == "timestamp without time zone"


# Values


@pytest.mark.parametrize(
    "value, expected",
    [
        (Decimal("2673000"), 2673000),
        (Decimal("92.9"), 92.9),
        (Decimal("30.0"), 30.0),
        (Decimal("NaN"), "NaN"),
        (date(2026, 12, 1), "2026-12-01"),
        (["usage_drop", None], ["usage_drop", None]),
        (None, None),
        (True, True),
    ],
)
def test_values_are_returned_as_json_without_losing_their_meaning(value, expected):
    converted = _json_value(value)

    assert converted == expected and type(converted) is type(expected)
