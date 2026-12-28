"""Creates .env with fresh random secrets. You choose only the password for the web page.

Run it with the project's virtual environment:  python scripts/make_env.py
"""

import getpass
import os
import pathlib
import secrets
import sys

from scout.gateway.security import hash_password

TEMPLATE = """# Created by scripts/make_env.py. Never commit this file.
PORT=8080
LOG_LEVEL=INFO

SCOUT_USER={user}
SCOUT_PASSWORD_HASH={password_hash}
# Set to true only when you serve the page over HTTPS.
COOKIE_SECURE=false

# Language model (guide 18):
#   stub         none, costs nothing
#   claude-plan  your own Claude subscription, through scripts/claude.sh
#   anthropic    the Claude API, billed for each call, needs ANTHROPIC_API_KEY
#   openai       the OpenAI API, billed for each call, needs OPENAI_API_KEY
LLM_PROVIDER=stub
ANTHROPIC_API_KEY=
OPENAI_API_KEY=
# Empty = a small model for questions and headlines, a large one for texts and explanations.
PLANNER_MODEL=
ANALYST_MODEL=
# The most that an API may cost in a day, and the most calls to your subscription in a day.
DAILY_BUDGET_USD=0.50
CLAUDE_CALLS_PER_DAY=150

# Which stocks to load: all = every company on NSE; list = only those in data/universe.csv.
STOCKS=all

# Company accounts for scripts/download.sh, from the free plan of https://indianapi.in (guide 17).
INDIANAPI_KEY=

# Order desk (guide 16). false = practice, nothing is sent. true = confirmed orders are REAL.
DESK_LIVE=false
DESK_MAX_ORDER_INR=25000
DESK_MAX_DAY_INR=100000
DESK_MAX_SELL_ORDER_INR=100000
DESK_MAX_SELL_DAY_INR=200000
DESK_HAS_DDPI=false

"""
RANDOM = (
    "SESSION_SECRET INTERNAL_TOKEN INGEST_KEY REDIS_PASSWORD POSTGRES_PASSWORD "
    "MARKETDATA_DB_PASSWORD SCREENER_DB_PASSWORD AGENTS_DB_PASSWORD GATEWAY_DB_PASSWORD "
    "ORDERS_DB_PASSWORD DESK_KEY BRIDGE_KEY"
).split()


def main() -> None:
    path = pathlib.Path(".env")
    if path.exists():
        sys.exit(".env exists already. The database keeps its old passwords, so edit the file instead.")
    user = input("User name for the web page [admin]: ").strip() or "admin"
    password = getpass.getpass("Password (12 characters or more): ")
    if len(password) < 12:
        sys.exit("The password is too short.")
    if password != getpass.getpass("Repeat the password: "):
        sys.exit("The passwords differ.")
    text = TEMPLATE.format(user=user, password_hash=hash_password(password))
    text += "".join(f"{name}={secrets.token_hex(32)}\n" for name in RANDOM)
    # Create the file readable by you only, before the secrets are in it.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    print("Wrote .env")


if __name__ == "__main__":
    main()
