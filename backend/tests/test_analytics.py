"""The analytics schema (migration 0004) and its sample dataset.

Three things are checked: the dataset is fixed, the views compute each metric as the
sample documents define it, and the two database roles can read their approved views
and nothing else. The role checks run SQL as the role itself, so they hold even if
the analytics tool's own SQL checks are bypassed.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import Connection, Row, text
from sqlalchemy.exc import DBAPIError

from app.config import Settings
from scripts.generate_analytics import add_business_days, generate
from scripts.seed_analytics import ANALYTICS_DIR, TABLES, enable_role_logins, seed_analytics

READER = "analytics_reader"
ACCOUNT_READER = "analytics_account_reader"
ROLES = (READER, ACCOUNT_READER)

TICKET_VIEWS = {"analytics.v_data_window", "analytics.v_ticket_facts", "analytics.v_ticket_monthly"}
APPROVED_VIEWS = {
    READER: TICKET_VIEWS,
    ACCOUNT_READER: TICKET_VIEWS | {"analytics.v_account_health"},
}


@pytest.fixture
def analytics(db: Connection) -> Connection:
    """The database with the sample dataset loaded."""
    seed_analytics(db)
    return db


@pytest.fixture
def empty_analytics(db: Connection) -> Connection:
    """The database with empty analytics tables, as of 2026-12-01, for hand-made rows."""
    db.execute(text("TRUNCATE " + ", ".join(f"analytics.{table}" for table in TABLES)))
    db.execute(
        text(
            "INSERT INTO analytics.data_window (window_start, as_of_date) "
            "VALUES ('2025-12-01', '2026-12-01')"
        )
    )
    return db


def run_as(db: Connection, role: str, sql: str) -> list[Row]:
    """The rows `sql` returns when run as `role`. The role switch is undone afterwards."""
    with db.begin_nested() as savepoint:
        db.execute(text(f"SET LOCAL ROLE {role}"))
        result = db.execute(text(sql))
        rows = list(result.all()) if result.returns_rows else []
        savepoint.rollback()
    return rows


def assert_denied(db: Connection, role: str, sql: str) -> None:
    with pytest.raises(DBAPIError, match="permission denied|must be owner"):
        run_as(db, role, sql)


# The dataset


def test_the_committed_files_are_what_the_generator_writes():
    for table, content in generate().items():
        committed = (ANALYTICS_DIR / f"{table}.csv").read_text(encoding="utf-8")
        assert committed == content, f"{table}.csv differs: run scripts.generate_analytics"


def test_a_business_day_target_skips_the_weekend():
    friday_afternoon = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)

    assert add_business_days(friday_afternoon, 1) == datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
    assert add_business_days(friday_afternoon, 5) == datetime(2026, 12, 4, 15, 0, tzinfo=UTC)


def test_a_ticket_opened_at_a_weekend_starts_its_clock_on_monday():
    saturday = datetime(2026, 11, 28, 10, 30, tzinfo=UTC)

    assert add_business_days(saturday, 1) == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


def test_loading_gives_the_same_fixed_dataset_every_time(db):
    first = seed_analytics(db)
    second = seed_analytics(db)

    assert (
        first
        == second
        == {
            "data_window": 1,
            "accounts": 40,
            "tickets": 1500,
            "account_usage_monthly": 480,
        }
    )
    window = db.execute(text("SELECT window_start, as_of_date FROM analytics.data_window")).one()
    assert tuple(window) == (date(2025, 12, 1), date(2026, 12, 1))
    # Twelve whole months, and nothing dated on or after the "as of" date.
    opened = db.execute(
        text("SELECT min(opened_date), max(opened_date) FROM analytics.v_ticket_facts")
    ).one()
    assert tuple(opened) == (date(2025, 12, 1), date(2026, 11, 30))


def test_a_file_with_the_wrong_columns_is_rejected_before_anything_is_deleted(analytics, tmp_path):
    for table in TABLES:
        (tmp_path / f"{table}.csv").write_bytes((ANALYTICS_DIR / f"{table}.csv").read_bytes())
    (tmp_path / "accounts.csv").write_text("account_id,name\nACC-1,Acme\n", encoding="utf-8")

    with pytest.raises(ValueError, match="accounts.csv"):
        seed_analytics(analytics, tmp_path)

    assert analytics.execute(text("SELECT count(*) FROM analytics.accounts")).scalar_one() == 40


# What each role can reach


@pytest.mark.parametrize("role", ROLES)
def test_a_role_can_select_from_exactly_its_approved_views(db, role):
    """Across every table and view in the database, not only the analytics schema."""
    readable = db.execute(
        text(
            """
            SELECT n.nspname || '.' || c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND n.nspname NOT LIKE 'pg_toast%'
                AND has_table_privilege(:role, c.oid, 'SELECT')
            """
        ),
        {"role": role},
    ).scalars()

    assert set(readable) == APPROVED_VIEWS[role]


@pytest.mark.parametrize("role", ROLES)
def test_a_role_has_no_write_privilege_on_anything(db, role):
    # System catalogs are left out: every role may "update" pg_settings, which only
    # changes settings for its own session.
    writable = db.execute(
        text(
            """
            SELECT n.nspname || '.' || c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND has_table_privilege(
                    :role, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER'
                )
            """
        ),
        {"role": role},
    ).scalars()

    assert list(writable) == []


@pytest.mark.parametrize("role", ROLES)
def test_a_role_has_no_administrative_attributes(db, role):
    attributes = db.execute(
        text(
            "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication "
            "FROM pg_roles WHERE rolname = :role"
        ),
        {"role": role},
    ).one()

    assert not any(attributes)


@pytest.mark.parametrize("role", ROLES)
def test_a_role_reads_each_of_its_approved_views(analytics, role):
    for view in APPROVED_VIEWS[role]:
        assert run_as(analytics, role, f"SELECT count(*) FROM {view}")[0][0] > 0


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "statement",
    [
        # v_data_window is a plain one-table view, which Postgres would let an
        # authorized role write through. Only the missing privilege stops these.
        "INSERT INTO analytics.v_data_window (window_start, as_of_date) "
        "VALUES ('2020-01-01', '2030-01-01')",
        "UPDATE analytics.v_data_window SET as_of_date = '2030-01-01'",
        "DELETE FROM analytics.v_data_window",
        "DELETE FROM analytics.tickets",
        "TRUNCATE analytics.tickets",
        "DROP VIEW analytics.v_ticket_facts",
        "CREATE TABLE analytics.scratch (id integer)",
        "CREATE TABLE public.scratch (id integer)",
        "INSERT INTO audit_logs (event_type) VALUES ('forged')",
    ],
)
def test_a_role_cannot_write_even_with_unchecked_sql(analytics, role, statement):
    assert_denied(analytics, role, statement)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "relation",
    [
        "analytics.accounts",
        "analytics.tickets",
        "analytics.account_usage_monthly",
        "analytics.data_window",
        "users",
        "documents",
        "document_chunks",
        "audit_logs",
        "checkpoints",
    ],
)
def test_a_role_cannot_read_the_tables_behind_the_views_or_the_app(analytics, role, relation):
    assert_denied(analytics, role, f"SELECT * FROM {relation} LIMIT 1")


def analytics_settings(**urls: str) -> Settings:
    return Settings(jwt_secret="x" * 32, _env_file=None, **urls)


def can_login(db: Connection) -> dict[str, bool]:
    rows = db.execute(
        text("SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname LIKE 'analytics%'")
    )
    return dict(tuple(row) for row in rows)


def test_a_role_can_sign_in_once_its_url_is_configured(db):
    db.execute(text(f"ALTER ROLE {READER} NOLOGIN"))
    db.execute(text(f"ALTER ROLE {ACCOUNT_READER} NOLOGIN"))
    # A password with characters that would break out of an unquoted SQL string.
    settings = analytics_settings(
        analytics_reader_url=f"postgresql://{READER}:it's%20a%3B--secret@localhost:5432/copilot"
    )

    enabled = enable_role_logins(db, settings)

    assert enabled == [READER]
    # The role without a URL is left as it was.
    assert can_login(db) == {READER: True, ACCOUNT_READER: False}


@pytest.mark.parametrize(
    "url",
    [
        # The database owner: the MCP server would run model-written SQL as the owner.
        "postgresql://copilot:secret@localhost:5432/copilot",
        f"postgresql://{ACCOUNT_READER}:secret@localhost:5432/copilot",
        f"postgresql://{READER}@localhost:5432/copilot",
    ],
    ids=["owner", "other-role", "no-password"],
)
def test_a_url_for_another_user_or_without_a_password_is_refused(db, url):
    with pytest.raises(ValueError, match="ANALYTICS_READER_URL must sign in as analytics_reader"):
        enable_role_logins(db, analytics_settings(analytics_reader_url=url))


# How the views define each metric


def add_account(db: Connection, account_id: str, sponsor_departed_at: str | None = None) -> None:
    db.execute(
        text(
            "INSERT INTO analytics.accounts VALUES "
            "(:id, :id, 'smb', 'NA', 10000, '2027-06-01', :sponsor_departed_at)"
        ),
        {"id": account_id, "sponsor_departed_at": sponsor_departed_at},
    )


def add_ticket(
    db: Connection,
    ticket_id: str,
    account_id: str,
    opened_at: str,
    priority: str = "P1",
    first_responded_at: str | None = None,
    resolved_at: str | None = None,
    first_response_due_at: str | None = None,
    resolution_due_at: str | None = None,
) -> None:
    """A ticket; times are UTC. With no due times given, both targets are a year away."""
    status = "new" if first_responded_at is None else "open" if resolved_at is None else "closed"
    db.execute(
        text(
            """
            INSERT INTO analytics.tickets (
                ticket_id, account_id, priority, status, opened_at, first_responded_at,
                resolved_at, first_response_due_at, resolution_due_at
            )
            SELECT
                :ticket_id, :account_id, :priority, :status, opened_at,
                CAST(:first_responded_at AS timestamp) AT TIME ZONE 'UTC',
                CAST(:resolved_at AS timestamp) AT TIME ZONE 'UTC',
                coalesce(
                    CAST(:first_response_due_at AS timestamp) AT TIME ZONE 'UTC',
                    opened_at + interval '1 year'
                ),
                coalesce(
                    CAST(:resolution_due_at AS timestamp) AT TIME ZONE 'UTC',
                    opened_at + interval '1 year'
                )
            FROM (SELECT CAST(:opened_at AS timestamp) AT TIME ZONE 'UTC' AS opened_at) opened
            """
        ),
        {
            "ticket_id": ticket_id,
            "account_id": account_id,
            "priority": priority,
            "status": status,
            "opened_at": opened_at,
            "first_responded_at": first_responded_at,
            "resolved_at": resolved_at,
            "first_response_due_at": first_response_due_at,
            "resolution_due_at": resolution_due_at,
        },
    )


def add_usage(db: Connection, account_id: str, september: int, november: int) -> None:
    db.execute(
        text(
            "INSERT INTO analytics.account_usage_monthly VALUES "
            "(:id, '2026-09-01', :september), (:id, '2026-10-01', :september), "
            "(:id, '2026-11-01', :november)"
        ),
        {"id": account_id, "september": september, "november": november},
    )


def test_sla_met_is_true_false_or_still_within_target(empty_analytics):
    db = empty_analytics
    add_account(db, "A")
    # Opened on the last day before the "as of" date, 2026-12-01 00:00.
    opened = "2026-11-30 10:00"
    add_ticket(
        db,
        "on-time",
        "A",
        opened,
        first_responded_at="2026-11-30 10:30",
        resolved_at="2026-11-30 14:00",
        first_response_due_at="2026-11-30 10:30",
        resolution_due_at="2026-11-30 14:00",
    )
    add_ticket(
        db,
        "late",
        "A",
        opened,
        first_responded_at="2026-11-30 10:31",
        resolved_at="2026-11-30 14:01",
        first_response_due_at="2026-11-30 10:30",
        resolution_due_at="2026-11-30 14:00",
    )
    add_ticket(
        db,
        "overdue",
        "A",
        opened,
        first_response_due_at="2026-11-30 10:30",
        resolution_due_at="2026-11-30 14:00",
    )
    add_ticket(
        db,
        "not-due-yet",
        "A",
        opened,
        first_response_due_at="2026-12-01 10:00",
        resolution_due_at="2026-12-07 10:00",
    )

    rows = db.execute(
        text(
            "SELECT ticket_id, first_response_sla_met, resolution_sla_met, "
            "first_response_minutes, resolution_hours FROM analytics.v_ticket_facts"
        )
    )

    assert {row.ticket_id: tuple(row)[1:] for row in rows} == {
        "on-time": (True, True, 30, 4),
        "late": (False, False, 31, Decimal("4.02")),
        "overdue": (False, False, None, None),
        "not-due-yet": (None, None, None, None),
    }
    monthly = db.execute(text("SELECT * FROM analytics.v_ticket_monthly")).one()
    # Percentages leave out the ticket that is still within target: 1 met of 3.
    assert (monthly.tickets_opened, monthly.tickets_resolved) == (4, 2)
    assert (monthly.first_response_sla_pct, monthly.resolution_sla_pct) == (
        Decimal("33.3"),
        Decimal("33.3"),
    )


def test_ticket_times_read_the_same_in_any_session_time_zone(empty_analytics):
    db = empty_analytics
    add_account(db, "A")
    # 23:30 UTC on the last day of November is already December in Tokyo.
    add_ticket(db, "T", "A", "2026-11-30 23:30")
    db.execute(text("SET LOCAL TIME ZONE 'Asia/Tokyo'"))

    row = db.execute(
        text("SELECT opened_at, opened_date, opened_month FROM analytics.v_ticket_facts")
    ).one()

    assert tuple(row) == (datetime(2026, 11, 30, 23, 30), date(2026, 11, 30), date(2026, 11, 1))


def test_at_risk_follows_the_three_signals_in_the_retention_playbook(empty_analytics):
    db = empty_analytics
    for account_id in ("steady", "drop-30", "drop-31", "three-urgent", "two-urgent", "no-usage"):
        add_account(db, account_id)
    add_account(db, "sponsor-left", sponsor_departed_at="2026-10-02")
    add_usage(db, "steady", september=100, november=104)
    # "Drops by more than 30%": exactly 30% is not a signal.
    add_usage(db, "drop-30", september=100, november=70)
    add_usage(db, "drop-31", september=100, november=69)
    # "Three or more P1 or P2 tickets in one quarter": the quarter containing 2026-12-01.
    add_ticket(db, "t1", "three-urgent", "2026-10-01 00:00", priority="P1")
    add_ticket(db, "t2", "three-urgent", "2026-10-20 09:00", priority="P2")
    add_ticket(db, "t3", "three-urgent", "2026-11-30 23:59", priority="P2")
    # Two this quarter; last quarter's tickets and P3s do not count.
    add_ticket(db, "t4", "two-urgent", "2026-10-05 09:00", priority="P1")
    add_ticket(db, "t5", "two-urgent", "2026-11-05 09:00", priority="P2")
    add_ticket(db, "t6", "two-urgent", "2026-09-30 23:59", priority="P1")
    add_ticket(db, "t7", "two-urgent", "2026-11-06 09:00", priority="P3")
    add_ticket(db, "t8", "two-urgent", "2026-11-07 09:00", priority="P4")

    rows = db.execute(
        text(
            "SELECT account_id, at_risk, risk_reasons, usage_change_60d_pct, "
            "p1_p2_tickets_this_quarter, days_to_renewal FROM analytics.v_account_health"
        )
    ).all()

    assert {row.account_id: (row.at_risk, row.risk_reasons) for row in rows} == {
        "steady": (False, []),
        "drop-30": (False, []),
        "drop-31": (True, ["usage_drop"]),
        "three-urgent": (True, ["ticket_volume"]),
        "two-urgent": (False, []),
        "no-usage": (False, []),
        "sponsor-left": (True, ["sponsor_departed"]),
    }
    by_id = {row.account_id: row for row in rows}
    assert (by_id["drop-30"].usage_change_60d_pct, by_id["drop-31"].usage_change_60d_pct) == (
        -30,
        -31,
    )
    assert by_id["no-usage"].usage_change_60d_pct is None
    assert by_id["two-urgent"].p1_p2_tickets_this_quarter == 2
    # 2026-12-01 to the renewal date, 2027-06-01.
    assert by_id["steady"].days_to_renewal == 182


# The demo questions: each has one fixed answer, read as the role that asks it


def test_tickets_opened_last_month_by_priority(analytics):
    rows = run_as(
        analytics,
        READER,
        "SELECT priority, count(*) FROM analytics.v_ticket_facts "
        "WHERE opened_month = '2026-11-01' GROUP BY priority",
    )

    assert dict(tuple(row) for row in rows) == {"P1": 2, "P2": 23, "P3": 57, "P4": 54}
    # The monthly view gives the same counts.
    monthly = run_as(
        analytics,
        READER,
        "SELECT priority, tickets_opened FROM analytics.v_ticket_monthly "
        "WHERE month = '2026-11-01'",
    )
    assert dict(tuple(row) for row in monthly) == dict(tuple(row) for row in rows)


def test_share_of_p1_tickets_answered_within_target_last_quarter(analytics):
    [row] = run_as(
        analytics,
        READER,
        "SELECT count(*) FILTER (WHERE first_response_sla_met), count(*) "
        "FROM analytics.v_ticket_facts "
        "WHERE priority = 'P1' AND opened_date >= '2026-07-01' AND opened_date < '2026-10-01'",
    )

    # 13 of 14, or 92.9%.
    assert tuple(row) == (13, 14)


def test_median_p2_resolution_time_over_the_last_six_months(analytics):
    rows = run_as(
        analytics,
        READER,
        "SELECT month, median_resolution_hours FROM analytics.v_ticket_monthly "
        "WHERE priority = 'P2' AND month >= '2026-06-01' ORDER BY month",
    )

    assert [(row.month.month, float(row.median_resolution_hours)) for row in rows] == [
        (6, 13.39),
        (7, 17.63),
        (8, 17.47),
        (9, 21.63),
        (10, 21.01),
        (11, 28.43),
    ]


def test_at_risk_accounts_and_the_arr_they_renew_in_the_next_90_days(analytics):
    rows = run_as(
        analytics,
        ACCOUNT_READER,
        "SELECT account_id, arr_usd, days_to_renewal, risk_reasons "
        "FROM analytics.v_account_health WHERE at_risk ORDER BY account_id",
    )

    assert {row.account_id: row.risk_reasons for row in rows} == {
        "ACC-1004": ["usage_drop"],
        "ACC-1007": ["ticket_volume"],
        "ACC-1011": ["usage_drop", "sponsor_departed"],
        "ACC-1019": ["usage_drop", "ticket_volume"],
        "ACC-1022": ["sponsor_departed"],
        "ACC-1027": ["usage_drop"],
        "ACC-1028": ["ticket_volume"],
        "ACC-1030": ["ticket_volume"],
        "ACC-1036": ["ticket_volume", "sponsor_departed"],
    }
    renewing = [row for row in rows if 0 <= row.days_to_renewal <= 90]
    assert [row.account_id for row in renewing] == [
        "ACC-1004",
        "ACC-1011",
        "ACC-1027",
        "ACC-1030",
        "ACC-1036",
    ]
    assert sum(row.arr_usd for row in renewing) == 2_673_000


def test_the_analyst_role_cannot_ask_about_account_health(analytics):
    assert_denied(
        analytics,
        READER,
        "SELECT account_id, arr_usd FROM analytics.v_account_health WHERE at_risk",
    )
    # Nor reach the same figures another way.
    assert_denied(analytics, READER, "SELECT name, arr_usd FROM analytics.accounts")
    columns = run_as(analytics, READER, "SELECT * FROM analytics.v_ticket_facts LIMIT 1")[0]
    assert not {"name", "arr_usd", "renewal_date"} & set(columns._fields)
