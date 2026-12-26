from decimal import Decimal
from typing import Literal

from pydantic import model_validator

from scout.common.config import CommonSettings

# Which model does which work, for each way to reach a language model.
SMALL_AND_LARGE = {
    "stub": ("none", "none"),
    "claude-plan": ("claude-haiku-5-5", "claude-sonnet-5-6"),
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-6"),
    "openai": ("gpt-6-luna", "gpt-6.1-terra"),
}


class AgentSettings(CommonSettings):
    # stub:        no language model; everything runs with the fallbacks, and costs nothing
    # claude-plan: your own Claude subscription, through scripts/claude.sh on your computer
    # anthropic:   the Claude API with ANTHROPIC_API_KEY
    # openai:      the OpenAI API with OPENAI_API_KEY
    llm_provider: Literal["stub", "claude-plan", "anthropic", "openai"] = "stub"
    planner_model: str = ""  # reads questions and headlines; empty = the small model from the table above
    analyst_model: str = ""  # writes texts and explanations; empty = the large one
    # US dollars per million tokens: input, output. Update these when you change a model.
    price_table: dict[str, tuple[Decimal, Decimal]] = {
        "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
        "claude-sonnet-5-6": (Decimal("2.00"), Decimal("10.00")),
        "claude-opus-5-6": (Decimal("4.00"), Decimal("20.00")),
        "gpt-6-luna": (Decimal("0.10"), Decimal("0.50")),
        "gpt-6.1-terra": (Decimal("1.00"), Decimal("5.00")),
        "gpt-6.2-sol": (Decimal("2.00"), Decimal("10.00")),
    }
    daily_budget_usd: Decimal = Decimal("0.50")  # for the two APIs
    claude_calls_per_day: int = 150  # for the subscription, which has limits instead of a price
    llm_timeout_seconds: float = 45
    max_output_tokens: int = 6000  # includes the hidden reasoning of the model
    max_revisions: int = 2
    max_picks: int = 8
    keep_jobs_days: int = 90

    @model_validator(mode="after")
    def choose_models(self) -> "AgentSettings":
        small, large = SMALL_AND_LARGE[self.llm_provider]
        self.planner_model = self.planner_model or small
        self.analyst_model = self.analyst_model or large
        if self.llm_provider in ("anthropic", "openai"):
            for model in (self.planner_model, self.analyst_model):
                if model not in self.price_table:  # without a price, the daily budget could not work
                    raise ValueError(f"no price for {model}: add it to price_table in scout/agents/config.py")
        return self


settings = AgentSettings()  # type: ignore[call-arg]
