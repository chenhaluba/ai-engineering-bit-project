"""The structures agents pass to each other."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

Intent = Literal["BALANCE", "HISTORY", "EXPLAIN", "PENDING", "TRANSFER", "REQUEST_PAYMENT", "WITHDRAW", "FUNDING", "DEPOSIT", "OFFER", "INSIGHTS", "PRODUCT_QUESTION", "RISK_QUEUE", "UNCLEAR"]


class Request(BaseModel):
    """What the person asked for. It holds only what was said: a missing detail stays empty and is asked about."""

    intent: Intent
    amount_ils: str | None = Field(None, description="The amount in shekels exactly as written, digits only")
    customer_id: str | None = Field(None, description="Another customer's id such as C002, only if it was written")
    product_id: str | None = Field(None, description="P02, P03, DP007, DP030 or DP090, only if it was written or clearly named")
    operation_id: str | None = Field(None, description="An operation id, only if it was written")
    reason: str | None = Field(None, description="For a repeated offer: the new reason the representative gave")


class Critique(BaseModel):
    acceptable: bool
    feedback: str = ""


@dataclass(frozen=True)
class AgentResult:
    """`metadata` carries sources, tool names, versions and the data time. It never carries an approval."""
    agent_name: str
    output: dict
    metadata: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)
