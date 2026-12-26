"""Who may do what. One table, used by the gateway for every route."""

from enum import StrEnum


class Permission(StrEnum):
    SCREENS_RUN = "screens:run"
    BACKTESTS_RUN = "backtests:run"
    RESEARCH_ASK = "research:ask"
    RESEARCH_READ_ALL = "research:read-all"
    STRATEGIES_WRITE = "strategies:write"
    HOLDINGS_READ = "holdings:read"
    SYSTEM_READ = "system:read"
    ORDERS_PLAN = "orders:plan"
    ADVICE_READ = "advice:read"


_VIEWER = {Permission.SCREENS_RUN}
_ANALYST = _VIEWER | {Permission.BACKTESTS_RUN, Permission.RESEARCH_ASK, Permission.STRATEGIES_WRITE}

ROLES: dict[str, frozenset[Permission]] = {
    "viewer": frozenset(_VIEWER),
    "analyst": frozenset(_ANALYST),
    # Only the owner of the Zerodha account should be an admin. This role sees the holdings, gets
    # suggestions (giving them to other people may need a registration with SEBI) and prepares orders.
    # Placing them needs the order desk and the Kite session on top.
    "admin": frozenset(Permission),
}
