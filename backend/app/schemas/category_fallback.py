import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field


class FallbackAgent(BaseModel):
    id: uuid.UUID
    name: str
    model: Optional[str] = None


class CategoryFallbackRead(BaseModel):
    agent_id: Optional[uuid.UUID] = None
    mode: Literal["suggest", "apply"] = "suggest"
    agents: list[FallbackAgent] = []
    # The picked agent belongs to another member: shown, not editable here.
    agent_name: Optional[str] = None
    agent_is_mine: bool = True
    waiting: int = 0
    # Uncategorized from before the agent was picked: read only on request.
    older: int = 0
    pending: int = 0
    last_run_at: Optional[datetime] = None


class CategoryFallbackUpdate(BaseModel):
    agent_id: Optional[uuid.UUID] = None
    mode: Literal["suggest", "apply"] = "suggest"


class CategoryFallbackRunResponse(BaseModel):
    queued: bool


class CategorySuggestionRead(BaseModel):
    transaction_id: uuid.UUID
    description: str
    payee: Optional[str] = None
    date: date
    amount: Decimal
    type: str
    currency: str
    category_id: uuid.UUID
    category_name: str
    confidence: Optional[int] = None


class SuggestionDecision(BaseModel):
    transaction_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class CategoryChoice(BaseModel):
    transaction_id: uuid.UUID
    category_id: uuid.UUID


class SuggestionChoices(BaseModel):
    """The category a person chose for each transaction: the agent's or another."""

    decisions: list[CategoryChoice] = Field(min_length=1, max_length=500)


class SimilarTransactionRead(BaseModel):
    transaction_id: uuid.UUID
    description: str
    payee: Optional[str] = None
    date: date
    amount: Decimal
    type: str
    currency: str
    suggested_category_id: Optional[uuid.UUID] = None


class SimilarTransactionsRead(BaseModel):
    # The newest ones, at most one fewer than a decision takes.
    transactions: list[SimilarTransactionRead]
    # How many there are in all: more than listed means file these, then ask again.
    total: int


class RuleHintRead(BaseModel):
    field: Literal["payee_id", "payee", "description"]
    value: str
    label: str
    category_id: uuid.UUID
    category_name: str
    count: int


class SuggestionAcceptResponse(BaseModel):
    changed: int
    rule_hints: list[RuleHintRead] = []


class SuggestionRejectResponse(BaseModel):
    rejected: int
