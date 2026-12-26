"""What a strategy is."""

from collections.abc import Callable
from dataclasses import dataclass

import pandas as pd
from pydantic import BaseModel, ConfigDict


class Params(BaseModel):
    """Base for strategy settings: unknown names are rejected and every value has a default."""

    model_config = ConfigDict(extra="forbid")


# A strategy looks at one row per stock and answers True or False for each.
Screen = Callable[..., pd.Series]


@dataclass(frozen=True)
class Strategy:
    id: str
    name: str
    idea: str  # what the screen looks for, in plain words
    risk: str  # how it typically goes wrong
    params: type[Params]
    rank_by: str
    descending: bool
    evidence: tuple[str, ...]  # fields shown next to each match
    screen: Screen
    keywords: tuple[str, ...] = ()  # patterns that lead a question here when no language model is used
    version: str = ""  # fingerprint of the file, filled in by the loader


def strategy(
    *, id: str, name: str, idea: str, risk: str, rank_by: str, descending: bool, evidence: tuple[str, ...],
    params: type[Params] = Params, keywords: tuple[str, ...] = (),
) -> Callable[[Screen], Strategy]:  # fmt: skip
    """Turns a function into a Strategy. The loader finds it because it is defined in the file."""

    def wrap(fn: Screen) -> Strategy:
        return Strategy(id, name, idea, risk, params, rank_by, descending, evidence, fn, keywords)

    return wrap
