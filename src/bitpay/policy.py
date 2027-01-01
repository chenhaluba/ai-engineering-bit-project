"""Versioned fee policy and activity limits of the BIT_P2P profile. Callers must already hold the customer's wallet lock."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from . import ledger
from .clock import israel_day, israel_month, israel_year
from .errors import LimitExceeded, SourceMissing
from .money import format_ils, recipient_fee
from .operations import BIT_P2P

SEND_DAY, SEND_MONTH, RECEIVE_YEAR = "SEND_DAY", "SEND_MONTH", "RECEIVE_YEAR"


def _effective(conn: psycopg.Connection, table: str, at: datetime) -> dict:
    row = conn.execute(f"SELECT * FROM {table} WHERE effective_from <= %s AND (effective_to IS NULL OR effective_to > %s)", (at, at)).fetchone()

    if row is None:
        raise SourceMissing("אין גרסת מדיניות בתוקף במועד הזה", table=table)

    return row


def fee_policy(conn: psycopg.Connection, at: datetime) -> dict:
    return _effective(conn, "fee_policies", at)


def activity_limits(conn: psycopg.Connection, at: datetime) -> dict:
    return _effective(conn, "activity_limits", at)


def counter(conn: psycopg.Connection, customer_id: str, window_kind: str, window_key: str) -> int:
    row = conn.execute("SELECT posted_agorot FROM activity_counters WHERE customer_id = %s AND window_kind = %s AND window_key = %s",
                       (customer_id, window_kind, window_key)).fetchone()

    return row["posted_agorot"] if row else 0


def _add_to_counter(conn: psycopg.Connection, customer_id: str, window_kind: str, window_key: str, amount: int) -> None:
    conn.execute("""INSERT INTO activity_counters (customer_id, window_kind, window_key, posted_agorot) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (customer_id, window_kind, window_key)
                    DO UPDATE SET posted_agorot = activity_counters.posted_agorot + EXCLUDED.posted_agorot, row_version = activity_counters.row_version + 1""",
                 (customer_id, window_kind, window_key, amount))


def count_posted_transfer(conn: psycopg.Connection, sender: str, recipient: str, amount: int, at: datetime) -> None:
    _add_to_counter(conn, sender, SEND_DAY, israel_day(at).isoformat(), amount)
    _add_to_counter(conn, sender, SEND_MONTH, israel_month(at), amount)
    _add_to_counter(conn, recipient, RECEIVE_YEAR, str(israel_year(at)), amount)


# ------------------------------------------------------------------ fee quote

@dataclass(frozen=True)
class FeeQuote:
    policy_version: str
    rate: object
    business_year: int
    received_before_agorot: int
    taxable_agorot: int
    fee_agorot: int
    verification_status: str

    def same_cost(self, details: dict) -> bool:
        """The recipient agreed to this exact cost under this policy version."""
        return (self.policy_version, self.fee_agorot) == (details["fee_policy_version"], details["quote_fee_agorot"])


def quote_fee(conn: psycopg.Connection, recipient: str, amount: int, at: datetime) -> FeeQuote:
    terms = fee_policy(conn, at)
    year = israel_year(at)
    received_before = counter(conn, recipient, RECEIVE_YEAR, str(year))
    calculation = recipient_fee(received_before, amount, terms["free_threshold_agorot"], terms["recipient_fee_rate"])

    return FeeQuote(terms["fee_policy_version"], terms["recipient_fee_rate"], year, received_before, calculation.taxable_agorot,
                    calculation.fee_agorot, terms["verification_status"])


# ------------------------------------------------------------------ limits

def _reserved_transfers(conn: psycopg.Connection, party_column: str, customer_id: str, at: datetime, excluding: str | None) -> int:
    """Transfers that hold money now and could still be completed."""
    row = conn.execute(f"""SELECT coalesce(sum(o.amount_agorot), 0)::bigint AS reserved FROM operations o JOIN wallet_holds h USING (operation_id)
                           WHERE o.{party_column} = %s AND o.operation_type = 'TRANSFER' AND h.status = 'ACTIVE' AND h.expires_at > %s
                             AND o.operation_id IS DISTINCT FROM %s""", (customer_id, at, excluding)).fetchone()

    return row["reserved"]


def _first_window_posted(conn: psycopg.Connection, sender: str, at: datetime, hours: int) -> int | None:
    """Amount already posted inside the sender's first window, or None when that window is over."""
    row = conn.execute("""SELECT min(posted_at) AS anchor FROM operations
                          WHERE customer_id = %s AND operation_type = 'TRANSFER' AND pricing_profile = %s AND status = 'POSTED'""",
                       (sender, BIT_P2P)).fetchone()
    posted: int | None = 0

    if row["anchor"] is not None:
        if at >= row["anchor"] + timedelta(hours=hours):
            posted = None
        else:
            posted = conn.execute("""SELECT sum(amount_agorot)::bigint AS posted FROM operations WHERE customer_id = %s AND operation_type = 'TRANSFER'
                                     AND pricing_profile = %s AND status = 'POSTED'""", (sender, BIT_P2P)).fetchone()["posted"]

    return posted


def sending_room(conn: psycopg.Connection, sender: str, at: datetime, excluding: str | None = None) -> dict[str, int]:
    """Room left in each sending window. Live reservations count against every window that is open now."""
    limits = activity_limits(conn, at)
    reserved = _reserved_transfers(conn, "customer_id", sender, at, excluding)
    room = {
        "daily_send": limits["daily_send_agorot"] - counter(conn, sender, SEND_DAY, israel_day(at).isoformat()) - reserved,
        "monthly_send": limits["monthly_send_agorot"] - counter(conn, sender, SEND_MONTH, israel_month(at)) - reserved,
    }
    window_posted = _first_window_posted(conn, sender, at, limits["first_window_hours"])

    if window_posted is not None:
        room["first_window"] = limits["first_window_agorot"] - window_posted - reserved

    return room


def capacity_used(conn: psycopg.Connection, customer_id: str, at: datetime, excluding: str | None = None) -> int:
    """Booked balance (holds are already inside it), open deposits with their reserved interest, and money on its way in."""
    deposits = conn.execute("""SELECT coalesce(sum(principal_agorot + maturity_interest_agorot), 0)::bigint AS total FROM deposit_positions
                               WHERE customer_id = %s AND status = 'OPEN'""", (customer_id,)).fetchone()["total"]
    funding = conn.execute("""SELECT coalesce(sum(amount_agorot), 0)::bigint AS total FROM operations WHERE customer_id = %s AND operation_type = 'CARD_FUNDING'
                              AND status IN ('PENDING_GATEWAY', 'GATEWAY_CONFIRMED', 'RECONCILIATION_REQUIRED') AND operation_id IS DISTINCT FROM %s""",
                           (customer_id, excluding)).fetchone()["total"]
    incoming = _reserved_transfers(conn, "counterparty_customer_id", customer_id, at, excluding)

    return ledger.account_balance(conn, ledger.wallet_of(customer_id)) + deposits + funding + incoming


def receiving_room(conn: psycopg.Connection, recipient: str, at: datetime, excluding: str | None = None) -> dict[str, int]:
    limits = activity_limits(conn, at)
    incoming = _reserved_transfers(conn, "counterparty_customer_id", recipient, at, excluding)

    return {
        "annual_receive": limits["annual_receive_agorot"] - counter(conn, recipient, RECEIVE_YEAR, str(israel_year(at))) - incoming,
        "total_funds": limits["max_total_funds_agorot"] - capacity_used(conn, recipient, at, excluding),
    }


LIMIT_NAMES = {"daily_send": "מגבלת העברות יומית", "monthly_send": "מגבלת העברות חודשית", "first_window": "מגבלת חלון ההעברה הראשון",
               "annual_receive": "מגבלת קבלות שנתית", "total_funds": "תקרת הצבירה הכוללת"}


def require_room(room: dict[str, int], amount: int, disclose: bool = True) -> None:
    """Equality is allowed. The other party's room is never disclosed: it would reveal their balance."""
    exceeded = [name for name, left in room.items() if amount > left]

    if exceeded:
        name = exceeded[0]
        left = max(0, room[name])
        message = f"{LIMIT_NAMES[name]} אינה מאפשרת את הסכום" + (f"; נותרו {format_ils(left)}" if disclose else "")
        raise LimitExceeded(message, limit=name, **({"remaining_agorot": left} if disclose else {}))


def check_transfer(conn: psycopg.Connection, sender: str, recipient: str, amount: int, at: datetime, excluding: str | None = None) -> str:
    require_room(sending_room(conn, sender, at, excluding), amount)
    require_room(receiving_room(conn, recipient, at, excluding), amount, disclose=False)

    return activity_limits(conn, at)["activity_limit_version"]


def check_capacity(conn: psycopg.Connection, customer_id: str, additional: int, at: datetime, excluding: str | None = None) -> None:
    require_room({"total_funds": receiving_room(conn, customer_id, at, excluding)["total_funds"]}, additional)
