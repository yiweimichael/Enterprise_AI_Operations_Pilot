"""Generate the sample analytics dataset: the CSV files in data/analytics/.

Run from backend/:  python -m scripts.generate_analytics

The files are committed, and scripts.seed_analytics loads them as they are. Run this
only to change the dataset, then commit the new files. The output depends only on
the constants below, so running it again writes identical files.

The dataset covers a fixed window, WINDOW_START up to (not including) AS_OF. AS_OF
stands in for today: "last month" means the month before it, whenever the question
is asked, so answers and the tests that check them never drift.

Priorities, statuses, response targets and escalation rules follow the sample
documents (Ticket Handling Guide, Customer Escalation Process), so a metric and the
policy it is measured against agree. Due timestamps are computed here, which keeps
business-day arithmetic out of SQL.
"""

import csv
import io
import math
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from scripts.seed_analytics import ANALYTICS_DIR, TABLES

SEED = 2026
WINDOW_START = date(2025, 12, 1)
AS_OF = date(2026, 12, 1)
AS_OF_AT = datetime.combine(AS_OF, time(0), tzinfo=UTC)
TICKET_COUNT = 1500


@dataclass(frozen=True)
class BusinessDays:
    days: int


# First-response and resolution targets, from the Ticket Handling Guide.
TARGETS: dict[str, tuple[timedelta | BusinessDays, timedelta | BusinessDays]] = {
    "P1": (timedelta(minutes=30), timedelta(hours=4)),
    "P2": (timedelta(hours=2), BusinessDays(1)),
    "P3": (BusinessDays(1), BusinessDays(5)),
    "P4": (BusinessDays(2), BusinessDays(10)),
}
PRIORITY_SHARES = {"P1": 0.03, "P2": 0.12, "P3": 0.45, "P4": 0.40}

# Typical (median) minutes to first response and hours to resolution, and how widely
# they spread (the sigma of a log-normal distribution).
FIRST_RESPONSE_MINUTES = {"P1": (15, 0.6), "P2": (55, 0.6), "P3": (360, 0.9), "P4": (840, 0.9)}
RESOLUTION_HOURS = {"P1": (2.4, 0.55), "P2": (13, 0.5), "P3": (60, 0.7), "P4": (130, 0.7)}
# P2 tickets take longer to resolve in each of the last six months, so the dataset
# has a trend to find. Other months and priorities are steady.
P2_SLOWDOWN = {
    date(2026, 6, 1): 1.0,
    date(2026, 7, 1): 1.15,
    date(2026, 8, 1): 1.35,
    date(2026, 9, 1): 1.55,
    date(2026, 10, 1): 1.8,
    date(2026, 11, 1): 2.1,
}

SEGMENTS = {"enterprise": 8, "mid_market": 14, "smb": 18}
ARR_RANGE_THOUSANDS = {"enterprise": (250, 1200), "mid_market": (60, 250), "smb": (12, 60)}
ACTIVE_USERS_RANGE = {"enterprise": (200, 1500), "mid_market": (40, 200), "smb": (8, 40)}
# How many tickets an account opens, relative to an SMB account.
TICKET_WEIGHT = {"enterprise": 4.0, "mid_market": 2.0, "smb": 1.0}
REGION_SHARES = {"NA": 0.5, "EMEA": 0.32, "APAC": 0.18}

# Accounts written to show each risk signal in the Customer Retention Playbook.
# The rest of the data is random.
# Active users in the latest month as a share of two months earlier: a drop of more than 30%.
USAGE_DROPS = {"ACC-1004": 0.62, "ACC-1011": 0.55, "ACC-1019": 0.50, "ACC-1027": 0.66}
# A drop of exactly 30%, which is not "more than 30%": this account is not at risk.
USAGE_DROP_AT_THRESHOLD = "ACC-1033"
SPONSOR_DEPARTED = {
    "ACC-1011": date(2026, 8, 14),
    "ACC-1022": date(2026, 10, 2),
    "ACC-1036": date(2026, 11, 10),
}
# Extra P1 and P2 tickets opened in the current quarter (three or more is a risk signal).
EXTRA_URGENT_TICKETS = {"ACC-1007": 4, "ACC-1019": 3, "ACC-1030": 5}
CURRENT_QUARTER_START = date(2026, 10, 1)
# At-risk accounts that renew within 90 days of AS_OF. Other renewal dates are random.
RENEWAL_DATES = {
    "ACC-1004": date(2026, 12, 21),
    "ACC-1011": date(2027, 1, 17),
    "ACC-1030": date(2027, 2, 14),
}

ACCOUNT_NAMES = (
    "Alderbrook Freight",
    "Northgate Dental Group",
    "Quillon Robotics",
    "Harrow & Pine Logistics",
    "Saltmarsh Brewing Co.",
    "Verity Home Health",
    "Bluefinch Media",
    "Coppergate Insurance",
    "Tamsin Foods",
    "Larkfield Energy",
    "Orrin Aerospace",
    "Pemberton Outfitters",
    "Hollis Marine Supply",
    "Juniper Lane Schools",
    "Ridgeline Telecom",
    "Marlowe Legal Partners",
    "Castellan Security",
    "Fennick Pharmaceuticals",
    "Wrenhouse Publishing",
    "Dunmore Steelworks",
    "Islay Travel Group",
    "Thornbury Credit Union",
    "Kestrel Bay Hotels",
    "Ashgrove Veterinary",
    "Meridian Fields Agriculture",
    "Lowell & Sato Architects",
    "Pinecrest Auto Parts",
    "Halcyon Fitness",
    "Brackenridge Mining",
    "Solvane Chemicals",
    "Everwick Candles",
    "Tidewater Seafood",
    "Glasswing Analytics",
    "Ostrander Property Management",
    "Calloway Instruments",
    "Mistral Cycles",
    "Redfern Staffing",
    "Wyndmoor Textiles",
    "Baxley Water Utility",
    "Corwen Games",
)


def add_business_days(start: datetime, days: int) -> datetime:
    """`days` business days after `start`, at the same time of day.

    Business days are Monday to Friday in UTC; there are no holidays. A ticket opened
    at a weekend starts its clock at 00:00 on Monday.
    """
    current = start
    if current.weekday() >= 5:
        monday = current.date() + timedelta(days=7 - current.weekday())
        current = datetime.combine(monday, time(0), tzinfo=UTC)
    remaining = days
    while remaining:
        current += timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current


def due_at(opened_at: datetime, target: timedelta | BusinessDays) -> datetime:
    if isinstance(target, BusinessDays):
        return add_business_days(opened_at, target.days)
    return opened_at + target


def months() -> list[date]:
    """The first day of each month in the window."""
    result = [WINDOW_START]
    while (following := (result[-1] + timedelta(days=32)).replace(day=1)) < AS_OF:
        result.append(following)
    return result


def build_accounts(rng: random.Random) -> list[dict]:
    segments = [segment for segment, count in SEGMENTS.items() for _ in range(count)]
    rng.shuffle(segments)
    accounts = []
    for number, (name, segment) in enumerate(zip(ACCOUNT_NAMES, segments, strict=True), start=1001):
        account_id = f"ACC-{number}"
        region = rng.choices(list(REGION_SHARES), list(REGION_SHARES.values()))[0]
        arr_usd = rng.randrange(*ARR_RANGE_THOUSANDS[segment]) * 1000
        random_renewal = AS_OF + timedelta(days=rng.randrange(365))
        accounts.append(
            {
                "account_id": account_id,
                "name": name,
                "segment": segment,
                "region": region,
                "arr_usd": arr_usd,
                "renewal_date": RENEWAL_DATES.get(account_id, random_renewal),
                "sponsor_departed_at": SPONSOR_DEPARTED.get(account_id),
            }
        )
    return accounts


def build_usage(rng: random.Random, accounts: list[dict]) -> list[dict]:
    """Monthly active users per account: a slow random drift, plus the scripted drops."""
    all_months = months()
    rows = []
    for account in accounts:
        account_id = account["account_id"]
        users = float(rng.randrange(*ACTIVE_USERS_RANGE[account["segment"]]))
        series = []
        for _ in all_months:
            series.append(max(1, round(users)))
            users *= 1 + rng.gauss(0.01, 0.04)
        # The usage signal compares the latest month with two months earlier.
        if account_id == USAGE_DROP_AT_THRESHOLD:
            series[-3] = max(10, round(series[-3], -1))
            series[-2] = round(series[-3] * 0.85)
            series[-1] = series[-3] * 7 // 10
        elif account_id in USAGE_DROPS:
            share = USAGE_DROPS[account_id]
            series[-2] = round(series[-3] * math.sqrt(share))
            series[-1] = round(series[-3] * share)
        rows += [
            {"account_id": account_id, "month": month, "active_users": active_users}
            for month, active_users in zip(all_months, series, strict=True)
        ]
    return rows


def build_tickets(rng: random.Random, accounts: list[dict]) -> list[dict]:
    account_ids = [account["account_id"] for account in accounts]
    account_weights = [
        TICKET_WEIGHT[account["segment"]] * rng.uniform(0.6, 1.4) for account in accounts
    ]
    days = [WINDOW_START + timedelta(days=n) for n in range((AS_OF - WINDOW_START).days)]
    # Fewer tickets at weekends, and volume grows by a quarter over the year.
    day_weights = [
        (0.3 if day.weekday() >= 5 else 1.0) * (1 + 0.25 * n / len(days))
        for n, day in enumerate(days)
    ]
    current_quarter = [day for day in days if day >= CURRENT_QUARTER_START]

    opened: list[tuple[datetime, str, str]] = []
    for account_id, count in EXTRA_URGENT_TICKETS.items():
        for _ in range(count):
            priority = "P1" if rng.random() < 0.3 else "P2"
            opened.append((_time_on(rng, rng.choice(current_quarter)), account_id, priority))
    while len(opened) < TICKET_COUNT:
        day = rng.choices(days, day_weights)[0]
        account_id = rng.choices(account_ids, account_weights)[0]
        priority = rng.choices(list(PRIORITY_SHARES), list(PRIORITY_SHARES.values()))[0]
        opened.append((_time_on(rng, day), account_id, priority))
    opened.sort()

    return [
        {"ticket_id": f"TKT-{number:05d}", **_ticket(rng, opened_at, account_id, priority)}
        for number, (opened_at, account_id, priority) in enumerate(opened, start=1)
    ]


def _time_on(rng: random.Random, day: date) -> datetime:
    """A time on `day`, to the minute: three in four fall between 08:00 and 18:00."""
    minute = rng.randrange(8 * 60, 18 * 60) if rng.random() < 0.75 else rng.randrange(24 * 60)
    return datetime.combine(day, time(0), tzinfo=UTC) + timedelta(minutes=minute)


def _ticket(rng: random.Random, opened_at: datetime, account_id: str, priority: str) -> dict:
    median_minutes, spread = FIRST_RESPONSE_MINUTES[priority]
    response_after = timedelta(
        minutes=max(1, round(median_minutes * rng.lognormvariate(0, spread)))
    )
    median_hours, spread = RESOLUTION_HOURS[priority]
    if priority == "P2":
        median_hours *= P2_SLOWDOWN.get(opened_at.date().replace(day=1), 1.0)
    resolved_after = max(
        timedelta(minutes=round(median_hours * 60 * rng.lognormvariate(0, spread))),
        response_after + timedelta(minutes=5),
    )

    # Anything that would happen on or after AS_OF has not happened yet.
    first_responded_at = opened_at + response_after
    resolved_at = opened_at + resolved_after
    if first_responded_at >= AS_OF_AT:
        first_responded_at = None
    if resolved_at >= AS_OF_AT:
        resolved_at = None

    if first_responded_at is None:
        status = "new"
    elif resolved_at is None:
        status = "pending_customer" if rng.random() < 0.3 else "open"
    elif resolved_at + timedelta(days=7) <= AS_OF_AT:
        # A resolved ticket closes after 7 days without a customer reply.
        status = "closed"
    else:
        status = "resolved"

    # Customer Escalation Process: every P1 is escalated, and reaches L3 once open for
    # more than 2 hours; a P2 is escalated when not resolved within 4 hours. A few
    # other tickets are escalated because the customer asks for it.
    open_for = (resolved_at or AS_OF_AT) - opened_at
    if priority == "P1":
        escalation_level = "L3" if open_for > timedelta(hours=2) else "L2"
    elif priority == "P2":
        escalation_level = "L2" if open_for > timedelta(hours=4) else None
    else:
        escalation_level = "L2" if rng.random() < 0.02 else None

    first_response_target, resolution_target = TARGETS[priority]
    return {
        "account_id": account_id,
        "priority": priority,
        "status": status,
        "opened_at": opened_at,
        "first_responded_at": first_responded_at,
        "resolved_at": resolved_at,
        "first_response_due_at": due_at(opened_at, first_response_target),
        "resolution_due_at": due_at(opened_at, resolution_target),
        "escalated": escalation_level is not None,
        "escalation_level": escalation_level,
    }


def generate() -> dict[str, str]:
    """The text of each table's CSV file, by table name."""
    rng = random.Random(SEED)
    accounts = build_accounts(rng)
    rows = {
        "data_window": [{"window_start": WINDOW_START, "as_of_date": AS_OF}],
        "accounts": accounts,
        "account_usage_monthly": build_usage(rng, accounts),
        "tickets": build_tickets(rng, accounts),
    }
    return {table: _to_csv(rows[table], columns) for table, columns in TABLES.items()}


def _to_csv(rows: list[dict], columns: tuple[str, ...]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_cell(row[column]) for column in columns])
    return buffer.getvalue()


def _cell(value: object) -> str:
    """Empty for None (loaded as NULL), true/false for booleans, ISO 8601 for dates."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, date | datetime):
        return value.isoformat()
    return str(value)


def main(directory: Path = ANALYTICS_DIR) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for table, content in generate().items():
        (directory / f"{table}.csv").write_text(content, encoding="utf-8", newline="\n")
        print(f"Wrote {table}.csv ({content.count(chr(10)) - 1} rows)")


if __name__ == "__main__":
    main()
