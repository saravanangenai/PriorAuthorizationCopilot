"""Username/password login for AUTH_MODE=jwt (the e2-micro VM deployment).

- Users live in a small JSON file (USERS_FILE, default <LOCAL_DATA_DIR>/users.json)
  with argon2id password hashes and app roles. Manage them on the server:

      python -m app.login add nurse1 --roles PA.Nurse        # prompts for the password
      python -m app.login roles nurse1 --roles PA.Nurse,PA.Intake
      python -m app.login remove nurse1
      python -m app.login list

- A successful login sets a signed session token (HS256 JWT) in an HttpOnly,
  Secure, SameSite=Strict cookie, so browser JavaScript never sees it (same BFF
  idea as App Service auth on Azure). Roles are re-read from the users file on
  every request, so removing a user or a role takes effect immediately.
- Failed logins are rate-limited per client IP and username.
"""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# OWASP minimum for argon2id (19 MiB, 2 iterations, 1 lane): safe and light enough for 1 GB.
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))  # equal work when the user doesn't exist
COOKIE = "pa_session"
ALGORITHM = "HS256"
MIN_PASSWORD = 12
VALID_ROLES = ("PA.Intake", "PA.Nurse", "PA.Admin")


@dataclass(frozen=True)
class Account:
    username: str
    name: str
    roles: frozenset[str]


class UserStore:
    """JSON file of users, re-read when it changes (so CLI edits apply without a restart)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mtime = -1.0
        self._users: dict[str, dict] = {}

    def _load(self) -> dict[str, dict]:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                self._users, self._mtime = {}, -1.0
                return self._users
            if mtime != self._mtime:
                self._users = json.loads(self.path.read_text()).get("users", {})
                self._mtime = mtime
            return self._users

    def get(self, username: str) -> Account | None:
        u = self._load().get(username)
        return Account(username, u.get("name") or username, frozenset(u.get("roles", []))) if u else None

    def verify(self, username: str, password: str) -> Account | None:
        u = self._load().get(username)
        try:
            _hasher.verify(u["hash"] if u else _DUMMY_HASH, password)
        except (VerificationError, InvalidHashError):
            return None
        return self.get(username) if u else None

    # --- admin (CLI) ---
    def _save(self, users: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"users": users}, indent=2))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def upsert(self, username: str, password: str | None, roles: list[str], name: str | None) -> None:
        users = dict(self._load())
        entry = dict(users.get(username, {}))
        if password is not None:
            entry["hash"] = _hasher.hash(password)
        entry["roles"] = sorted(set(roles))
        entry["name"] = name or entry.get("name") or username
        users[username] = entry
        self._save(users)

    def remove(self, username: str) -> bool:
        users = dict(self._load())
        found = users.pop(username, None) is not None
        self._save(users)
        return found

    def all(self) -> list[Account]:
        return [a for u in sorted(self._load()) if (a := self.get(u))]


def issue_token(account: Account, secret: str, ttl_minutes: int) -> str:
    now = datetime.now(UTC)
    claims = {"sub": account.username, "iat": now, "exp": now + timedelta(minutes=ttl_minutes), "jti": secrets.token_hex(8)}
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def read_token(token: str, secret: str) -> str | None:
    """Returns the username, or None if the token is missing, forged or expired."""
    try:
        return jwt.decode(token, secret, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})["sub"]
    except jwt.PyJWTError:
        return None


class LoginLimiter:
    """At most `limit` failed attempts per (ip, username) in `window` seconds."""

    def __init__(self, limit: int = 5, window: float = 300) -> None:
        self.limit, self.window = limit, window
        self._fails: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, ip: str, username: str) -> bool:
        with self._lock:
            q = self._fails.get((ip, username.lower()))
            if not q:
                return False
            while q and q[0] < time.monotonic() - self.window:
                q.popleft()
            return len(q) >= self.limit

    def failed(self, ip: str, username: str) -> None:
        with self._lock:
            self._fails.setdefault((ip, username.lower()), deque()).append(time.monotonic())

    def succeeded(self, ip: str, username: str) -> None:
        with self._lock:
            self._fails.pop((ip, username.lower()), None)


# ------------------------------------------------------------------------- CLI ----
def _roles(value: str) -> list[str]:
    roles = [r.strip() for r in value.split(",") if r.strip()]
    bad = [r for r in roles if r not in VALID_ROLES]
    if bad or not roles:
        raise argparse.ArgumentTypeError(f"roles must be from {', '.join(VALID_ROLES)}")
    return roles


def _ask_password() -> str:
    while True:
        p1 = getpass.getpass(f"Password (min {MIN_PASSWORD} characters): ")
        if len(p1) < MIN_PASSWORD:
            print("Too short.")
            continue
        if getpass.getpass("Repeat: ") == p1:
            return p1
        print("Passwords don't match.")


def main(argv: list[str] | None = None) -> int:
    from app.config import Settings

    settings = Settings()
    parser = argparse.ArgumentParser(prog="python -m app.login", description="Manage PA POC users (AUTH_MODE=jwt)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="add a user or reset a password")
    a.add_argument("username")
    a.add_argument("--roles", type=_roles, required=True, help="comma list: PA.Intake,PA.Nurse,PA.Admin")
    a.add_argument("--name")
    r = sub.add_parser("roles", help="change a user's roles")
    r.add_argument("username")
    r.add_argument("--roles", type=_roles, required=True)
    d = sub.add_parser("remove", help="delete a user")
    d.add_argument("username")
    sub.add_parser("list", help="list users")
    args = parser.parse_args(argv)

    store = UserStore(settings.resolved_users_file)
    if args.cmd == "add":
        store.upsert(args.username, _ask_password(), args.roles, args.name)
        print(f"Saved {args.username} ({', '.join(args.roles)}) in {store.path}")
    elif args.cmd == "roles":
        if not store.get(args.username):
            print("No such user.", file=sys.stderr)
            return 1
        store.upsert(args.username, None, args.roles, None)
        print(f"{args.username}: {', '.join(args.roles)}")
    elif args.cmd == "remove":
        print("Removed." if store.remove(args.username) else "No such user.")
    else:
        for acc in store.all():
            print(f"{acc.username:20s} {', '.join(sorted(acc.roles))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
