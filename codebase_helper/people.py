"""Who may connect, and each person's own GitHub sign-in."""

import hashlib
import logging
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2

from .git import latest_commit, web_client
from .lock import wait_for_lock
from .models import UserError, now_ms

logger = logging.getLogger(__name__)

# The GitHub App people sign in to. It can only read code. Neither value is secret.
CLIENT_ID = "Iv23liuXA6gn3DcOX221"
APP_LINK = "https://github.com/apps/codebase-helper-jas"
SIGN_IN_PAGE = "https://github.com/login/device"

# The person whose computer this is.
OWNER = "owner"

RECHECK_MS = 5 * 60_000
DEFAULT_TOKEN_SECONDS = 8 * 3600


@dataclass(frozen=True)
class Found:
    """What GitHub shows: the newest commit, and the token needed to see it. No token means the repo is public."""

    commit: str
    token: str | None = None


@dataclass(frozen=True)
class SignIn:
    access_token: str
    refresh_token: str
    expires_at: int

    def is_fresh(self) -> bool:
        return self.expires_at > now_ms() + 60_000


@dataclass(frozen=True)
class WaitingCode:
    """A code that a person was shown but has not entered yet."""

    device_code: str
    user_code: str


@dataclass(frozen=True)
class AccessCheck:
    can_read: bool
    at: int


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def ask_github(path: str, **fields: str) -> dict[str, Any]:
    try:
        async with web_client() as client:
            response = await client.post(
                f"https://github.com/login/{path}",
                headers={"Accept": "application/json"},
                data={"client_id": CLIENT_ID, **fields},
            )
            response.raise_for_status()
            reply: dict[str, Any] = response.json()
            return reply
    except httpx2.HTTPError as error:
        raise UserError("GitHub sign-in could not be reached. Try again later.") from error


class People:
    """One key belongs to one person, and only its hash is kept.

    GitHub's tokens are kept in people.db, which only this computer's user can open. They are never logged or shown.
    """

    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._file = data_dir / "people.db"
        self._waiting: dict[str, WaitingCode] = {}
        self._checked: dict[tuple[str, str], AccessCheck] = {}
        self._db = sqlite3.connect(self._file, timeout=10, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._file.chmod(0o600)
        # secure_delete overwrites what is deleted, so that no token stays behind in the file.
        self._db.executescript("""
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS people (
              name TEXT PRIMARY KEY, key_hash TEXT UNIQUE,
              access_token TEXT, refresh_token TEXT, expires_at INTEGER, last_used INTEGER
            );
        """)

    def close(self) -> None:
        self._db.close()

    # Keys

    def has_keys(self) -> bool:
        return self._db.execute("SELECT 1 FROM people WHERE key_hash IS NOT NULL").fetchone() is not None

    def make_key(self, name: str) -> str:
        """Returns a new key, which can't be shown again. Any key this person had stops working."""
        if not re.fullmatch(r"[a-z0-9-]{1,30}", name):
            raise UserError("A name can have small letters, digits and hyphens, such as anna.")
        key = secrets.token_hex(32)
        self._db.execute(
            """INSERT INTO people (name, key_hash) VALUES (?, ?)
               ON CONFLICT (name) DO UPDATE SET key_hash = excluded.key_hash""",
            (name, hash_key(key)),
        )
        return key

    def cancel_key(self, name: str) -> None:
        if self._db.execute("UPDATE people SET key_hash = NULL WHERE name = ?", (name,)).rowcount == 0:
            raise UserError(f'There is no key for "{name}".')

    def who_has(self, key: str) -> str | None:
        """Looking up the hash of a long random key gives away nothing useful about the key through timing."""
        row = self._db.execute("SELECT name FROM people WHERE key_hash = ?", (hash_key(key),)).fetchone()
        return row["name"] if row else None

    # GitHub sign-ins

    async def sign_in(self, name: str) -> str | None:
        """Returns the code to enter on GitHub's sign-in page, or None once the person has signed in."""
        waiting = self._waiting.get(name)
        if waiting:
            reply = await ask_github(
                "oauth/access_token",
                device_code=waiting.device_code,
                grant_type="urn:ietf:params:oauth:grant-type:device_code",
            )
            if reply.get("error") in ("authorization_pending", "slow_down"):
                return waiting.user_code
            self._waiting.pop(name, None)
            if reply.get("access_token"):
                self._save(name, reply)
                return None
        reply = await ask_github("device/code")
        if not reply.get("device_code") or not reply.get("user_code"):
            raise UserError("GitHub sign-in did not start. Try again later.")
        self._waiting[name] = WaitingCode(reply["device_code"], reply["user_code"])
        return self._waiting[name].user_code

    def _save(self, name: str, reply: dict[str, Any]) -> None:
        self._checked.clear()
        expires_at = now_ms() + reply.get("expires_in", DEFAULT_TOKEN_SECONDS) * 1000
        self._db.execute(
            """INSERT INTO people (name, access_token, refresh_token, expires_at, last_used) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (name) DO UPDATE SET
                 access_token = excluded.access_token, refresh_token = excluded.refresh_token,
                 expires_at = excluded.expires_at, last_used = excluded.last_used""",
            (name, reply["access_token"], reply.get("refresh_token", ""), expires_at, now_ms()),
        )

    def _signed_in(self, name: str) -> SignIn | None:
        row = self._db.execute(
            "SELECT access_token, refresh_token, expires_at FROM people WHERE name = ? AND access_token IS NOT NULL",
            (name,),
        ).fetchone()
        return SignIn(**dict(row)) if row else None

    def is_signed_in(self, name: str) -> bool:
        return self._signed_in(name) is not None

    async def _token(self, name: str) -> str | None:
        """A token that works now, renewed if it is about to end."""
        sign_in = self._signed_in(name)
        if sign_in is None or sign_in.is_fresh():
            return sign_in.access_token if sign_in else None
        # GitHub lets each renewal token be used once, so only one process may renew at a time.
        with closing(await wait_for_lock(self._file.with_name("people.db.lock"))):
            sign_in = self._signed_in(name)  # Another process may have renewed it while this one waited.
            if sign_in is None or sign_in.is_fresh():
                return sign_in.access_token if sign_in else None
            reply = await ask_github(
                "oauth/access_token", grant_type="refresh_token", refresh_token=sign_in.refresh_token
            )
            token: str | None = reply.get("access_token")
            if token:
                self._save(name, reply)
            else:
                self._forget(name)  # The person ended it on GitHub, or it is too old.
            return token

    def _forget(self, name: str) -> None:
        self._checked.clear()
        self._waiting.pop(name, None)
        self._db.execute(
            """UPDATE people SET access_token = NULL, refresh_token = NULL, expires_at = NULL, last_used = NULL
               WHERE name = ?""",
            (name,),
        )
        self._db.execute("DELETE FROM people WHERE key_hash IS NULL AND access_token IS NULL")

    async def sign_out(self, name: str) -> None:
        """Deletes a person's sign-in here, and asks GitHub to cancel it."""
        sign_in = self._signed_in(name)
        self._forget(name)
        if sign_in is None:
            return
        tokens = [token for token in (sign_in.access_token, sign_in.refresh_token) if token]
        try:
            async with web_client() as client:
                response = await client.post(
                    "https://api.github.com/credentials/revoke",
                    headers={"Accept": "application/vnd.github+json"},
                    json={"credentials": tokens},
                )
                response.raise_for_status()
        except httpx2.HTTPError:
            logger.error("GitHub could not be asked to cancel a sign-in. It was deleted here.")

    async def sign_out_unused(self, since: float) -> None:
        rows = self._db.execute(
            "SELECT name FROM people WHERE access_token IS NOT NULL AND last_used < ?", (since,)
        ).fetchall()
        for row in rows:
            await self.sign_out(row["name"])

    # What GitHub shows them

    async def find(self, name: str, id: str) -> Found | None:
        """Finds a repo as anyone could, then as this person. Returns None if neither works."""
        commit = await latest_commit(id)
        if commit:
            return Found(commit)
        token = await self._token(name)
        if token is None:
            return None
        commit = await latest_commit(id, token)
        return Found(commit, token) if commit else None

    async def can_read(self, name: str, id: str) -> bool:
        """Whether this person's own GitHub account can read a private repo.

        Asks GitHub again every 5 minutes, and "can't tell" counts as no.
        """
        if not self.is_signed_in(name):
            return False
        self._db.execute("UPDATE people SET last_used = ? WHERE name = ?", (now_ms(), name))
        known = self._checked.get((name, id))
        if known and known.at > now_ms() - RECHECK_MS:
            return known.can_read
        try:
            token = await self._token(name)
            if token is None:
                return False
            commit = await latest_commit(id, token)
        except UserError:
            return False
        self._checked[name, id] = AccessCheck(commit is not None, now_ms())
        return commit is not None
