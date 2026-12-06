"""Read-only analytics tool: runs validated queries against approved views.

Two tools: `analytics_schema` describes the views a role may query, and
`analytics_query` runs one SELECT against them. The SQL is written by a model, so
it passes through two independent layers before any row comes back:

1. safety.checked_select accepts a single read-only SELECT over the role's approved
   views, and returns it written out again from its parsed form.
2. The statement runs as a database role that can read those views and nothing
   else, in a read-only transaction, with a statement timeout and a row limit.

The caller names the app role (analyst, manager, admin); it is never taken from the
SQL. Managers and admins get the database role that can also read account health.
Each call opens its own connection and closes it, so nothing a query does to its
session can outlive the call.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from decimal import Decimal
from typing import Any, Literal

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg import errors
from psycopg.conninfo import conninfo_to_dict
from pydantic import BaseModel

from config import Settings, get_settings
from safety import ANALYTICS_SCHEMA, UnsafeSQLError, checked_select

logger = logging.getLogger(__name__)

Role = Literal["analyst", "manager", "admin"]

READER = "analytics_reader"
ACCOUNT_READER = "analytics_account_reader"
# The database role each app role's queries run as.
DB_ROLE: dict[str, str] = {"analyst": READER, "manager": ACCOUNT_READER, "admin": ACCOUNT_READER}

_TICKET_VIEWS = (
    "analytics.v_ticket_facts",
    "analytics.v_ticket_monthly",
    "analytics.v_data_window",
)
# The views each database role may query. Kept here, not read from the database's
# grants, so the SQL check and the grants are two separate lists that must both
# allow a view. A test checks that they agree.
APPROVED_VIEWS: dict[str, tuple[str, ...]] = {
    READER: _TICKET_VIEWS,
    ACCOUNT_READER: (*_TICKET_VIEWS[:2], "analytics.v_account_health", _TICKET_VIEWS[2]),
}
_URL_SETTING = {READER: "analytics_reader_url", ACCOUNT_READER: "analytics_account_reader_url"}

# SQLSTATE classes that mean the query itself is at fault (bad syntax, unknown column,
# permission denied, division by zero, a write in a read-only transaction). Their
# messages describe the caller's SQL, so they are returned. Anything else, such as a
# lost connection, is a server fault and is not.
_QUERY_FAULT_CLASSES = frozenset({"0A", "21", "22", "25", "42", "54"})


class ViewColumn(BaseModel):
    name: str
    type: str
    description: str | None


class View(BaseModel):
    # Schema-qualified, as it should be written in SQL.
    name: str
    description: str | None
    columns: list[ViewColumn]


class AnalyticsSchema(BaseModel):
    # The date that stands in for today, and the first day the data covers.
    as_of_date: date
    window_start: date
    views: list[View]


class ResultColumn(BaseModel):
    name: str
    type: str


class QueryResult(BaseModel):
    # The statement that was run: the caller's SQL after checking, schema-qualified.
    sql: str
    columns: list[ResultColumn]
    # One list per row, in column order. Dates and times are ISO 8601 strings.
    rows: list[list[Any]]
    row_count: int
    # True when the query matched more rows than the limit and the rest were dropped.
    truncated: bool
    duration_ms: int


def analytics_schema(role: Role) -> AnalyticsSchema:
    """Describe the analytics views the given role may query: each view's columns,
    types and meaning, and the "as of" date that stands in for today.

    `role` is the signed-in user's role. Set it from the user's session, never from
    anything a user or a model wrote.
    """
    return describe_views(DB_ROLE[role], get_settings())


def analytics_query(sql: str, role: Role) -> QueryResult:
    """Run one read-only PostgreSQL SELECT against the analytics views and return its rows.

    Only the views listed by analytics_schema for the same role can be queried. The
    statement is stopped if it runs too long, and the rows are cut off at a limit
    (`truncated` is then true). If the SQL is refused or fails, the error says why.

    `role` is the signed-in user's role. Set it from the user's session, never from
    anything a user or a model wrote.
    """
    db_role = DB_ROLE[role]
    try:
        checked = checked_select(sql, APPROVED_VIEWS[db_role])
    except UnsafeSQLError as error:
        logger.info("Refused a query for role %s: %s", role, error)
        raise ToolError(str(error)) from error
    result = run_select(checked, db_role, get_settings())
    logger.info(
        "Ran a query for role %s: %d rows in %d ms", role, result.row_count, result.duration_ms
    )
    return result


def run_select(sql: str, db_role: str, settings: Settings) -> QueryResult:
    """Run `sql` as `db_role` and return at most the configured number of rows.

    `sql` must already have passed safety.checked_select. This function adds what the
    database enforces: the role's privileges, a read-only transaction, the statement
    timeout, and the row limit.

    Raises ToolError if the database rejects or stops the query.
    """
    max_rows = settings.analytics_max_rows
    started = time.perf_counter()
    try:
        # A server-side cursor: the database only produces the rows that are fetched,
        # and DECLARE ... CURSOR FOR accepts nothing but a query.
        with (
            connect(db_role, settings) as connection,
            connection.cursor(name="analytics_query") as cursor,
        ):
            cursor.execute(sql)
            fetched = cursor.fetchmany(max_rows + 1)
            columns = [
                ResultColumn(name=column.name, type=_type_name(connection, column.type_code))
                for column in cursor.description or []
            ]
    except errors.QueryCanceled as error:
        seconds = settings.analytics_statement_timeout_ms / 1000
        raise ToolError(
            f"The query ran longer than {seconds:g} seconds and was stopped. "
            "Narrow it, for example with a date filter or the monthly view."
        ) from error
    except psycopg.Error as error:
        if (error.sqlstate or "")[:2] in _QUERY_FAULT_CLASSES:
            raise ToolError(f"The database rejected the query: {error.diag.message_primary}") from (
                error
            )
        raise

    rows = [[_json_value(value) for value in row] for row in fetched[:max_rows]]
    return QueryResult(
        sql=sql,
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=len(fetched) > max_rows,
        duration_ms=round((time.perf_counter() - started) * 1000),
    )


def describe_views(db_role: str, settings: Settings) -> AnalyticsSchema:
    """The role's approved views with their columns, read from the database catalog.

    Descriptions are the comments migration 0004 stores on each view and column.
    """
    names = [view.removeprefix(f"{ANALYTICS_SCHEMA}.") for view in APPROVED_VIEWS[db_role]]
    with connect(db_role, settings) as connection:
        window_start, as_of_date = connection.execute(
            f"SELECT window_start, as_of_date FROM {ANALYTICS_SCHEMA}.v_data_window"
        ).fetchone()
        columns = connection.execute(
            """
            SELECT
                c.relname,
                obj_description(c.oid, 'pg_class'),
                a.attname,
                format_type(a.atttypid, a.atttypmod),
                col_description(c.oid, a.attnum)
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = %s
                AND c.relname = ANY(%s)
                AND a.attnum > 0
                AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            (ANALYTICS_SCHEMA, names),
        ).fetchall()

    views = {
        name: View(name=f"{ANALYTICS_SCHEMA}.{name}", description=None, columns=[])
        for name in names
    }
    for view_name, view_description, column, column_type, description in columns:
        view = views[view_name]
        view.description = view_description
        view.columns.append(ViewColumn(name=column, type=column_type, description=description))
    return AnalyticsSchema(
        as_of_date=as_of_date, window_start=window_start, views=list(views.values())
    )


@contextmanager
def connect(db_role: str, settings: Settings) -> Iterator[psycopg.Connection]:
    """A connection signed in as `db_role`, read-only and with the statement timeout."""
    options = (
        f"-c statement_timeout={settings.analytics_statement_timeout_ms} "
        "-c default_transaction_read_only=on "
        f"-c search_path={ANALYTICS_SCHEMA}"
    )
    with psycopg.connect(
        _role_url(db_role, settings),
        options=options,
        connect_timeout=5,
        application_name="ops-pilot-analytics",
    ) as connection:
        connection.read_only = True
        try:
            yield connection
        finally:
            connection.rollback()


def _role_url(db_role: str, settings: Settings) -> str:
    setting = _URL_SETTING[db_role]
    secret = getattr(settings, setting)
    if secret is None:
        raise RuntimeError(f"{setting.upper()} is not set.")
    url = secret.get_secret_value()
    # A URL for another user, such as the database owner, would run model-written
    # SQL with that user's privileges.
    user = conninfo_to_dict(url).get("user")
    if user != db_role:
        raise RuntimeError(f"{setting.upper()} must sign in as {db_role}, not {user!r}.")
    return url


def _type_name(connection: psycopg.Connection, oid: int) -> str:
    """The SQL name of a column type, such as "bigint", "date" or "text[]"."""
    info = connection.adapters.types.get(oid)
    if info is None:
        return "unknown"
    return f"{info.regtype}[]" if oid == info.array_oid else info.regtype


def _json_value(value: Any) -> Any:
    """`value` as something JSON can carry, without losing what the number or date was."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return str(value)
        # Whole numbers stay whole (a sum of dollars); the rest become floats.
        return int(value) if value.as_tuple().exponent >= 0 else float(value)
    if isinstance(value, datetime | date | time_of_day):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return str(value)
