"""Safety checks: SQL validation and approval verification before execution.

`checked_select` decides whether SQL written by the model may run. It is the first
of two layers: the database role the query runs as (see analytics_tool.py) can only
read its approved views, so a statement that wrongly got past these checks still
could not write or read anything else.

The SQL is parsed, checked as a tree, and written out again from that tree. The text
that reaches the database is therefore the text that was checked: nothing hidden in
a comment or an odd spelling can make the database see a different statement.

Everything is allowed by a list, not blocked by one: one SELECT, over approved views
only, calling known functions only. Approval checks for CRM actions join this module
in Phase 8.
"""

from collections.abc import Collection

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify_tables import qualify_tables

ANALYTICS_SCHEMA = "analytics"
DIALECT = "postgres"
# Far longer than any metric query; bounds the work of parsing.
MAX_SQL_LENGTH = 4000

# Anything that writes, changes the schema or the session, or takes row locks.
# A statement like this can hide inside a SELECT, for example in a WITH clause.
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.DML,
    exp.DDL,
    exp.Command,
    exp.Into,
    exp.Lock,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Set,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Grant,
    exp.Revoke,
    exp.Copy,
)

# The functions a query may call, as the classes sqlglot parses them into. Anything
# else is refused, including every function sqlglot does not know by name, which
# covers set_config, pg_sleep, query_to_xml, and the file and large-object functions.
ALLOWED_FUNCTIONS: frozenset[type[exp.Func]] = frozenset(
    {
        # Aggregates
        exp.Count,
        exp.Sum,
        exp.Avg,
        exp.Min,
        exp.Max,
        exp.PercentileCont,
        exp.PercentileDisc,
        exp.Mode,
        exp.Stddev,
        exp.StddevPop,
        exp.StddevSamp,
        exp.Variance,
        exp.VariancePop,
        exp.ArrayAgg,
        exp.GroupConcat,  # string_agg
        exp.LogicalOr,  # bool_or
        exp.LogicalAnd,  # bool_and
        # Window functions
        exp.RowNumber,
        exp.Rank,
        exp.DenseRank,
        exp.PercentRank,
        exp.CumeDist,
        exp.Ntile,
        exp.Lag,
        exp.Lead,
        exp.FirstValue,
        exp.LastValue,
        exp.NthValue,
        # Numbers
        exp.Round,
        exp.Abs,
        exp.Ceil,
        exp.Floor,
        exp.Trunc,
        exp.Sign,
        exp.Sqrt,
        exp.Pow,
        exp.Ln,
        exp.Log,
        exp.Exp,
        exp.Greatest,
        exp.Least,
        # Conditions and conversions. sqlglot counts AND and OR as functions.
        exp.And,
        exp.Or,
        exp.Case,
        exp.If,  # the WHEN branches of a CASE
        exp.Coalesce,
        exp.Nullif,
        exp.Cast,
        exp.Exists,
        # Dates
        exp.TimestampTrunc,  # date_trunc
        exp.Extract,  # extract, date_part
        exp.TimeToStr,  # to_char
        exp.StrToDate,  # to_date
        exp.DateFromParts,  # make_date
        exp.Date,
        # Text
        exp.Lower,
        exp.Upper,
        exp.Initcap,
        exp.Length,
        exp.Trim,
        exp.Substring,
        exp.Left,
        exp.Right,
        exp.Concat,
        exp.ConcatWs,
        exp.Replace,
        exp.SplitPart,
        exp.StrPosition,
        # Arrays
        exp.Array,
        exp.ArraySize,  # cardinality, array_length
        exp.ArrayToString,
        exp.ArrayContainsAll,  # the @> operator
        exp.Unnest,
        exp.Explode,  # unnest in the select list
    }
)

# The data has a fixed "as of" date that stands in for today, so the real clock
# would give wrong answers. Refused with a hint the model can act on.
CLOCK_FUNCTIONS: tuple[type[exp.Func], ...] = (
    exp.CurrentDate,
    exp.CurrentTimestamp,
    exp.CurrentTime,
    exp.Localtimestamp,
)


class UnsafeSQLError(ValueError):
    """The SQL may not be run. The message says why, and is safe to show the caller."""


def checked_select(sql: str, allowed_views: Collection[str]) -> str:
    """`sql` as a single read-only SELECT over `allowed_views`, written out again from
    its parsed form with every view schema-qualified.

    `allowed_views` holds qualified names such as "analytics.v_ticket_facts". An
    unqualified table name means a view in the analytics schema.

    Raises UnsafeSQLError if `sql` is anything else.
    """
    if not sql.strip():
        raise UnsafeSQLError("The SQL is empty.")
    if len(sql) > MAX_SQL_LENGTH:
        raise UnsafeSQLError(f"The SQL is longer than {MAX_SQL_LENGTH} characters.")

    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except SqlglotError as error:
        raise UnsafeSQLError(f"The SQL could not be parsed: {_parse_problem(error)}") from error
    if len(statements) != 1:
        raise UnsafeSQLError("Send exactly one statement.")
    statement = statements[0]

    if not isinstance(statement, exp.Select | exp.SetOperation):
        raise UnsafeSQLError("Only SELECT statements are allowed.")
    for node in statement.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise UnsafeSQLError(
                "Only reading is allowed: the statement may not write, lock rows, "
                "or change the database."
            )

    _check_functions(statement)
    try:
        # Adds the schema to every table name that is not a reference to a WITH query
        # in scope at that point.
        statement = qualify_tables(statement, db=ANALYTICS_SCHEMA, dialect=DIALECT)
    except SqlglotError as error:
        raise UnsafeSQLError("The SQL could not be analysed.") from error
    _check_tables(statement, allowed_views)

    return statement.sql(dialect=DIALECT, comments=False, pretty=True)


def _check_functions(statement: exp.Expression) -> None:
    for function in statement.find_all(exp.Func):
        if isinstance(function, CLOCK_FUNCTIONS):
            raise UnsafeSQLError(
                "The current date and time are not available. The data has a fixed "
                "date that stands in for today: use as_of_date from analytics.v_data_window."
            )
        if type(function) not in ALLOWED_FUNCTIONS:
            name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
            raise UnsafeSQLError(f"The function {name.lower()} is not allowed.")
    # schema.function(...): no approved function needs a schema.
    for dotted in statement.find_all(exp.Dot):
        if isinstance(dotted.expression, exp.Func):
            raise UnsafeSQLError("Functions may not be schema-qualified.")


def _check_tables(statement: exp.Expression, allowed_views: Collection[str]) -> None:
    allowed = sorted(allowed_views)
    with_queries = {_name(cte.args["alias"].this) for cte in statement.find_all(exp.CTE)}
    for table in statement.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise UnsafeSQLError("Functions that return tables are not allowed in FROM.")
        name = _name(table.this)
        schema = table.args.get("db")
        if table.args.get("catalog") is not None:
            raise UnsafeSQLError(f"Only these views can be queried: {', '.join(allowed)}.")
        if schema is None:
            # qualify_tables left it bare, so it refers to a WITH query. Checked again
            # here so that this does not rest on that function alone.
            if name not in with_queries:
                raise UnsafeSQLError(f"{name} is not a view that can be queried.")
            continue
        qualified = f"{_name(schema)}.{name}"
        if qualified not in allowed:
            raise UnsafeSQLError(
                f"{qualified} cannot be queried. Only these views can: {', '.join(allowed)}."
            )


def _name(identifier: exp.Identifier) -> str:
    """The name as Postgres reads it: folded to lower case unless it is quoted."""
    return identifier.this if identifier.quoted else identifier.this.lower()


def _parse_problem(error: SqlglotError) -> str:
    details = getattr(error, "errors", None)
    if details:
        first = details[0]
        return f"{first.get('description')} (line {first.get('line')}, column {first.get('col')})"
    return "it is not valid PostgreSQL"
