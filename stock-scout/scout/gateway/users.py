"""The people who may sign in. Managed on the command line, so no web page can create an admin.

docker compose exec gateway python -m scout.gateway.users add ravi analyst
docker compose exec gateway python -m scout.gateway.users role ravi viewer
docker compose exec gateway python -m scout.gateway.users password ravi
docker compose exec gateway python -m scout.gateway.users disable ravi
docker compose exec gateway python -m scout.gateway.users list
"""

import argparse
import getpass
import os
import sys
import time
from dataclasses import dataclass

import psycopg

from scout.common.db import Pool
from scout.gateway.permissions import ROLES
from scout.gateway.security import hash_password

CACHE_SECONDS = 30


@dataclass(frozen=True)
class User:
    username: str
    password_hash: str
    role: str


class Users:
    """Looks people up on every request, with a short cache. The session itself carries only the name,
    so a changed role or a disabled account takes effect within 30 seconds, not when the session ends."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool
        self._cache: dict[str, tuple[float, User | None]] = {}

    async def get(self, username: str, *, fresh: bool = False) -> User | None:
        cached = self._cache.get(username)
        if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select username, password_hash, role from users where username = %s and not disabled",
                (username,),
            )
            row = await cur.fetchone()
        user = User(**row) if row else None
        if len(self._cache) > 1000:  # names that do not exist must not fill the memory
            self._cache.clear()
        self._cache[username] = (time.monotonic(), user)
        return user

    async def ensure_first_admin(self, username: str, password_hash: str) -> None:
        """Creates the admin from .env if nobody exists yet. Several replicas may try at once."""
        async with self.pool.connection() as conn:
            await conn.execute(
                """insert into users (username, password_hash, role) select %s, %s, 'admin'
                   where not exists (select 1 from users) on conflict do nothing""",
                (username, password_hash),
            )


def ask_password() -> str:
    password = getpass.getpass("Password (12 characters or more): ")
    if len(password) < 12:
        sys.exit("The password is too short.")
    if password != getpass.getpass("Repeat the password: "):
        sys.exit("The passwords differ.")
    return hash_password(password)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=["add", "role", "password", "disable", "enable", "list"])
    parser.add_argument("username", nargs="?")
    parser.add_argument("role", nargs="?", choices=list(ROLES))
    args = parser.parse_args()
    if args.action != "list" and not args.username:
        parser.error("name the user")
    if args.action in ("add", "role") and not args.role:
        parser.error("name the role: " + ", ".join(ROLES))
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if args.action == "list":
            for name, role, disabled in conn.execute("select username, role, disabled from users order by 1"):
                print(f"{name:<20} {role:<8} {'disabled' if disabled else ''}")
            return
        if args.action == "add":
            try:
                conn.execute(
                    "insert into users (username, password_hash, role) values (%s, %s, %s)",
                    (args.username, ask_password(), args.role),
                )
            except psycopg.errors.UniqueViolation:
                sys.exit("This name exists already.")
            except psycopg.errors.CheckViolation:
                sys.exit("Use 2 to 40 lower-case letters, digits, dots, dashes or underscores.")
            print("done")
            return
        column, value = {
            "role": ("role", args.role),
            "password": ("password_hash", ask_password() if args.action == "password" else None),
            "disable": ("disabled", True),
            "enable": ("disabled", False),
        }[args.action]
        done = conn.execute(f"update users set {column} = %s where username = %s", (value, args.username))  # noqa: S608
        if done.rowcount == 0:
            sys.exit("No such user.")
        left = conn.execute("select count(*) from users where role = 'admin' and not disabled").fetchone()
        if left and left[0] == 0:
            conn.rollback()
            sys.exit("Nothing changed: this is the last admin.")
    print("done")


if __name__ == "__main__":
    main()
