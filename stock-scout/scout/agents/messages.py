"""What the agents say to each other. Every message is typed, checked and stored.

ScreenPlan, Analysis, Explanation and Headlines are also the schemas that the language model must
fill in. The strict modes of the model providers accept only part of JSON Schema: every field is
required, and there are no defaults and no length limits. Those limits are therefore checked in code.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Agent = Literal[
    "user", "guard", "planner", "screener", "portfolio", "analyst", "critic", "composer", "explainer"
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParamValue(Strict):
    name: str
    value: float


class PlannedCondition(Strict):
    """One extra criterion. Exactly one of value and other is set, or low and high for 'between'."""

    field: str
    op: Literal["<", "<=", ">", ">=", "between"]
    value: float | None
    other: str | None = Field(description="another field to compare with, instead of a value")
    low: float | None
    high: float | None


class ScreenPlan(Strict):
    """Planner -> screener. It can only name a strategy and numbers, so whatever text reached the
    planner, the worst it can produce is a different screen."""

    in_scope: bool = Field(description="false if the question is not about screening NSE stocks")
    strategy_id: str = Field(description="id of exactly one listed strategy")
    also: list[str] = Field(
        description="ids of further strategies, only if the question combines several ideas"
    )
    params: list[ParamValue] = Field(
        description="only parameters of strategy_id that the user asked to change"
    )
    extra_conditions: list[PlannedCondition] = Field(description="extra criteria the user stated")
    limit: int = Field(description="how many stocks the user wants, 5 if not stated")
    reason: str = Field(description="one sentence: why this strategy fits the question")


class StockNote(Strict):
    symbol: str
    why_listed: str = Field(description="which criteria it met, with figures from the data")
    watch_out: str = Field(description="what in the data speaks against it")


class Analysis(Strict):
    """Analyst -> critic."""

    summary: str = Field(description="two or three sentences about the result as a whole")
    notes: list[StockNote]


class Explanation(Strict):
    """Explainer -> critic. It explains a suggestion that fixed rules made. It cannot change it."""

    summary: str = Field(description="two or three sentences: what kind of situation the facts show")
    strongest_for: str = Field(description="the fact that speaks most for the stock, and what it means")
    strongest_against: str = Field(description="the fact that speaks most against it, and what it means")
    blind_spot: str = Field(
        description="what the rules may misjudge for this kind of company, from general knowledge"
    )
    check_first: list[str] = Field(description="two to five things the owner should look up before deciding")


Kind = Literal[
    "results", "order or contract", "dividend or split", "management", "auditor or accounts", "regulator or court",
    "rating or debt", "shares pledged or sold", "merger or expansion", "operations stopped", "routine notice", "other",
]  # fmt: skip


class HeadlineNote(Strict):
    id: int
    kind: Kind
    serious: bool = Field(description="true if a careful owner should read it before buying or keeping")


class Headlines(Strict):
    """The model can only choose from lists here, so a headline that contains instructions gains nothing."""

    notes: list[HeadlineNote]


class Review(Strict):
    """Critic -> analyst or composer."""

    approved: bool
    problems: list[str] = []


class Message(BaseModel):
    sender: Agent
    recipient: Agent
    kind: str
    payload: dict[str, Any]
