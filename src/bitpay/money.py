"""Exact money arithmetic: whole agorot in, whole agorot out. No floats and no language model."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .errors import InvalidInput

AGOROT_PER_ILS = 100
BPS_PER_UNIT = 10_000
DAYS_PER_YEAR = 365
CURRENCY = "ILS"


def round_half_up(amount: Decimal) -> int:
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def ils_to_agorot(amount_ils: str | int | Decimal) -> int:
    """Exact conversion; a fraction of an agora is an input error and is never rounded away."""
    if isinstance(amount_ils, float):
        raise InvalidInput("סכום חייב להימסר כטקסט או כמספר שלם, לא כמספר צף")

    try:
        agorot = Decimal(str(amount_ils)) * AGOROT_PER_ILS
    except InvalidOperation as error:
        raise InvalidInput("הסכום אינו מספר") from error

    if not agorot.is_finite() or agorot != agorot.to_integral_value():
        raise InvalidInput("הסכום כולל חלקי אגורה")

    return int(agorot)


def require_positive_agorot(amount_agorot: object) -> int:
    if isinstance(amount_agorot, bool) or not isinstance(amount_agorot, int):
        raise InvalidInput("הסכום חייב להיות מספר שלם של אגורות")

    if amount_agorot <= 0:
        raise InvalidInput("הסכום חייב להיות גדול מאפס")

    return amount_agorot


def format_ils(amount_agorot: int) -> str:
    sign = "-" if amount_agorot < 0 else ""
    shekels, agorot = divmod(abs(amount_agorot), AGOROT_PER_ILS)

    return f"{sign}{shekels:,}.{agorot:02d} ₪"


@dataclass(frozen=True)
class FeeCalculation:
    taxable_agorot: int
    fee_agorot: int


def recipient_fee(received_before: int, amount: int, threshold: int, rate: Decimal) -> FeeCalculation:
    """The fee applies only to the part of this receipt that lies above the annual threshold."""
    taxable = max(0, received_before + amount - threshold) - max(0, received_before - threshold)

    return FeeCalculation(taxable, round_half_up(Decimal(taxable) * rate))


def deposit_interest(principal: int, annual_rate_bps: int, term_days: int) -> int:
    """Simple ACT/365 interest, rounded once at the end."""
    numerator = Decimal(principal) * annual_rate_bps * term_days

    return round_half_up(numerator / (BPS_PER_UNIT * DAYS_PER_YEAR))


def service_cost(quantity: int, monthly_fee: int, included: int, unit_price: int) -> int:
    """PAYG is the case of no monthly fee and no included units."""
    return monthly_fee + max(0, quantity - included) * unit_price
