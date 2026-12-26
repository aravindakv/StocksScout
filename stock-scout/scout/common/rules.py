"""Evaluates user-written criteria. Rules are data, never code: nothing here calls eval()."""

import operator
from collections.abc import Iterable
from typing import Any

import pandas as pd

from scout.common.contracts import AllOf, AnyOf, Condition, CustomStrategy, Rule
from scout_sdk import Params, Strategy

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
MAX_CONDITIONS, MAX_DEPTH = 40, 5


class RuleError(ValueError):
    """The rule is well formed but cannot be used, e.g. it names an unknown field."""


def conditions(rules: Iterable[Rule], depth: int = 1) -> list[Condition]:
    if depth > MAX_DEPTH:
        raise RuleError(f"rules are nested deeper than {MAX_DEPTH} levels")
    found: list[Condition] = []
    for rule in rules:
        if isinstance(rule, Condition):
            found.append(rule)
        else:
            found += conditions(rule.all if isinstance(rule, AllOf) else rule.any, depth + 1)
    return found


def names_in(rules: list[Rule]) -> list[str]:
    """Every field that the rules mention, in order."""
    return [n for c in conditions(rules) for n in (c.field, c.other) if n]


def check(rules: list[Rule], known: Iterable[str]) -> None:
    flat, known = conditions(rules), set(known)
    if len(flat) > MAX_CONDITIONS:
        raise RuleError(f"more than {MAX_CONDITIONS} conditions")
    if unknown := {n for c in flat for n in (c.field, c.other) if n and n not in known}:
        raise RuleError(f"unknown field: {', '.join(sorted(unknown))}")


def evaluate(rule: Rule, f: pd.DataFrame) -> pd.Series:
    """True for each stock that satisfies the rule. Missing values never satisfy a condition."""
    if isinstance(rule, (AllOf, AnyOf)):
        parts = [evaluate(r, f) for r in (rule.all if isinstance(rule, AllOf) else rule.any)]
        result = parts[0]
        for part in parts[1:]:
            result = result & part if isinstance(rule, AllOf) else result | part
        return result
    left = f[rule.field]
    if rule.op == "between":
        return left.between(rule.low, rule.high)
    right: Any = f[rule.other] * rule.multiplier if rule.other else rule.value
    return OPS[rule.op](left, right).fillna(False).astype(bool)


def match_all(items: list[Rule], f: pd.DataFrame) -> pd.Series:
    mask = pd.Series(True, index=f.index)
    for rule in items:
        mask &= evaluate(rule, f)
    return mask


def as_strategy(id: str, c: CustomStrategy, version: str) -> Strategy:
    """Wraps criteria so that they behave like a strategy written in Python."""
    return Strategy(
        id=id,
        name=c.name,
        idea=c.idea,
        risk=c.risk,
        params=Params,
        rank_by=c.rank_by,
        descending=c.descending,
        evidence=tuple(dict.fromkeys(["close", *names_in(c.rules), c.rank_by])),
        screen=lambda f, _: match_all(c.rules, f),
        keywords=tuple(c.keywords),
        version=version,
    )
