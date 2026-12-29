"""Background work: adds what people asked for, checks for new commits, cleans up, and works out meaning."""

import asyncio
import logging
import os
import sys
import time
from asyncio.subprocess import DEVNULL, PIPE, Process

from .helper import CodebaseHelper
from .models import Repo, UserError
from .people import OWNER, People
from .visitor import clean_up

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 5 * 60
STOP_GRACE_SECONDS = 3


async def refresh(helper: CodebaseHelper, people: People, repo: Repo) -> None:
    """Updates a repo if GitHub has a newer commit. If that fails, says so and leaves the old index in use."""
    try:
        found = await people.find(repo.added_by or OWNER, repo.id)
        helper.set_public(repo.id, found is not None and found.token is None)
        if found is None and repo.public_at:
            raise UserError("It is not public any more. To sign in, add it again.")
        if found is None or found.commit == repo.indexed_commit:
            return
        await helper.update(repo.id, found.token)
        logger.info("Updated %s to %s", repo.id, found.commit[:12])
    except Exception as error:
        logger.error(
            "Could not update %s. Still using the index from %s.\n%s", repo.id, repo.indexed_commit[:12], error
        )


async def add_requested(helper: CodebaseHelper, people: People, repo: Repo) -> None:
    try:
        found = await people.find(repo.added_by or OWNER, repo.id)
        if found is None:
            raise UserError("GitHub does not show it to the person who asked for it.")
        await helper.update(repo.id, found.token)
    except UserError as error:
        logger.error("Could not add %s: %s", repo.id, error)
        helper.set_problem(repo.id, str(error))
    except Exception:
        logger.exception("Could not add %s", repo.id)
        helper.set_problem(repo.id, "Something went wrong. The app's own messages say what")


async def work(helper: CodebaseHelper, people: People, woken: asyncio.Event) -> None:
    """Does all background work until it is cancelled. Set `woken` when a repo was requested."""
    next_check = 0.0
    while True:
        woken.clear()  # Before looking for work, so that a call that comes meanwhile is not lost.
        try:
            for repo in helper.list_repos():
                if not repo.indexed_commit and not repo.problem:
                    await add_requested(helper, people, repo)
            if time.time() >= next_check:
                next_check = time.time() + CHECK_EVERY_SECONDS
                await clean_up(helper, people)
                for repo in helper.list_repos():
                    if repo.indexed_commit:
                        await refresh(helper, people, repo)
            # A few pieces at a time, so that nobody waits long for a new repo.
            if await helper.fill_meaning():
                continue
        except Exception:
            logger.exception("Background work failed. It will be tried again")
        try:
            await asyncio.wait_for(woken.wait(), timeout=next_check - time.time())
        except TimeoutError:
            pass  # Time for the next check.


async def run_worker(helper: CodebaseHelper, people: People) -> None:
    """The `work` command. A line on its input wakes it, and it ends when its input closes."""
    os.nice(10)  # Let searches, and the person's other programs, have the processor first.
    woken = asyncio.Event()
    working = asyncio.create_task(work(helper, people, woken))
    calls = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(calls), sys.stdin)
    while await calls.readline():
        woken.set()
    working.cancel()


class Worker:
    """The `work` command in its own process, because working out meaning keeps the processor busy.

    It ends when its input closes, which also happens if this process is killed.
    """

    def __init__(self, process: Process) -> None:
        self._process = process
        self._is_stopping = False
        self._watching = asyncio.create_task(self._watch())

    @classmethod
    async def start(cls) -> "Worker":
        # Its stdout is dropped: ours carries only MCP messages.
        # In a session of its own, Ctrl+C reaches only this process, which then stops the worker properly.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "codebase_helper", "work", stdin=PIPE, stdout=DEVNULL, start_new_session=True
        )
        return cls(process)

    async def _watch(self) -> None:
        code = await self._process.wait()
        if code != 0 and not self._is_stopping:
            logger.error("Background work stopped (code %s). Searches still work, but repos can't be added.", code)

    def wake(self) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(b"\n")

    async def stop(self) -> None:
        self._is_stopping = True
        assert self._process.stdin is not None
        self._process.stdin.close()
        await asyncio.wait([self._watching], timeout=STOP_GRACE_SECONDS)
