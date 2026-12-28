"""Suggestions: fixed rules that speak for or against a stock, and say why.

The rules are data, in plugins/advice.yaml. No language model decides here, so the same figures always
give the same suggestion, and every reason can be checked. A model may have marked a headline as serious.
That works like a word on the list below: it can hold back “Consider buying”, never cause it. The
rules know nothing about the person who asks: not the income, the debts, the goals or the nerves.
"""

import pathlib
import re
from typing import Any, Literal

import numpy as np
import pandas as pd
import yaml
from pydantic import Field, ValidationError

from scout.common import rules
from scout.common.contracts import Rule, Strict
from scout.common.extra_fields import ACCOUNT_FIELDS, TODAY_FIELDS
from scout_sdk import Params, Strategy

LARGE_SHARE_PCT = 25  # of all holdings in one stock
LARGE_SECTOR_PCT = 40  # of all holdings in one sector
# Headlines that a person should read before doing anything. The words only raise a flag. They always
# count, also if a language model has read the headline and found nothing.
SERIOUS = re.compile(
    r"\b(resign\w*|auditor\w*|default\w*|fraud\w*|forensic|insolven\w*|bankrupt\w*|raid\w*|search and seizure|"
    r"penalt\w*|show cause|investigat\w*|suspen\w*|delist\w*|downgrad\w*|pledge\w*|encumbrance|"
    r"litigation|arrest\w*)\b",
    re.I,
)


class Check(Strict):
    name: str = Field(max_length=80)
    weight: float = Field(default=1, gt=0, le=10)
    speaks_for: list[Rule] = Field(default=[], alias="for")
    speaks_against: list[Rule] = Field(default=[], alias="against")
    good: str = ""
    bad: str = ""

    @property
    def fields(self) -> list[str]:
        return rules.names_in([*self.speaks_for, *self.speaks_against])


class Policy(Strict):
    consider_buying_from: float = Field(ge=-100, le=100)
    avoid_below: float = Field(ge=-100, le=100)
    checks: list[Check] = Field(min_length=1, max_length=40)


Check.model_rebuild()


def load(path: pathlib.Path, known: set[str]) -> Policy:
    try:
        policy = Policy(**yaml.safe_load(path.read_text(encoding="utf-8")))
        for c in policy.checks:
            if not c.fields:
                raise rules.RuleError(f"the check “{c.name}” has no criteria")
            rules.check([*c.speaks_for, *c.speaks_against], known)
    except FileNotFoundError:
        raise rules.RuleError(f"{path} is missing, so there are no suggestions") from None
    except (yaml.YAMLError, TypeError) as exc:
        raise rules.RuleError(f"{path.name} cannot be read: {exc}") from None
    except ValidationError as exc:
        first = exc.errors()[0]
        raise rules.RuleError(f"{path.name}, {'.'.join(map(str, first['loc']))}: {first['msg']}") from None
    if policy.avoid_below >= policy.consider_buying_from:
        raise rules.RuleError(f"{path.name}: avoid_below must be lower than consider_buying_from")
    return policy


def votes(checks: list[Check], f: pd.DataFrame) -> pd.DataFrame:
    """One column per check: 1 for, -1 against, 0 neither, empty if a figure is missing."""
    result = {}
    for i, c in enumerate(checks):
        good = rules.match_all(c.speaks_for, f) if c.speaks_for else pd.Series(False, index=f.index)
        bad = rules.match_all(c.speaks_against, f) if c.speaks_against else pd.Series(False, index=f.index)
        vote = pd.Series(np.where(bad, -1.0, np.where(good, 1.0, 0.0)), index=f.index)
        result[i] = vote.where(f[c.fields].notna().all(axis=1))
    return pd.DataFrame(result, index=f.index)


def score(checks: list[Check], v: pd.DataFrame) -> pd.Series:
    """The weighted balance from -100 to 100, or empty if nothing is known."""
    weight = np.array([c.weight for c in checks])
    # A check that can only speak against, and does not, is left out: silence is neither praise nor blame.
    counts = v.notna() & ((v != 0) | np.array([bool(c.speaks_for) for c in checks]))
    most = counts.to_numpy() @ weight
    balance = v.fillna(0).to_numpy() @ weight
    return pd.Series(np.where(most > 0, balance / np.where(most > 0, most, 1) * 100, np.nan), index=v.index)


Label = Literal["Consider buying", "Wait", "Avoid", "Keep", "Look closer", "Consider selling"]


def label(points: float, p: Policy, *, held: bool, flagged: bool) -> Label:
    if held:
        if points < p.avoid_below:
            return "Consider selling"
        return "Look closer" if flagged or points < 0 else "Keep"
    if points < p.avoid_below:
        return "Avoid"
    return "Consider buying" if points >= p.consider_buying_from and not flagged else "Wait"


def stop_distance(atr_pct: float) -> float | None:
    """A distance for a stop-loss: three average daily ranges, so that normal swings do not trigger it."""
    return None if pd.isna(atr_pct) else round(min(max(3 * float(atr_pct), 5.0), 20.0), 1)


def suggest(
    p: Policy, f: pd.DataFrame, holdings: list[dict[str, Any]], news: list[dict[str, Any]],
    sectors: dict[Any, str] | None = None,
) -> list[dict[str, Any]]:  # fmt: skip
    """`sectors` has the sector of every stock, also of holdings that are not judged this time."""
    v = votes(p.checks, f)
    points = score(p.checks, v)
    held = {h["symbol"]: h for h in holdings}
    all_value = sum(h["quantity"] * h["last_price"] for h in holdings)
    of = sectors or {}
    by_sector: dict[str, float] = {}
    for x in holdings:
        if name := of.get(x["symbol"]):
            by_sector[name] = (
                by_sector.get(name, 0) + x["quantity"] * x["last_price"] / (all_value or 1) * 100
            )
    out = []
    for symbol in f.index:
        row, vote = f.loc[symbol], v.loc[symbol]
        if pd.isna(points[symbol]):
            continue
        good = [c.good for i, c in enumerate(p.checks) if vote[i] == 1 and c.good]
        bad = [c.bad for i, c in enumerate(p.checks) if vote[i] == -1 and c.bad]
        mine = [n for n in news if n["symbol"] == symbol]
        for n in mine:
            n["flag"] = bool(SERIOUS.search(n["title"]) or n.get("serious"))
        mine.sort(
            key=lambda n: (not n["flag"], n.get("kind") == "routine notice")
        )  # what matters comes first
        serious = [n["title"] for n in mine if n["flag"]]
        private = []  # what only the owner may read, so it is never sent to a language model
        if serious:
            bad.append(f"Read this headline first: {serious[0]}")
        share: float | None = None
        h = held.get(symbol)
        if h and all_value > 0:
            share = h["quantity"] * h["last_price"] / all_value * 100
            if share > LARGE_SHARE_PCT:
                private.append(f"It makes up {share:.0f}% of your holdings already")
        if (part := by_sector.get(of.get(symbol, ""), 0)) > LARGE_SECTOR_PCT:
            private.append(f"{of[symbol]} makes up {part:.0f}% of your holdings already")
        bad += private
        used = dict.fromkeys(name for c in p.checks for name in c.fields)
        price = row["live_price"] if pd.notna(row.get("live_price")) else row["close"]
        out.append({
            "symbol": symbol, "name": str(row["name"]), "sector": str(row.get("sector", "")),
            "size": str(row.get("size", "")), "price": round(float(price), 2),
            "live": bool(pd.notna(row.get("live_price"))),
            "suggestion": label(float(points[symbol]), p, held=h is not None, flagged=bool(serious)),
            "score": round(float(points[symbol])), "for": good, "against": bad,
            "private": private, "figures": {k: round(float(row[k]), 2) for k in used if pd.notna(row[k])},
            "not_known": [c.name for i, c in enumerate(p.checks) if pd.isna(vote[i])],
            "accounts": bool(row[[a for a in ACCOUNT_FIELDS if a in f.columns]].notna().any()),
            "stop_pct": stop_distance(row["atr_pct"]), "news": mine,
            "held": None if h is None else {
                "quantity": h["quantity"], "average_price": h["average_price"], "share_pct": round(share or 0, 1),
                "gain_pct": round((float(price) / h["average_price"] - 1) * 100, 1) if h["average_price"] else None,
            },
        })  # fmt: skip
    return sorted(out, key=lambda x: (-x["score"], x["symbol"]))


def as_strategy(p: Policy) -> Strategy:
    """The price checks as a strategy, so that the backtest can say whether they ever helped."""
    checks = [c for c in p.checks if not TODAY_FIELDS.keys() & set(c.fields)]
    if not checks:
        raise rules.RuleError("there is no check on prices alone, so nothing can be tested on the past")

    def screen(f: pd.DataFrame, _: Params) -> pd.Series:
        return score(checks, votes(checks, f)) >= p.consider_buying_from

    return Strategy(
        id="advice", name="Price rules behind “Consider buying”", idea="", risk="", params=Params,
        rank_by="mom_12_1", descending=True, evidence=("close",), screen=screen, keywords=(), version="",
    )  # fmt: skip


def remarks(rows: list[dict[str, Any]]) -> list[str]:
    notes = [
        "These suggestions follow fixed rules. They do not know your income, debts, goals or other savings, "
        "and nobody registered with SEBI has checked them. The decision is yours."
    ]
    if rows and not any(r["accounts"] for r in rows):
        notes.append("No company accounts are imported, so only prices were judged.")
    return notes
