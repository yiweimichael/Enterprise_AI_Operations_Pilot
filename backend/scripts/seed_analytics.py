"""Load the sample analytics dataset from data/analytics/ into the `analytics` schema.

Run from backend/:  python -m scripts.seed_analytics

The dataset is fixed: 12 months of tickets and usage for 40 accounts, with an "as of"
date that stands in for today (see data/README.md). Loading replaces whatever the
tables hold, so it is safe to run repeatedly and always gives the same rows.

The CSV files are written by scripts.generate_analytics and committed, so loading
needs no random numbers and every environment gets identical data.

It also lets the two read-only analytics roles sign in, each with the password in
its connection URL (ANALYTICS_READER_URL and ANALYTICS_ACCOUNT_READER_URL). The
migration creates the roles without a password, so no secret lives in a migration.
"""

from pathlib import Path

from psycopg import sql
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url

from app.config import Settings, get_settings
from app.database import engine

ANALYTICS_DIR = Path(__file__).resolve().parents[2] / "data" / "analytics"

# Each table's CSV columns, in file order. Tables are listed parents first, which is
# the order they must be loaded in.
TABLES: dict[str, tuple[str, ...]] = {
    "data_window": ("window_start", "as_of_date"),
    "accounts": (
        "account_id",
        "name",
        "segment",
        "region",
        "arr_usd",
        "renewal_date",
        "sponsor_departed_at",
    ),
    "tickets": (
        "ticket_id",
        "account_id",
        "priority",
        "status",
        "opened_at",
        "first_responded_at",
        "resolved_at",
        "first_response_due_at",
        "resolution_due_at",
        "escalated",
        "escalation_level",
    ),
    "account_usage_monthly": ("account_id", "month", "active_users"),
}

# The setting that holds each analytics role's connection URL.
ROLE_URL_SETTINGS = {
    "analytics_reader": "analytics_reader_url",
    "analytics_account_reader": "analytics_account_reader_url",
    # The role the MCP CRM tool writes tickets as (migration 0005).
    "crm_writer": "crm_writer_url",
}


def seed_analytics(connection: Connection, directory: Path = ANALYTICS_DIR) -> dict[str, int]:
    """Replace the analytics tables with the CSV files in `directory`.

    Returns the number of rows loaded into each table.
    """
    files = {table: _read_csv(directory / f"{table}.csv", TABLES[table]) for table in TABLES}

    connection.execute(text("TRUNCATE " + ", ".join(f"analytics.{table}" for table in TABLES)))
    loaded = {}
    # COPY runs on the driver connection, inside the same transaction as `connection`.
    with connection.connection.cursor() as cursor:
        for table, columns in TABLES.items():
            # An empty CSV field is loaded as NULL.
            copy_sql = (
                f"COPY analytics.{table} ({', '.join(columns)}) "
                "FROM STDIN WITH (FORMAT csv, HEADER true)"
            )
            with cursor.copy(copy_sql) as copy:
                copy.write(files[table])
            loaded[table] = cursor.rowcount
    return loaded


def _read_csv(path: Path, columns: tuple[str, ...]) -> bytes:
    """The file's bytes, after checking that its header names exactly `columns`."""
    data = path.read_bytes()
    header = data.split(b"\n", 1)[0].decode("utf-8").strip()
    if header != ",".join(columns):
        raise ValueError(f"{path.name}: expected the header {','.join(columns)!r}, got {header!r}")
    return data


def enable_role_logins(connection: Connection, settings: Settings) -> list[str]:
    """Let each MCP server role sign in with the password in its configured URL.

    Returns the roles that were given a password. A role whose URL is not set is
    left as it is. Raises ValueError if a URL names a different user: the MCP server
    would then run model-written SQL as that user.
    """
    enabled = []
    with connection.connection.cursor() as cursor:
        for role, setting in ROLE_URL_SETTINGS.items():
            secret = getattr(settings, setting)
            if secret is None:
                continue
            url = make_url(secret.get_secret_value())
            if url.username != role or not url.password:
                raise ValueError(f"{setting.upper()} must sign in as {role}, with a password.")
            # A password cannot be a bind parameter in ALTER ROLE, so it is quoted
            # by the driver instead.
            cursor.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(url.password)
                )
            )
            enabled.append(role)
    return enabled


def describe_logins(enabled: list[str]) -> str:
    """One line for the seed scripts to print about the analytics roles."""
    if not enabled:
        return (
            "The analytics roles cannot sign in: set ANALYTICS_READER_URL and "
            "ANALYTICS_ACCOUNT_READER_URL in .env, then run this again."
        )
    return f"Analytics roles that can sign in: {', '.join(enabled)}."


def main() -> None:
    with engine.begin() as connection:
        loaded = seed_analytics(connection)
        enabled = enable_role_logins(connection, get_settings())
    print("Loaded analytics data: " + ", ".join(f"{n} {table}" for table, n in loaded.items()))
    print(describe_logins(enabled))


if __name__ == "__main__":
    main()
