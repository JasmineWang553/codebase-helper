"""The app's commands. Run them with: python -m codebase_helper"""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from .citation import show_code
from .embed import LocalEmbedder
from .git import repo_id
from .helper import CodebaseHelper
from .models import SearchMode, UserError
from .people import APP_LINK, OWNER, SIGN_IN_PAGE, Found, People
from .visitor import Visitor, sign_out
from .worker import Worker, refresh, run_worker

USAGE = """Commands:
  add <github-link>              add a repo, or get its newest code if it was added before
  list                           show added repos
  search <owner/name> <words>    find code by what it does
  find <owner/name> <words>      find exact words
  remove <owner/name>            delete the copy of a repo
  mcp                            let an AI app on this computer use the app
  web                            let Claude in the browser, or on another computer, use the app
  key <name>                     make a web key for one person. Any key they had stops working
  cancel <name>                  cancel a person's web key and delete their GitHub sign-in"""

logger = logging.getLogger("codebase_helper")


class App:
    """The commands, on the data in one folder."""

    def __init__(self, data_dir: Path) -> None:
        self.helper = CodebaseHelper(data_dir, LocalEmbedder(data_dir / "models", logger.info), logger.info)
        self.people = People(data_dir)

    async def add(self, link: str) -> None:
        id = repo_id(link)
        found = await self._find_or_sign_in(id)
        result = await self.helper.update(id, found.token)
        self.helper.set_public(id, found.token is None)
        self.helper.set_added_by(id, None)
        await self._finish(id)
        print(
            f"{id} is ready: {result.files} files, {result.changed} new or changed, "
            f"{result.removed} removed, {result.skipped} skipped."
        )

    async def _find_or_sign_in(self, id: str) -> Found:
        """Finds a repo on GitHub, asking the owner to sign in if it isn't public."""
        found = await self.people.find(OWNER, id)
        if found:
            return found
        if not self.people.is_signed_in(OWNER):
            code = await self.people.sign_in(OWNER)
            print(
                f"GitHub shows no public repo at {id}. If it is private, open {SIGN_IN_PAGE} "
                f"and enter the code {code}. Waiting.",
                flush=True,
            )
            while True:
                await asyncio.sleep(6)  # GitHub refuses to be asked more often than every 5 seconds.
                next_code = await self.people.sign_in(OWNER)
                if next_code is None:
                    break
                if next_code != code:
                    raise UserError("The code was not used in time. Run the same command again.")
        found = await self.people.find(OWNER, id)
        if found is None:
            raise UserError(
                f"Your GitHub sign-in can't read {id}. Check the link, or give the app access to the repo at {APP_LINK}"
            )
        return found

    async def _finish(self, id: str) -> None:
        """Works out meaning until a repo is ready, showing progress."""
        os.nice(10)  # Let other programs have the processor first.
        shown = -5
        while (percent := self.helper.percent_ready(id)) < 100:
            if percent >= shown + 5:
                shown = percent
                logger.info("Getting %s ready to search by meaning: %s%%", id, percent)
            if not await self.helper.fill_meaning():
                await asyncio.sleep(0.5)  # Another process is doing it.

    async def list(self) -> None:
        for repo in self.helper.list_repos():
            print(f"{repo.id}  {repo.indexed_commit[:12] or 'being added'}")

    async def search(self, id: str, *words: str) -> None:
        await self._show_results(id, " ".join(words), "meaning")

    async def find(self, id: str, *words: str) -> None:
        await self._show_results(id, " ".join(words), "keyword")

    async def _show_results(self, id: str, words: str, mode: SearchMode) -> None:
        await refresh(self.helper, self.people, self.helper.get_repo(id))
        if mode == "meaning":
            await self._finish(self.helper.get_repo(id).id)
        hits = await self.helper.search(id, words, mode)
        print("\n\n".join(show_code(hit) for hit in hits) or "No matches.")

    async def remove(self, link: str) -> None:
        repo = self.helper.get_repo(link)
        if not self.helper.remove(repo.id):
            raise UserError(f"{repo.id} is being updated. Try again in a minute.")
        print(f"Deleted the copy of {repo.id}.")

    async def key(self, name: str) -> None:
        print(f"Secret web key for {name}, shown only this once:\n\n  {self.people.make_key(name)}\n")

    async def cancel(self, name: str) -> None:
        self.people.cancel_key(name)
        await sign_out(self.helper, self.people, name)
        print(f"{name}'s key no longer works, and their GitHub sign-in is deleted.")

    async def mcp(self) -> None:
        from .tools import create_mcp_server

        # Ctrl+C ends this process at once, although it is waiting for input. The worker then ends by itself.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        worker = await Worker.start()
        try:
            visitor = Visitor(self.helper, self.people, OWNER, worker.wake, is_web=False)
            await create_mcp_server(visitor).run_stdio_async()
        finally:
            await worker.stop()

    async def web(self) -> None:
        from .web import start_web

        if os.environ.get("WEB_KEY"):
            logger.warning("WEB_KEY no longer works, because each person now has their own key. Remove it from .env.")
        if not self.people.has_keys():
            logger.warning('Nobody has a web key yet. To make one, use the command "key <name>".')
        port = os.environ.get("WEB_PORT") or "8321"
        if not port.isdecimal() or int(port) > 65535:
            raise UserError("WEB_PORT must be a port number.")

        def visitor_with(key: str) -> Visitor | None:
            person = self.people.who_has(key)
            return Visitor(self.helper, self.people, person, worker.wake, is_web=True) if person else None

        told_to_stop = stop_signal()
        worker = await Worker.start()
        try:
            web = await start_web(visitor_with, os.environ.get("WEB_HOST") or "127.0.0.1", int(port))
            logger.info("Serving on http://%s:%s/mcp. Press Ctrl+C to stop.", web.host, web.port)
            await told_to_stop.wait()
            await web.stop()
        finally:
            await worker.stop()

    async def work(self) -> None:
        await run_worker(self.helper, self.people)


def stop_signal() -> asyncio.Event:
    """An event that is set by Ctrl+C or "kill". After that, a second one stops the program at once."""
    told_to_stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)

    def stop() -> None:
        told_to_stop.set()
        for each in signals:
            loop.remove_signal_handler(each)

    for each in signals:
        loop.add_signal_handler(each, stop)
    return told_to_stop


# How many words each command needs after its name, and what it does.
COMMANDS: dict[str, tuple[int, Callable[..., Awaitable[None]]]] = {
    "add": (1, App.add),
    "list": (0, App.list),
    "search": (2, App.search),
    "find": (2, App.find),
    "remove": (1, App.remove),
    "mcp": (0, App.mcp),
    "web": (0, App.web),
    "key": (1, App.key),
    "cancel": (1, App.cancel),
    "work": (0, App.work),  # Not in the usage text: only Worker runs this.
}
TAKES_MANY_WORDS = {"search", "find"}


def main() -> int:
    # Messages go to stderr. In MCP mode stdout carries only protocol messages.
    logging.basicConfig(format="%(message)s")
    logger.setLevel(logging.INFO)
    name, *words = sys.argv[1:] or [""]
    needs, command = COMMANDS.get(name, (0, None))
    if command is None or len(words) < needs:
        print(USAGE)
        return 1 if name else 0
    if name in ("add", "search", "find"):
        # Makes "kill" work like Ctrl+C, which gives a running download the chance to stop its git processes.
        signal.signal(signal.SIGTERM, signal.default_int_handler)

    async def run() -> None:
        app = App(Path(__file__).parent.parent / os.environ.get("DATA_DIR", "data"))
        await command(app, *(words if name in TAKES_MANY_WORDS else words[:needs]))

    try:
        asyncio.run(run())
    except UserError as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 1
    except Exception:
        logger.exception("Something went wrong")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
