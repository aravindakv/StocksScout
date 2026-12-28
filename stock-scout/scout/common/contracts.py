"""The request and response shapes that services exchange. Changing one is an API change."""

from datetime import date as Date
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from scout.common.extra_fields import ACCOUNT_FIELDS

Symbol = Annotated[str, Field(pattern=r"^[A-Z0-9&\-]{1,30}$")]
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------- market data ----------
class Instrument(Strict):
    symbol: Symbol
    name: str = Field(default="", max_length=200)
    instrument_token: int
    tick_size: float = Field(default=0.05, gt=0, description="prices must be a multiple of this")


Size = Literal["Large", "Mid", "Small"]
Sector = Annotated[str, Field(min_length=2, max_length=80)]


class StockClass(Strict):
    """What a company does and how large it is. What is not given stays as it was."""

    symbol: Symbol
    sector: Sector | None = None
    size: Size | None = None


class Trade(Strict):
    """One purchase or sale of your own, from Zerodha's tradebook."""

    trade_id: str = Field(min_length=1, max_length=40)
    symbol: Symbol
    day: Date
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0)
    price: float = Field(ge=0)


class CandleBatch(Strict):
    """Candles are [date, open, high, low, close, volume], oldest first."""

    symbol: Symbol
    mode: Literal["append", "replace"]
    candles: list[tuple[Date, float, float, float, float, int]] = Field(min_length=1, max_length=12_000)


class MinuteBatch(Strict):
    """Prices in steps of five minutes, as [start, open, high, low, close, volume], oldest first. They
    replace everything that is stored for the days `first` to `last`."""

    symbol: Symbol
    first: Date
    last: Date
    complete: bool = Field(default=True, description="false while the last day is still trading")
    bars: list[tuple[AwareDatetime, float, float, float, float, int]] = Field(min_length=1, max_length=2000)


ChartRange = Literal["1d", "5d", "1m", "6m", "1y", "5y", "all"]


class Holding(Strict):
    symbol: Symbol
    quantity: float
    average_price: float
    last_price: float


class Quote(Strict):
    """The latest price of today."""

    symbol: Symbol
    price: float = Field(gt=0)
    previous_close: float = Field(gt=0)
    open: float | None = Field(default=None, gt=0)
    at: datetime
    trading: bool = Field(
        default=False, description="prices move, so this one belongs into the graph of today"
    )


class LoaderReport(Strict):
    """What the loader on the computer is doing, for the web page."""

    text: str = Field(default="", max_length=300)
    login: bool = False  # Kite wants a new sign-in
    busy: bool = False


class Accounts(Strict):
    """Figures of one company, named as in extra_fields.ACCOUNT_FIELDS."""

    symbol: Symbol
    source: str = Field(max_length=200)
    data: dict[str, float] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def known_fields(self) -> "Accounts":
        if unknown := self.data.keys() - ACCOUNT_FIELDS.keys():
            raise ValueError(f"unknown figures: {', '.join(sorted(unknown))}")
        return self


class NewsItem(Strict):
    symbol: Symbol
    title: str = Field(min_length=3, max_length=300)
    url: str = Field(pattern=r"^https?://[^\s\"'<>]{4,900}$")  # shown as a link, so no other schemes
    source: str = Field(max_length=100)
    published: datetime


# ---------- criteria ----------
class Condition(Strict):
    """Compares a field with a number, a range, or another field (optionally scaled)."""

    field: FieldName
    op: Literal["<", "<=", ">", ">=", "between"]
    value: float | None = None
    low: float | None = None
    high: float | None = None
    other: FieldName | None = None
    multiplier: float = 1.0

    @model_validator(mode="after")
    def one_right_hand_side(self) -> "Condition":
        if self.op == "between":
            if self.low is None or self.high is None or self.value is not None or self.other:
                raise ValueError("'between' needs low and high only")
            if self.low > self.high:
                raise ValueError("low must not be above high")
        elif (self.value is None) == (self.other is None) or self.low is not None or self.high is not None:
            raise ValueError("give either value or other")
        return self


class AllOf(Strict):
    all: list["Rule"] = Field(min_length=1, max_length=20)


class AnyOf(Strict):
    any: list["Rule"] = Field(min_length=1, max_length=20)


Rule = Condition | AllOf | AnyOf


class StrategyPart(Strict):
    """One strategy within a combination."""

    strategy_id: str = Field(max_length=80)
    params: dict[str, Any] = {}
    weight: float = Field(default=1.0, ge=0.1, le=10, description="how much this strategy counts in the fit")


class Selectable(StrategyPart):
    """What to look for: one strategy, or several together, plus extra criteria."""

    more: list[StrategyPart] = Field(default=[], max_length=7)
    need: int | None = Field(
        default=None, ge=1, le=8, description="how many strategies must match; 1 if not given"
    )
    extra_rules: list[Rule] = Field(default=[], max_length=20)
    min_turnover_cr: float = Field(default=5.0, ge=0, description="20-day average traded value, ₹ crore")
    sectors: list[Sector] = Field(default=[], max_length=60, description="only these; empty for all")
    sizes: list[Size | Literal["not known"]] = Field(
        default=[], max_length=4, description="only these; empty for all"
    )
    per_sector: int | None = Field(default=None, ge=1, le=50, description="most stocks from one sector")
    limit: int = Field(default=20, ge=1, le=200)


class ScreenRequest(Selectable):
    rank_by: FieldName | None = None
    descending: bool | None = None


class ScreenRow(Strict):
    rank: int
    symbol: str
    name: str
    sector: str = ""
    size: str = ""
    metrics: dict[str, float | None]
    matched_by: list[str] = Field(default=[], description="ids of the strategies that this stock matched")


class PartResult(Strict):
    strategy_id: str
    name: str
    version: str
    risk: str
    params: dict[str, Any]
    weight: float
    matched: int


class ScreenResult(Strict):
    run_id: str
    strategy_id: str
    strategy_name: str
    strategy_version: str = ""
    as_of: Date
    stale: bool = False
    params: dict[str, Any]
    parts: list[PartResult] = []
    need: int = 1
    notes: list[str] = []
    rank_by: str
    descending: bool
    universe_size: int
    matched: int
    rows: list[ScreenRow]


class CustomStrategy(Strict):
    """Saved from the web page: criteria, a combination of strategies, or both. The criteria-only
    form can also be written as a YAML file in plugins/strategies."""

    name: str = Field(min_length=3, max_length=80)
    idea: str = Field(default="", max_length=400)
    risk: str = Field(default="Your own criteria. Backtest them first.", max_length=400)
    keywords: list[str] = Field(default=[], max_length=20)
    rules: list[Rule] = Field(default=[], max_length=20)
    parts: list[StrategyPart] = Field(default=[], max_length=8)
    need: int = Field(default=1, ge=1, le=8)
    rank_by: FieldName = "turnover_cr_20d"
    descending: bool = True

    @model_validator(mode="after")
    def something_to_do(self) -> "CustomStrategy":
        if not self.rules and not self.parts:
            raise ValueError("give at least one criterion or one strategy")
        if self.parts and self.need > len(self.parts):
            raise ValueError("need is larger than the number of strategies")
        return self


class BacktestRequest(Selectable):
    cost_pct_per_trade_side: float = Field(default=0.15, ge=0, le=5)
    amount: float = Field(
        default=500_000, ge=1_000, le=1_000_000_000, description="₹ that are followed for the tax"
    )


class StockTestRequest(BacktestRequest):
    symbols: list[Symbol] = Field(min_length=1, max_length=20)


class ChosenStocks(Strict):
    symbols: list[Symbol] = Field(min_length=1, max_length=20)


# ---------- agents ----------
class ResearchRequest(Strict):
    question: str = Field(min_length=3, max_length=600)


IdempotencyKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9_\-]{8,80}$")]


class ResearchJob(ResearchRequest):
    """What the gateway adds to a question before it passes it on."""

    owner: str = Field(max_length=40)
    may_see_holdings: bool
    is_owner: bool = False  # the person who installed the system; a Claude subscription answers only them
    symbol: Symbol | None = None  # set: explain the suggestion for this stock instead of screening
    idempotency_key: IdempotencyKey | None = None


class ExplainRequest(Strict):
    symbol: Symbol


class HeadlineLabel(Strict):
    """What the language model said about one stored headline."""

    id: int
    kind: str = Field(max_length=40)
    serious: bool


class ClaudeQuestion(Strict):
    """From the worker to the program outside Docker that asks Claude."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^[0-9a-f\-]{36}$")
    expires: float  # seconds since 1970; afterwards nobody waits for the reply
    agent: str = Field(max_length=40)
    model: str = Field(max_length=60)
    effort: Literal["low", "medium", "high"]
    system: str = Field(max_length=60_000)
    user: str = Field(max_length=200_000)
    json_schema: dict[str, Any] = Field(alias="schema")


class ClaudeReply(Strict):
    output: dict[str, Any] | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    error: str = Field(default="", max_length=120)


# ---------- orders ----------
class Pick(Strict):
    symbol: Symbol
    fit: float | None = Field(default=None, ge=0, le=100)


class AllocationRequest(Strict):
    picks: list[Pick] = Field(min_length=1, max_length=20)
    amount: float = Field(gt=0, le=100_000_000, description="₹ to spend")
    method: Literal["equal", "calm", "fit"] = "equal"
    max_share_pct: float = Field(
        default=25, gt=0, le=100, description="largest share for one stock, % of the amount"
    )
    max_sector_pct: float = Field(
        default=100, gt=0, le=100, description="largest share for one sector, % of the amount"
    )
    price_buffer_pct: float = Field(
        default=0.5, ge=0, le=5, description="limit price above the last close, %"
    )


class PlanLine(Strict):
    symbol: Symbol
    quantity: int = Field(ge=1, le=1_000_000)
    stop_pct: float | None = Field(
        default=None, ge=1, le=50, description="stop-loss: this far below the price, %"
    )


class PlanRequest(Strict):
    """An order plan. The browser sends symbols and quantities only: prices come from our own data."""

    kind: Literal["buy", "sell", "stop"] = "buy"
    lines: list[PlanLine] = Field(min_length=1, max_length=20)
    # Buy: limit above the price. Sell: limit below it. Stop: limit below the trigger.
    price_buffer_pct: float = Field(default=0.5, ge=0, le=5)

    @model_validator(mode="after")
    def makes_sense(self) -> "PlanRequest":
        if len({x.symbol for x in self.lines}) != len(self.lines):
            raise ValueError("a stock is listed twice")
        if any((x.stop_pct is None) == (self.kind == "stop") for x in self.lines):
            raise ValueError("stop_pct belongs to every line of a stop-loss plan, and to no other")
        return self


class SaleLine(Strict):
    symbol: Symbol
    quantity: float = Field(gt=0, le=10_000_000)


class TaxRequest(Strict):
    """Sales that are only considered. Nothing is stored or ordered."""

    lines: list[SaleLine] = Field(min_length=1, max_length=200)


class PlanDraft(PlanRequest):
    owner: str = Field(max_length=40)
    idempotency_key: IdempotencyKey


LineState = Literal[
    "waiting",
    "sending",
    "submitted",
    "filled",
    "cancelled",
    "rejected",
    "unknown",
    "skipped",
    "active",
    "triggered",  # a stop-loss that waits at Zerodha, and one that has fired
]


class LineReport(Strict):
    """What the order desk tells us about one order."""

    state: LineState
    order_id: str | None = Field(default=None, max_length=40)
    message: str = Field(default="", max_length=500)


# ---------- suggestions ----------
class AdviceRequest(Strict):
    """Which stocks to judge: the given ones, everything you hold, or the best of all."""

    scope: Literal["symbols", "holdings", "best"] = "symbols"
    symbols: list[Symbol] = Field(default=[], max_length=50)
    limit: int = Field(default=10, ge=1, le=50)
    min_turnover_cr: float = Field(default=5, ge=0)


AllOf.model_rebuild()
AnyOf.model_rebuild()
