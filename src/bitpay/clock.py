"""The exercise clock. Business time comes from the database, never from the computer's clock."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg

from .errors import InvalidInput

ISRAEL = ZoneInfo("Asia/Jerusalem")
SCENARIO_START = datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)  # 10:00 in Israel, profile already active


def now(conn: psycopg.Connection) -> datetime:
    """The shared lock keeps the clock still until this step commits, so a December transfer cannot arrive after December was invoiced."""
    row = conn.execute("SELECT instant FROM exercise_clock FOR SHARE").fetchone()

    return row["instant"]


def advance(conn: psycopg.Connection, target: datetime) -> datetime:
    """The clock only moves forward: moving back would reopen expired approvals."""
    if target.tzinfo is None:
        raise InvalidInput("נדרש זמן עם אזור זמן")

    current = conn.execute("SELECT instant FROM exercise_clock FOR UPDATE").fetchone()["instant"]

    if target < current:
        raise InvalidInput("שעון התרגיל אינו נע לאחור", current=current.isoformat())

    conn.execute("UPDATE exercise_clock SET instant = %s", (target,))

    return target


def readable(moment: str | None) -> str:
    """An ISO instant as people in Israel read it."""
    return "—" if moment is None else datetime.fromisoformat(moment).astimezone(ISRAEL).strftime("%d.%m.%Y %H:%M")


def israel_day(instant: datetime) -> date:
    return instant.astimezone(ISRAEL).date()


def israel_month(instant: datetime) -> str:
    return f"{instant.astimezone(ISRAEL):%Y-%m}"


def israel_year(instant: datetime) -> int:
    return instant.astimezone(ISRAEL).year


def next_month_start_utc(instant: datetime) -> datetime:
    """Plan changes follow the supplied catalog, whose months start at 00:00 UTC."""
    utc = instant.astimezone(timezone.utc)
    first = utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    return (first + timedelta(days=32)).replace(day=1)
