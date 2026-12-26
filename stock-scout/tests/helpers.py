from functools import lru_cache

import pandas as pd

from scout.common.plugins import Catalogue, PluginHost
from scout.screener.engine import Part, Recipe, run, select


@lru_cache
def catalogue() -> Catalogue:
    """The real plug-ins folder, loaded through the real gate."""
    host = PluginHost("plugins")
    host.refresh()
    return host.current


def cross_section(features: dict[str, pd.DataFrame], back: int = 0) -> pd.DataFrame:
    """One row per stock, as the screener sees it, `back` sessions before the last."""
    f = pd.DataFrame({s: x.iloc[-1 - back] for s, x in features.items()}).T.astype(float)
    f.insert(0, "name", f.index)
    return f


def pick(strategy, frame, *, params=None, extra=(), min_turnover_cr=0.0, **kw):
    """Runs one strategy alone."""
    recipe = Recipe((Part(strategy, params or {}),), tuple(extra))
    return select(recipe, frame, min_turnover_cr=min_turnover_cr, **kw)


def run_one(strategy, frame, req, **kw):
    return run(Recipe((Part(strategy, req.params),), tuple(req.extra_rules)), frame, req, **kw)
