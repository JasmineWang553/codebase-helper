"""What one person can do through an AI app, and the clean-up of what nobody uses any more."""

import asyncio
import math
import os
from collections.abc import Callable

from .citation import Snippet
from .git import latest_commit, repo_id
from .helper import CodebaseHelper
from .models import Repo, SearchMode, UserError, now_ms
from .people import APP_LINK, SIGN_IN_PAGE, People

MAX_ADDED_REPOS = 20
HOUR_MS = 3_600_000
# On the web, a repo counts as public only if GitHub said so this recently.
PUBLIC_FOR_MS = 10 * 60_000


def setting(name: str, normal: float) -> float:
    """A number from the environment."""
    try:
        value = float(os.environ.get(name) or normal)
    except ValueError:
        value = math.nan
    if not value > 0:
        raise ValueError(f"{name} must be a number above 0.")
    return value


def unused_since(repo: Repo) -> float:
    """Someone must have used this repo after this time, or it is deleted."""
    if repo.public_at:
        return now_ms() - setting("KEEP_PUBLIC_DAYS", 30) * 24 * HOUR_MS
    return now_ms() - setting("KEEP_PRIVATE_HOURS", 24) * HOUR_MS


class Visitor:
    """Everything here first checks that this person may see the repo.

    A repo they may not see looks the same as one that was never added.
    """

    def __init__(
        self, helper: CodebaseHelper, people: People, person: str, wake_worker: Callable[[], None], is_web: bool
    ) -> None:
        self._helper = helper
        self._people = people
        self._person = person
        self._wake_worker = wake_worker
        self._is_web = is_web

    async def _may_see(self, repo: Repo) -> bool:
        # On the owner's computer the last known answer is enough, so that searches work without internet.
        if repo.public_at is not None and (not self._is_web or repo.public_at > now_ms() - PUBLIC_FOR_MS):
            return True
        return await is_public_now(self._helper, repo.id) or await self._people.can_read(self._person, repo.id)

    async def _find(self, link: str) -> Repo:
        """Finds a repo this person may see, and counts it as used."""
        repo = self._helper.find_repo(link)
        if repo is None or not await self._may_see(repo):
            raise UserError(f'"{link}" has not been added, or this person can\'t read it. Add it with add_repo.')
        self._helper.note_use(repo.id, self._person)
        return repo

    async def _find_ready(self, link: str) -> Repo:
        repo = await self._find(link)
        if not repo.indexed_commit:
            raise UserError(f"{repo.id}: {self._state(repo)}.")
        return repo

    def _state(self, repo: Repo) -> str:
        if repo.indexed_commit:
            percent = self._helper.percent_ready(repo.id)
            return "ready" if percent == 100 else f"ready to search by keyword. Search by meaning is {percent}% ready"
        if repo.problem:
            return f"could not be added. {repo.problem}"
        return "still being downloaded. Try again in a moment"

    async def list_repos(self) -> list[str]:
        repos = self._helper.list_repos()
        visible = await asyncio.gather(*(self._may_see(repo) for repo in repos))
        return [
            f"{repo.id}: {self._state(repo)}" for repo, is_visible in zip(repos, visible, strict=True) if is_visible
        ]

    async def search(self, link: str, query: str, mode: SearchMode, limit: int) -> tuple[list[Snippet], str]:
        """Returns what was found, and a note if the answer may be incomplete."""
        repo = await self._find_ready(link)
        hits = await self._helper.search(repo.id, query, mode, limit)
        percent = self._helper.percent_ready(repo.id)
        note = ""
        if mode == "meaning" and percent < 100:
            note = (
                f"Search by meaning is only {percent}% ready for this repo, so the answer may be missing. "
                "Tell the person so if you don't find it. Keyword search is complete."
            )
        return hits, note

    async def read(self, link: str, path: str, start_line: int, end_line: int | None) -> tuple[Snippet, int]:
        repo = await self._find_ready(link)
        return await self._helper.read_file(repo.id, path, start_line, end_line)

    async def add(self, link: str) -> str:
        """Starts adding a repo and says what happens next. The worker does the slow part."""
        id = repo_id(link)
        found = await self._people.find(self._person, id)
        if found is None:
            return await self._ask_to_sign_in(id)

        known = self._helper.find_repo(id)
        if known and not known.problem:
            self._helper.note_use(id, self._person)
            return f"{id} was already added: {self._state(known)}."
        others = [repo for repo in self._helper.list_repos() if repo.added_by is not None and repo.id != id]
        if any(not repo.indexed_commit and not repo.problem for repo in others):
            raise UserError("Another repo is being added. Try again in a minute.")
        if len(others) >= MAX_ADDED_REPOS:
            raise UserError(f"No more than {MAX_ADDED_REPOS} repos can be added this way. Remove one first.")
        self._helper.request(id, self._person)
        self._helper.set_public(id, found.token is None)
        self._wake_worker()
        return (
            f"Adding {id}. Keyword search is usually ready within a minute. "
            "Search by meaning takes minutes, or hours for a big repo. list_repos shows progress."
        )

    async def _ask_to_sign_in(self, id: str) -> str:
        """Says the same whether or not a private repo exists."""
        code = None if self._people.is_signed_in(self._person) else await self._people.sign_in(self._person)
        if code:
            return (
                f"GitHub shows no public repo at {id}. If it is private, the person must sign in to GitHub. "
                "Tell them exactly this:\n"
                f"Open {SIGN_IN_PAGE} and enter the code {code}. Only do this if you asked to add a repo just now.\n"
                "Once they say it is done, call add_repo again."
            )
        if await self._people.find(self._person, id):
            return await self.add(id)
        return (
            f"This person's GitHub sign-in can't read {id}. The link may be wrong, or the app has no access to that "
            f"repo yet. Its owner can allow it at {APP_LINK}"
        )

    async def remove(self, link: str) -> str:
        """Only the person who added a repo can remove it here."""
        repo = await self._find(link)
        if repo.added_by != self._person:
            raise UserError(f"Only the person who added {repo.id} can remove it.")
        return give_up(self._helper, repo.id, self._person)

    async def sign_out(self) -> str:
        await sign_out(self._helper, self._people, self._person)
        return "Signed out of GitHub."


async def is_public_now(helper: CodebaseHelper, id: str) -> bool:
    try:
        commit = await latest_commit(id)
    except UserError:
        return False  # GitHub gave no answer, so what is known about the repo stays as it is.
    helper.set_public(id, commit is not None)
    return commit is not None


def give_up(helper: CodebaseHelper, id: str, person: str) -> str:
    """Deletes a repo that this person added, unless someone else still uses it. Then they become responsible for it."""
    helper.forget_use(id, person)
    others = helper.users_since(id, unused_since(helper.get_repo(id)))
    if others:
        helper.set_added_by(id, others[0])
    elif not helper.remove(id):
        return f"{id} is being updated. Try again in a minute."
    return f"Removed {id}. If someone else here still uses it, it stays for them."


async def sign_out(helper: CodebaseHelper, people: People, person: str) -> None:
    """Deletes a person's GitHub sign-in and the private repos they added."""
    for repo in helper.list_repos():
        if repo.added_by == person and not repo.public_at:
            give_up(helper, repo.id, person)
    await people.sign_out(person)


async def clean_up(helper: CodebaseHelper, people: People) -> None:
    """Deletes repos and sign-ins that nobody has used for a while. Repos the owner added on this computer stay."""

    def is_unwanted(id: str) -> bool:
        repo = helper.find_repo(id)
        return repo is not None and repo.added_by is not None and not helper.users_since(id, unused_since(repo))

    for repo in helper.list_repos():
        if is_unwanted(repo.id):
            helper.remove(repo.id, lambda id=repo.id: is_unwanted(id))  # type: ignore[misc]
    await people.sign_out_unused(now_ms() - setting("KEEP_PRIVATE_HOURS", 24) * HOUR_MS)
    helper.erase()
