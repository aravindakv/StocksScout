"""Asks the agents a question without any running service: invented prices, no database, no model.

  .venv/bin/python scripts/ask.py "stocks below the 200 day average and all time high"

It prints every message that the agents exchange. Set LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY (or
openai and OPENAI_API_KEY) to try it with a real model.
"""

import asyncio
import json
import os
import pathlib
import sys
from datetime import date
from typing import Any

os.environ.setdefault("INTERNAL_TOKEN", "not-used-by-this-script-at-all")
os.environ.setdefault("LLM_PROVIDER", "stub")

import pandas as pd  # noqa: E402
from fakeredis import FakeAsyncRedis  # noqa: E402

from scout.agents.graph import Agents, build  # noqa: E402
from scout.agents.llm import Llm  # noqa: E402
from scout.common.contracts import ScreenRequest  # noqa: E402
from scout.common.plugins import PluginHost  # noqa: E402
from scout.screener import advice, today  # noqa: E402
from scout.screener.engine import Part, Recipe, run  # noqa: E402
from scout_sdk.fields import compute_features  # noqa: E402
from scout_sdk.sample import candle_frame, demo_holdings, demo_universe  # noqa: E402


class Services:
    """Stands in for the screener and for market data."""

    def __init__(self) -> None:
        self.plugins = PluginHost("plugins")
        self.plugins.refresh()
        self.stocks = demo_universe(date.today(), 60, 900)
        scripts = self.plugins.current.scripts
        last = {s: compute_features(candle_frame(rows), scripts).iloc[-1] for s, _, _, rows in self.stocks}
        self.frame = pd.DataFrame(last).T.astype(float)
        self.frame.insert(0, "name", self.frame.index)
        self.frame = today.join(self.frame, {"quotes": [], "accounts": []})

    async def request(self, _: str, path: str, json: Any = None, **__: Any) -> Any:
        now = self.plugins.current
        if path == "/v1/fields":
            return now.fields
        if path == "/v1/holdings":
            return demo_holdings(self.stocks)
        if path == "/v1/strategies":
            return [
                {"id": s.id, "name": s.name, "idea": s.idea, "risk": s.risk, "keywords": s.keywords,
                 "params": s.params.model_json_schema().get("properties", {})}
                for s in now.strategies.values()
            ]  # fmt: skip
        if path == "/v1/advice":
            known = set(self.frame.columns)
            policy = advice.load(pathlib.Path("plugins/advice.yaml"), known)
            return {"rows": advice.suggest(policy, self.frame.loc[json["symbols"]], [], [])}
        req = ScreenRequest(**json)
        parts = tuple(Part(now.strategies[p.strategy_id], p.params, p.weight) for p in [req, *req.more])
        recipe = Recipe(parts, tuple(req.extra_rules), req.need or 1)
        return run(recipe, self.frame, req, as_of=date.today()).model_dump(mode="json")


async def main(question: str) -> None:
    services = Services()
    graph = build(Agents(Llm(FakeAsyncRedis(decode_responses=True)), services, services))  # type: ignore[arg-type]
    state = {"question": question, "may_see_holdings": True, "is_owner": True}
    answer: dict[str, Any] = {}
    async for step in graph.astream(state, stream_mode="updates"):
        for update in step.values():
            for m in update.get("messages", []):
                text = json.dumps(m.payload, ensure_ascii=False, default=str)
                print(
                    f"{m.sender:>10} -> {m.recipient:<10} {m.kind}: {text[:150]}{'…' if len(text) > 150 else ''}"
                )
            answer = update.get("answer", answer)
    print("\n" + json.dumps(answer, indent=2, ensure_ascii=False, default=str)[:1500])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1]))
