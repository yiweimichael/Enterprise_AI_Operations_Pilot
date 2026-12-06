"""The SQL checks: what the model's SQL must look like before it is run."""

import pytest
import sqlglot

import safety
from safety import MAX_SQL_LENGTH, UnsafeSQLError, checked_select

TICKET_VIEWS = {
    "analytics.v_ticket_facts",
    "analytics.v_ticket_monthly",
    "analytics.v_data_window",
}
ALL_VIEWS = TICKET_VIEWS | {"analytics.v_account_health"}


def one_line(sql: str) -> str:
    return " ".join(sql.split())


@pytest.mark.parametrize(
    "sql",
    [
        # The demo questions.
        "SELECT priority, count(*) FROM v_ticket_facts "
        "WHERE opened_month = '2026-11-01' GROUP BY priority",
        "SELECT round(100.0 * count(*) FILTER (WHERE first_response_sla_met) / count(*), 1) "
        "FROM v_ticket_facts "
        "WHERE priority = 'P1' AND opened_date >= '2026-07-01' AND opened_date < '2026-10-01'",
        "SELECT month, median_resolution_hours FROM analytics.v_ticket_monthly "
        "WHERE priority = 'P2' AND month >= '2026-06-01' ORDER BY month",
        "SELECT name, arr_usd, array_to_string(risk_reasons, ', ') FROM v_account_health "
        "WHERE at_risk AND days_to_renewal BETWEEN 0 AND 90 ORDER BY arr_usd DESC",
        # Ordinary analytics SQL.
        "WITH monthly AS (SELECT opened_month, count(*) AS opened FROM v_ticket_facts GROUP BY 1) "
        "SELECT opened_month, opened, opened - lag(opened) OVER (ORDER BY opened_month) "
        "FROM monthly ORDER BY 1",
        "SELECT to_char(month, 'Mon YYYY'), sum(tickets_opened) FROM v_ticket_monthly "
        "WHERE month >= (SELECT (date_trunc('month', as_of_date) - interval '6 months')::date "
        "FROM v_data_window) GROUP BY month ORDER BY month",
        "SELECT reason, count(*) FROM v_account_health, unnest(risk_reasons) AS reason "
        "GROUP BY reason",
        "SELECT segment, percentile_cont(0.5) WITHIN GROUP (ORDER BY resolution_hours) "
        "FROM v_ticket_facts WHERE status IN ('resolved', 'closed') OR escalated "
        "GROUP BY segment HAVING count(*) > 10",
        "SELECT CASE WHEN arr_usd >= 250000 THEN 'large' ELSE 'small' END AS size, "
        "coalesce(sum(arr_usd), 0) FROM v_account_health WHERE 'usage_drop' = ANY(risk_reasons) "
        "GROUP BY 1",
        "SELECT region, count(*) FROM v_ticket_facts WHERE priority = 'P1' GROUP BY region "
        "UNION ALL SELECT 'all', count(*) FROM v_ticket_facts WHERE priority = 'P1'",
        "SELECT * FROM v_ticket_facts WHERE status LIKE 'pending%' "
        "AND EXISTS (SELECT 1 FROM v_data_window) LIMIT 5;",
    ],
)
def test_metric_queries_are_accepted(sql):
    assert checked_select(sql, ALL_VIEWS).startswith(("SELECT", "WITH"))


def test_the_returned_sql_is_rebuilt_with_every_view_qualified():
    checked = checked_select(
        "select Priority, count(*) from V_Ticket_Facts -- newest first\n"
        "where opened_month = '2026-11-01' group by 1 /* ; DROP TABLE users */",
        TICKET_VIEWS,
    )

    assert one_line(checked) == (
        "SELECT Priority, COUNT(*) FROM analytics.V_Ticket_Facts AS v_ticket_facts "
        "WHERE opened_month = '2026-11-01' GROUP BY 1"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO analytics.v_data_window (window_start, as_of_date) "
        "VALUES ('2020-01-01', '2030-01-01')",
        "UPDATE analytics.v_data_window SET as_of_date = '2030-01-01'",
        "DELETE FROM analytics.v_ticket_facts",
        "TRUNCATE analytics.tickets",
        "DROP VIEW analytics.v_ticket_facts",
        "CREATE TABLE analytics.scratch AS SELECT * FROM analytics.v_ticket_facts",
        "ALTER TABLE analytics.tickets ADD COLUMN note text",
        "GRANT SELECT ON analytics.accounts TO analytics_reader",
        "COPY analytics.v_ticket_facts TO '/tmp/tickets.csv'",
        "SET statement_timeout = 0",
        "SET ROLE analytics_account_reader",
        "RESET ROLE",
        "BEGIN",
        "COMMIT",
        "EXPLAIN ANALYZE SELECT * FROM v_ticket_facts",
        "DO $$ BEGIN DELETE FROM analytics.tickets; END $$",
        "CALL refresh_everything()",
        "VACUUM",
        "MERGE INTO analytics.tickets t USING v_ticket_facts f ON t.ticket_id = f.ticket_id "
        "WHEN MATCHED THEN DELETE",
        "VALUES (1)",
        "SHOW statement_timeout",
    ],
)
def test_anything_but_a_select_is_rejected(sql):
    with pytest.raises(UnsafeSQLError, match="Only SELECT statements are allowed"):
        checked_select(sql, ALL_VIEWS)


@pytest.mark.parametrize(
    "sql",
    [
        # A write inside a WITH clause.
        "WITH gone AS (DELETE FROM analytics.tickets RETURNING *) SELECT count(*) FROM gone",
        "WITH new AS (INSERT INTO analytics.accounts (account_id) VALUES ('x') RETURNING *) "
        "SELECT * FROM new",
        "WITH changed AS (UPDATE analytics.accounts SET arr_usd = 0 RETURNING *) "
        "SELECT * FROM changed",
        # SELECT ... INTO creates a table.
        "SELECT * INTO analytics.scratch FROM v_ticket_facts",
        # Row locks.
        "SELECT * FROM v_ticket_facts FOR UPDATE",
        "SELECT * FROM v_ticket_facts FOR SHARE",
    ],
)
def test_a_select_that_writes_or_locks_is_rejected(sql):
    with pytest.raises(UnsafeSQLError, match="Only reading is allowed"):
        checked_select(sql, ALL_VIEWS)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT * FROM v_ticket_facts; DROP TABLE users",
        "SELECT * FROM v_ticket_facts; DELETE FROM analytics.tickets; --",
        "SELECT 1;;SELECT 2",
    ],
)
def test_multiple_statements_are_rejected(sql):
    with pytest.raises(UnsafeSQLError, match="exactly one statement"):
        checked_select(sql, ALL_VIEWS)


@pytest.mark.parametrize(
    "sql",
    [
        # The tables behind the views, and the app's own tables.
        "SELECT * FROM analytics.accounts",
        "SELECT * FROM analytics.tickets",
        "SELECT * FROM accounts",
        "SELECT * FROM public.users",
        "SELECT email, password_hash FROM users",
        "SELECT * FROM document_chunks",
        "TABLE users",
        # System catalogs.
        "SELECT rolname FROM pg_catalog.pg_roles",
        "SELECT * FROM pg_roles",
        "SELECT * FROM information_schema.tables",
        # Another database, or a quoted name that is a different relation.
        "SELECT * FROM otherdb.analytics.v_ticket_facts",
        'SELECT * FROM "V_TICKET_FACTS"',
        # Anywhere in the statement, not only the outer FROM.
        "SELECT * FROM v_ticket_facts WHERE account_id IN (SELECT account_id FROM accounts)",
        "SELECT (SELECT max(arr_usd) FROM analytics.accounts) FROM v_data_window",
        "SELECT * FROM v_ticket_facts UNION ALL SELECT * FROM users",
        "SELECT * FROM v_ticket_facts t JOIN users u ON true",
        "WITH u AS (SELECT * FROM users) SELECT * FROM u",
        "SELECT * FROM v_data_window, LATERAL (SELECT * FROM users) u",
        # A WITH query named like a table hides it only inside its own scope:
        # the outer "users" here is the real table.
        "SELECT * FROM (WITH users AS (SELECT 1 AS x) SELECT * FROM users) a, users",
        'WITH "Users" AS (SELECT 1 AS x) SELECT * FROM users',
    ],
)
def test_only_approved_views_can_be_read(sql):
    with pytest.raises(UnsafeSQLError, match="cannot be queried|can be queried"):
        checked_select(sql, ALL_VIEWS)


def test_a_view_outside_the_roles_list_is_rejected():
    sql = "SELECT name, arr_usd FROM analytics.v_account_health WHERE at_risk"

    assert "analytics.v_account_health" in checked_select(sql, ALL_VIEWS)
    with pytest.raises(
        UnsafeSQLError, match="analytics.v_account_health cannot be queried"
    ) as error:
        checked_select(sql, TICKET_VIEWS)
    # The message lists what can be queried instead, for the model to correct itself.
    assert "analytics.v_ticket_facts" in str(error.value)


def test_a_with_query_may_be_read_by_name():
    checked = checked_select(
        "WITH users AS (SELECT account_id FROM v_ticket_facts) SELECT count(*) FROM users",
        TICKET_VIEWS,
    )

    # The reference to the WITH query is left bare; the view is qualified.
    assert "FROM users" in one_line(checked)
    assert "analytics.v_ticket_facts" in checked


@pytest.mark.parametrize(
    "sql",
    [
        # Changes a session setting, such as the statement timeout.
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT pg_catalog.set_config('statement_timeout', '0', false)",
        "SELECT pg_sleep(60)",
        "SELECT count(*) FROM v_ticket_facts WHERE pg_sleep(1) IS NULL",
        # Run SQL given as text, which would get around every check above.
        "SELECT query_to_xml('SELECT * FROM users', true, true, '')",
        "SELECT dblink('dbname=copilot', 'SELECT 1')",
        # Files and large objects.
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT lo_import('/etc/passwd')",
        "SELECT pg_ls_dir('.')",
        # About the server and session, not the data.
        "SELECT current_setting('server_version')",
        "SELECT current_user",
        "SELECT version()",
        "SELECT pg_terminate_backend(1)",
        "SELECT pg_advisory_lock(1)",
        "SELECT nextval('audit_logs_id_seq')",
        "SELECT public.some_function(1)",
        # Functions in FROM.
        "SELECT * FROM generate_series(1, 100000000)",
        "SELECT * FROM pg_stat_get_activity(NULL)",
    ],
)
def test_functions_outside_the_allowlist_are_rejected(sql):
    with pytest.raises(UnsafeSQLError, match="is not allowed|not allowed in FROM"):
        checked_select(sql, ALL_VIEWS)


@pytest.mark.parametrize("clock", ["now()", "current_date", "CURRENT_TIMESTAMP", "localtimestamp"])
def test_the_real_clock_is_rejected_with_a_pointer_to_the_as_of_date(clock):
    sql = f"SELECT count(*) FROM v_ticket_facts WHERE opened_at > {clock} - interval '30 days'"

    with pytest.raises(UnsafeSQLError, match="as_of_date from analytics.v_data_window"):
        checked_select(sql, ALL_VIEWS)


@pytest.mark.parametrize(
    "sql, problem",
    [
        ("", "empty"),
        ("   \n ", "empty"),
        ("-- nothing here", "exactly one statement"),
        ("SELECT * FROM v_ticket_facts WHERE", "could not be parsed"),
        ("SELEC priority FROM v_ticket_facts", "Only SELECT statements|could not be parsed"),
        ("SELECT '" + "x" * MAX_SQL_LENGTH + "'", "longer than"),
    ],
)
def test_empty_malformed_or_oversized_sql_is_rejected(sql, problem):
    with pytest.raises(UnsafeSQLError, match=problem):
        checked_select(sql, ALL_VIEWS)


def test_a_bare_table_name_must_be_a_with_query_even_if_qualifying_missed_it():
    """The table check does not rely on qualify_tables alone: given a tree where a
    real table was left without a schema, it still refuses."""
    unqualified = sqlglot.parse_one(
        "WITH recent AS (SELECT 1) SELECT * FROM users", read="postgres"
    )

    with pytest.raises(UnsafeSQLError, match="users is not a view that can be queried"):
        safety._check_tables(unqualified, ALL_VIEWS)
