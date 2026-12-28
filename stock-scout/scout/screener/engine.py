"""Runs a screen: one strategy or several together, a liquidity floor, extra criteria, then ranking.

With several strategies, each stock gets a FIT from 0 to 100. Every strategy it matches adds points:
half of that strategy's share for matching at all, and up to the other half for being near the top of
the strategy's own ranking. A strategy it does not match adds nothing. So 100 means: first in every
strategy; 50: matched everything but last everywhere, or first in half of them.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from typing import Any

import pandas as pd
from pydantic import ValidationError

from scout.common import rules
from scout.common.contracts import PartResult, Rule, ScreenRequest, ScreenResult, ScreenRow
from scout.common.extra_fields import how_to_fill
from scout_sdk import FIELDS, Params, Strategy

UNKNOWN = "not known"  # stands for an empty sector or size in a choice
TEXTS = ["name", "sector", "size"]  # everything else is a number
MIN_HISTORY = 252  # stocks listed for less than a year lack most of the fields


def frame_from(rows: list[dict[str, Any]], fields: Iterable[str] = FIELDS) -> pd.DataFrame:
    """One row per stock, one column per field. A field without stored values becomes an empty column."""
    names = list(fields)
    f = pd.DataFrame(rows, columns=["symbol", *TEXTS, *names]).set_index("symbol")
    f[TEXTS] = f[TEXTS].astype(object).where(f[TEXTS].notna(), "")
    f[names] = f[names].apply(pd.to_numeric, errors="coerce")
    return f


@dataclass(frozen=True)
class Part:
    strategy: Strategy
    params: dict[str, Any]
    weight: float = 1.0


@dataclass(frozen=True)
class Recipe:
    """Everything that decides which stocks are selected."""

    parts: tuple[Part, ...]
    extra: tuple[Rule, ...] = ()
    need: int = 1  # how many of the parts a stock must match
    sectors: tuple[str, ...] = ()  # only these; empty for all
    sizes: tuple[str, ...] = ()
    per_sector: int | None = None  # the most stocks from one sector
    id: str = ""  # set if the recipe was saved under a name
    name: str = ""

    @property
    def combined(self) -> bool:
        return len(self.parts) > 1

    @property
    def label(self) -> str:
        return self.name or " + ".join(p.strategy.name for p in self.parts)

    @property
    def key(self) -> str:
        return self.id or "+".join(p.strategy.id for p in self.parts)

    @property
    def version(self) -> str:
        return "+".join(p.strategy.version for p in self.parts)


@dataclass(frozen=True)
class Selection:
    matched: (
        pd.DataFrame
    )  # every match, ranked; with several strategies also the columns fit and strategies_matched
    universe: pd.DataFrame  # every stock that was eligible
    masks: pd.DataFrame  # one True/False column per part
    params: list[Params]
    rank_by: str
    descending: bool


def settings(s: Strategy, params: dict[str, Any]) -> Params:
    try:
        return s.params(**params)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise rules.RuleError(
            f"{s.name}, setting {'.'.join(map(str, first['loc']))}: {first['msg']}"
        ) from None


def points(s: Strategy, f: pd.DataFrame, mask: pd.Series) -> pd.Series:
    """1 for the best match of this strategy, 0.5 for the last, 0 for no match. Equal values share a rank."""
    values = f.loc[mask, s.rank_by]
    place = values.rank(ascending=not s.descending, method="average", na_option="bottom")
    share = 1 - (place - 1) / (len(values) - 1) if len(values) > 1 else place * 0 + 1
    return (0.5 + 0.5 * share).reindex(f.index, fill_value=0.0)


def fields_used(r: Recipe, rank_by: str | None = None) -> set[str]:
    used = {*rules.names_in(list(r.extra)), *([rank_by] if rank_by else [])}
    return used | {n for p in r.parts for n in (p.strategy.rank_by, *p.strategy.evidence)}


def select(
    r: Recipe,
    f: pd.DataFrame,
    *,
    min_turnover_cr: float,
    rank_by: str | None = None,
    descending: bool | None = None,
) -> Selection:
    ids = [p.strategy.id for p in r.parts]
    if len(set(ids)) != len(ids):
        raise rules.RuleError("the same strategy is listed twice")
    if r.need > len(r.parts):
        raise rules.RuleError(f"{r.need} strategies must match, but only {len(r.parts)} are given")
    params = [settings(p.strategy, p.params) for p in r.parts]
    known, extra = f.columns.drop(TEXTS, errors="ignore"), list(r.extra)
    rules.check(extra, known)
    if rank_by and rank_by not in known:
        raise rules.RuleError(f"unknown field: {rank_by}")
    # A field of today or from a plug-in can be empty for all stocks. Say how to fill it, because "no
    # stock matched" would be misleading.
    used = fields_used(r, rank_by)
    if missing := sorted(used - set(f.columns)):
        raise rules.RuleError(f"unknown field: {', '.join(missing)}")
    if empty := sorted(n for n in used - FIELDS.keys() if f[n].isna().all() and len(f)):
        raise rules.RuleError(f"no values yet for {', '.join(empty)}: {how_to_fill(empty[0])}")
    # Liquidity and history come first, so that percentile-based strategies rank eligible stocks only.
    eligible = f[(f["turnover_cr_20d"] >= min_turnover_cr) & (f["history_sessions"] >= MIN_HISTORY)]
    allowed = rules.match_all(extra, eligible)
    for column, wanted, script in (
        ("sector", r.sectors, "scripts/sync.sh"), ("size", r.sizes, "scripts/download.sh sizes")
    ):  # fmt: skip
        if wanted:
            if column not in f or not f[column].astype(bool).any():
                raise rules.RuleError(f"the {column} of your stocks is not known yet: run {script}")
            allowed &= eligible[column].replace("", UNKNOWN).isin(wanted)
    masks = pd.DataFrame(
        {
            p.strategy.id: p.strategy.screen(eligible, q).fillna(False).astype(bool) & allowed
            for p, q in zip(r.parts, params, strict=True)
        },
        index=eligible.index,
    )
    matched = eligible[masks.sum(axis=1) >= r.need]
    first = r.parts[0].strategy
    if r.combined:
        total = sum(p.weight for p in r.parts)
        fit = pd.Series(0.0, index=eligible.index)
        for p in r.parts:
            fit += points(p.strategy, eligible, masks[p.strategy.id]) * p.weight / total * 100
        matched = matched.assign(
            fit=fit.loc[matched.index], strategies_matched=masks.sum(axis=1).loc[matched.index].astype(float)
        )
    column = rank_by or ("fit" if r.combined else first.rank_by)
    if descending is not None:
        down = descending
    else:  # a field chosen by the user keeps the strategy's direction only if it is the strategy's own field
        down = True if column == "fit" else first.descending
    # The symbol breaks ties, so the same data always gives the same order.
    ranked = matched.sort_index().sort_values(column, ascending=not down, kind="stable", na_position="last")
    return Selection(ranked, eligible, masks, params, column, down)


def spread_out(ranked: pd.DataFrame, per_sector: int | None) -> pd.DataFrame:
    """Keeps the best few of each sector. Stocks whose sector is not known are never left out for it."""
    if per_sector is None or "sector" not in ranked:
        return ranked
    place = ranked.groupby("sector").cumcount()
    return ranked[(place < per_sector) | (ranked["sector"] == "")]


def explain(r: Recipe, sel: Selection) -> list[str]:
    """Why a combination finds little: strategies that contradict each other are easy to miss."""
    notes = []
    for a, b in combinations(r.parts, 2):
        x, y = sel.masks[a.strategy.id], sel.masks[b.strategy.id]
        if x.any() and y.any() and not (x & y).any():
            notes.append(f"No stock matches both “{a.strategy.name}” and “{b.strategy.name}” today.")
    notes += [
        f"“{p.strategy.name}” matches nothing today." for p in r.parts if not sel.masks[p.strategy.id].any()
    ]
    return notes


def run(r: Recipe, f: pd.DataFrame, req: ScreenRequest, *, as_of: date, stale: bool = False) -> ScreenResult:
    sel = select(r, f, min_turnover_cr=req.min_turnover_cr, rank_by=req.rank_by, descending=req.descending)
    if r.combined:  # the ranking field of each strategy; all evidence of all strategies would be too wide
        shown = ["fit", "strategies_matched", "close", *(p.strategy.rank_by for p in r.parts)]
    else:
        shown = list(r.parts[0].strategy.evidence)
    columns = list(dict.fromkeys([*shown, *rules.names_in(list(r.extra)), sel.rank_by, "turnover_cr_20d"]))
    kept = spread_out(sel.matched, r.per_sector)
    notes = explain(r, sel) if r.combined else []
    if left_out := len(sel.matched) - len(kept):
        notes.append(f"{left_out} more matched, but you asked for at most {r.per_sector} from one sector.")
    rows = [
        ScreenRow(
            rank=i,
            symbol=str(symbol),
            name=str(row["name"]),
            sector=str(row.get("sector", "")),
            size=str(row.get("size", "")),
            metrics={c: None if pd.isna(row[c]) else round(float(row[c]), 2) for c in columns},
            matched_by=[p.strategy.id for p in r.parts if sel.masks.at[symbol, p.strategy.id]],
        )
        for i, (symbol, row) in enumerate(kept.head(req.limit).iterrows(), 1)
    ]
    parts = [
        PartResult(
            strategy_id=p.strategy.id,
            name=p.strategy.name,
            version=p.strategy.version,
            risk=p.strategy.risk,
            params=q.model_dump(),
            weight=p.weight,
            matched=int(sel.masks[p.strategy.id].sum()),
        )
        for p, q in zip(r.parts, sel.params, strict=True)
    ]
    return ScreenResult(
        run_id=str(uuid.uuid4()),
        strategy_id=r.key,
        strategy_name=r.label,
        strategy_version=r.version,
        as_of=as_of,
        stale=stale,
        params={} if r.combined else sel.params[0].model_dump(),
        parts=parts,
        need=r.need,
        notes=notes,
        rank_by=sel.rank_by,
        descending=sel.descending,
        universe_size=len(sel.universe),
        matched=len(sel.matched),
        rows=rows,
    )
