"""Create the analytics schema: metric tables, approved views, and read-only roles.

The analytics tool (Phase 7) runs SQL written by the model, so what that SQL can
reach is limited by the database, not only by the tool's own checks:

- The tables hold the sample business data. No analytics role can read them.
- The views are the only objects the roles can read. Each metric is defined once,
  in a view ("SLA met", "at risk"), so a query selects a column instead of
  re-deriving the rule.
- Two roles, because account health is for managers and admins only:
  `analytics_reader` reads the ticket views; `analytics_account_reader` also reads
  `v_account_health`. Neither can write anything. They are separate roles, not one
  role switched with SET ROLE, because SQL that got past the tool's checks could
  switch role itself.

The roles are created NOLOGIN. Roles belong to the whole server, not this database,
so they are created only if missing and dropped on downgrade.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

READER = "analytics_reader"
ACCOUNT_READER = "analytics_account_reader"

TABLES = """
CREATE SCHEMA analytics;

-- One row: the period the dataset covers. as_of_date stands in for today, so
-- "last month" has the same answer whenever it is asked.
CREATE TABLE analytics.data_window (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    window_start date NOT NULL,
    as_of_date date NOT NULL,
    CONSTRAINT ck_data_window_order CHECK (window_start < as_of_date)
);

CREATE TABLE analytics.accounts (
    account_id text PRIMARY KEY,
    name text NOT NULL UNIQUE,
    segment text NOT NULL CHECK (segment IN ('smb', 'mid_market', 'enterprise')),
    region text NOT NULL CHECK (region IN ('NA', 'EMEA', 'APAC')),
    arr_usd integer NOT NULL CHECK (arr_usd >= 0),
    renewal_date date NOT NULL,
    sponsor_departed_at date
);

-- Priorities and statuses are the ones in the Ticket Handling Guide. The due
-- timestamps are computed when the data is generated, from that guide's targets.
CREATE TABLE analytics.tickets (
    ticket_id text PRIMARY KEY,
    account_id text NOT NULL REFERENCES analytics.accounts (account_id),
    priority text NOT NULL CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
    status text NOT NULL
        CHECK (status IN ('new', 'open', 'pending_customer', 'resolved', 'closed')),
    opened_at timestamptz NOT NULL,
    first_responded_at timestamptz,
    resolved_at timestamptz,
    first_response_due_at timestamptz NOT NULL,
    resolution_due_at timestamptz NOT NULL,
    escalated boolean NOT NULL DEFAULT false,
    escalation_level text CHECK (escalation_level IN ('L2', 'L3')),
    CONSTRAINT ck_tickets_time_order CHECK (
        first_responded_at >= opened_at
        AND resolved_at >= first_responded_at
        AND first_response_due_at > opened_at
        AND resolution_due_at > opened_at
    ),
    CONSTRAINT ck_tickets_new_until_answered
        CHECK ((status = 'new') = (first_responded_at IS NULL)),
    CONSTRAINT ck_tickets_resolved_status
        CHECK ((status IN ('resolved', 'closed')) = (resolved_at IS NOT NULL)),
    CONSTRAINT ck_tickets_escalation_level
        CHECK (escalated = (escalation_level IS NOT NULL))
);
CREATE INDEX ix_tickets_account_id ON analytics.tickets (account_id);
CREATE INDEX ix_tickets_opened_at ON analytics.tickets (opened_at);

CREATE TABLE analytics.account_usage_monthly (
    account_id text NOT NULL REFERENCES analytics.accounts (account_id),
    month date NOT NULL CHECK (extract(day FROM month) = 1),
    active_users integer NOT NULL CHECK (active_users >= 0),
    PRIMARY KEY (account_id, month)
);
"""

VIEWS = """
CREATE VIEW analytics.v_data_window AS
SELECT window_start, as_of_date FROM analytics.data_window;

-- One row per ticket. Timestamps are shown in UTC without a time zone, so a filter
-- such as opened_at >= '2026-11-01' means the same in every session.
CREATE VIEW analytics.v_ticket_facts AS
SELECT
    t.ticket_id,
    t.account_id,
    a.segment,
    a.region,
    t.priority,
    t.status,
    t.opened_at AT TIME ZONE 'UTC' AS opened_at,
    (t.opened_at AT TIME ZONE 'UTC')::date AS opened_date,
    date_trunc('month', t.opened_at AT TIME ZONE 'UTC')::date AS opened_month,
    t.first_responded_at AT TIME ZONE 'UTC' AS first_responded_at,
    t.resolved_at AT TIME ZONE 'UTC' AS resolved_at,
    round(extract(epoch FROM t.first_responded_at - t.opened_at) / 60, 1)
        AS first_response_minutes,
    round(extract(epoch FROM t.resolved_at - t.opened_at) / 3600, 2) AS resolution_hours,
    CASE
        WHEN t.first_responded_at IS NOT NULL
            THEN t.first_responded_at <= t.first_response_due_at
        WHEN t.first_response_due_at < w.as_of_at THEN false
    END AS first_response_sla_met,
    CASE
        WHEN t.resolved_at IS NOT NULL THEN t.resolved_at <= t.resolution_due_at
        WHEN t.resolution_due_at < w.as_of_at THEN false
    END AS resolution_sla_met,
    t.escalated,
    t.escalation_level
FROM analytics.tickets t
JOIN analytics.accounts a USING (account_id)
CROSS JOIN (
    SELECT as_of_date::timestamp AT TIME ZONE 'UTC' AS as_of_at FROM analytics.data_window
) w;

-- One row per month and priority, for the tickets opened in that month.
CREATE VIEW analytics.v_ticket_monthly AS
SELECT
    opened_month AS month,
    priority,
    count(*) AS tickets_opened,
    count(resolved_at) AS tickets_resolved,
    round(
        100.0 * count(*) FILTER (WHERE first_response_sla_met)
        / nullif(count(first_response_sla_met), 0),
        1
    ) AS first_response_sla_pct,
    round(
        100.0 * count(*) FILTER (WHERE resolution_sla_met)
        / nullif(count(resolution_sla_met), 0),
        1
    ) AS resolution_sla_pct,
    round(
        (percentile_cont(0.5) WITHIN GROUP (ORDER BY resolution_hours))::numeric, 2
    ) AS median_resolution_hours,
    count(*) FILTER (WHERE escalated) AS escalated_tickets
FROM analytics.v_ticket_facts
GROUP BY opened_month, priority;

-- One row per account. The three risk signals are the ones in the Customer
-- Retention Playbook, measured as of as_of_date.
CREATE VIEW analytics.v_account_health AS
WITH w AS (
    SELECT
        as_of_date,
        date_trunc('quarter', as_of_date::timestamp)::date AS quarter_start,
        (date_trunc('month', as_of_date::timestamp) - interval '1 month')::date
            AS latest_month,
        (date_trunc('month', as_of_date::timestamp) - interval '3 months')::date
            AS earlier_month
    FROM analytics.data_window
),
urgent_tickets AS (
    SELECT t.account_id, count(*) AS opened
    FROM analytics.tickets t
    CROSS JOIN w
    WHERE t.priority IN ('P1', 'P2')
        AND (t.opened_at AT TIME ZONE 'UTC')::date >= w.quarter_start
        AND (t.opened_at AT TIME ZONE 'UTC')::date < w.as_of_date
    GROUP BY t.account_id
),
usage AS (
    SELECT
        u.account_id,
        max(u.active_users) FILTER (WHERE u.month = w.latest_month) AS latest_users,
        max(u.active_users) FILTER (WHERE u.month = w.earlier_month) AS earlier_users
    FROM analytics.account_usage_monthly u
    CROSS JOIN w
    GROUP BY u.account_id
),
signals AS (
    SELECT
        a.account_id,
        a.name,
        a.segment,
        a.region,
        a.arr_usd,
        a.renewal_date,
        a.renewal_date - w.as_of_date AS days_to_renewal,
        coalesce(urgent_tickets.opened, 0) AS p1_p2_tickets_this_quarter,
        round(
            100.0 * (usage.latest_users - usage.earlier_users)
            / nullif(usage.earlier_users, 0),
            1
        ) AS usage_change_60d_pct,
        a.sponsor_departed_at IS NOT NULL AS sponsor_departed,
        -- More than 30%, on the exact counts rather than the rounded percentage.
        coalesce(usage.latest_users * 10 < usage.earlier_users * 7, false) AS usage_drop
    FROM analytics.accounts a
    CROSS JOIN w
    LEFT JOIN urgent_tickets USING (account_id)
    LEFT JOIN usage USING (account_id)
)
SELECT
    account_id,
    name,
    segment,
    region,
    arr_usd,
    renewal_date,
    days_to_renewal,
    p1_p2_tickets_this_quarter,
    usage_change_60d_pct,
    sponsor_departed,
    (usage_drop OR p1_p2_tickets_this_quarter >= 3 OR sponsor_departed) AS at_risk,
    array_remove(
        ARRAY[
            CASE WHEN usage_drop THEN 'usage_drop' END,
            CASE WHEN p1_p2_tickets_this_quarter >= 3 THEN 'ticket_volume' END,
            CASE WHEN sponsor_departed THEN 'sponsor_departed' END
        ],
        NULL
    ) AS risk_reasons
FROM signals;
"""

# Descriptions live in the database, next to the definitions, so the analytics tool
# can show the model what each view and column means. Each view maps "" to the
# view's own description and a column name to that column's.
DESCRIPTIONS: dict[str, dict[str, str]] = {
    "v_data_window": {
        "": "One row: the period the data covers. Treat as_of_date as today.",
        "as_of_date": "Treat this as today's date. The data is complete through the day before.",
        "window_start": "The first day the data covers.",
    },
    "v_ticket_facts": {
        "": (
            "One row per customer ticket, with response and resolution times and whether each "
            "target was met."
        ),
        "segment": "The account's size: smb, mid_market or enterprise.",
        "region": "NA, EMEA or APAC.",
        "priority": "P1 (most urgent) to P4.",
        "status": "new, open, pending_customer, resolved or closed.",
        "opened_at": "When the ticket was opened (UTC).",
        "opened_date": "The day the ticket was opened (UTC).",
        "opened_month": "The first day of the month the ticket was opened in.",
        "first_responded_at": "When the first response was sent (UTC). Null if there is none yet.",
        "resolved_at": "When the ticket was resolved (UTC). Null if it is not resolved.",
        "first_response_minutes": (
            "Minutes from opening to the first response. Null if there is none yet."
        ),
        "resolution_hours": (
            "Elapsed hours from opening to resolution, weekends included. Null if not resolved."
        ),
        "first_response_sla_met": (
            "True if the first response met the target for the ticket's priority, false if it "
            "was late or is overdue, null if it is still within target."
        ),
        "resolution_sla_met": (
            "True if the ticket was resolved within the target for its priority, false if it "
            "was late or is overdue, null if it is still within target."
        ),
        "escalated": "Whether the ticket was escalated.",
        "escalation_level": (
            "L2 (Operations Lead) or L3 (Director of Customer Operations). Null if not escalated."
        ),
    },
    "v_ticket_monthly": {
        "": (
            "One row per month and priority. Every figure is about the tickets opened in that "
            "month."
        ),
        "month": "The first day of the month.",
        "tickets_opened": "Tickets opened in the month.",
        "tickets_resolved": "How many of those tickets have been resolved.",
        "first_response_sla_pct": (
            "Percent of those tickets whose first response met the target. Tickets still "
            "within target are left out."
        ),
        "resolution_sla_pct": (
            "Percent of those tickets resolved within the target. Tickets still within target "
            "are left out."
        ),
        "median_resolution_hours": (
            "Median elapsed hours from opening to resolution, for the resolved tickets."
        ),
        "escalated_tickets": "How many of those tickets were escalated.",
    },
    "v_account_health": {
        "": (
            "One row per customer account, with revenue, renewal date and retention risk "
            "signals. Managers and admins only."
        ),
        "arr_usd": "Annual recurring revenue in US dollars.",
        "days_to_renewal": "Days from as_of_date to renewal_date.",
        "p1_p2_tickets_this_quarter": (
            "P1 and P2 tickets opened in the calendar quarter that contains as_of_date. Three "
            "or more is a risk signal."
        ),
        "usage_change_60d_pct": (
            "Percent change in monthly active users between the latest complete month and two "
            "months earlier. A drop of more than 30 is a risk signal."
        ),
        "sponsor_departed": (
            "Whether the customer's main sponsor has left their company. A risk signal."
        ),
        "at_risk": "True when the account shows at least one risk signal.",
        "risk_reasons": (
            "The signals the account shows: usage_drop, ticket_volume, sponsor_departed. "
            "Empty if none."
        ),
    },
}


def _comments() -> str:
    statements = []
    for view, descriptions in DESCRIPTIONS.items():
        for column, description in descriptions.items():
            target = f"COLUMN analytics.{view}.{column}" if column else f"VIEW analytics.{view}"
            quoted = description.replace("'", "''")
            statements.append(f"COMMENT ON {target} IS '{quoted}';")
    return "\n".join(statements)


def _create_role(name: str) -> str:
    return f"""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{name}') THEN
            CREATE ROLE {name} NOLOGIN;
        END IF;
    END
    $$;
    """


GRANTS = f"""
GRANT USAGE ON SCHEMA analytics TO {READER}, {ACCOUNT_READER};
GRANT SELECT ON analytics.v_data_window, analytics.v_ticket_facts, analytics.v_ticket_monthly
    TO {READER}, {ACCOUNT_READER};
GRANT SELECT ON analytics.v_account_health TO {ACCOUNT_READER};
"""


def upgrade() -> None:
    op.execute(TABLES)
    op.execute(VIEWS)
    op.execute(_comments())
    for role in (READER, ACCOUNT_READER):
        op.execute(_create_role(role))
    op.execute(GRANTS)


def downgrade() -> None:
    op.execute("DROP SCHEMA analytics CASCADE")
    for role in (READER, ACCOUNT_READER):
        # A role cannot be dropped while it still holds privileges in this database.
        op.execute(f"DROP OWNED BY {role}")
        op.execute(f"DROP ROLE {role}")
