"""Several people: their keys, their GitHub sign-ins, private repos, web mode, limits and clean-up."""

import asyncio
import http.client
import io
import json
import logging
import re
import signal
import socket
import stat
import subprocess
import time
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from codebase_helper.people import OWNER
from codebase_helper.tools import create_mcp_server
from codebase_helper.visitor import Visitor, clean_up
from codebase_helper.web import VisitorWith, start_web
from codebase_helper.worker import work

from .conftest import Clock
from .shop import REPO, Shop

pytestmark = pytest.mark.anyio


@dataclass
class Reply:
    is_error: bool
    text: str


# Calls one MCP tool: await call("list_repos")
Call = Callable[..., Coroutine[Any, Any, Reply]]


def caller(client: Client) -> Call:
    async def call(name: str, **args: Any) -> Reply:
        result = await client.call_tool(name, args)
        [content] = result.content
        assert isinstance(content, TextContent)
        return Reply(bool(result.is_error), content.text)

    return call


@dataclass
class HttpReply:
    status: int
    headers: dict[str, str]
    body: str


THREADS = ThreadPoolExecutor(32)
LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})


def call_body(name: str, **args: Any) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})


HOUR = 3600
SECRET = "acme/secret"


class Town:
    """A shop with several people, and a worker in this process."""

    def __init__(self, shop: Shop) -> None:
        self.shop = shop
        self.key = shop.people.make_key("anna")
        self.bob_key = shop.people.make_key("bob")
        self.wrong_keys = ["", self.key[:-1], f"{self.key}x", self.key.upper(), "x" * len(self.key)]
        self.woken = asyncio.Event()
        self.printed = io.StringIO()
        """Everything the app has logged since the first test."""
        self.log = logging.StreamHandler(self.printed)
        shop.make_repo(SECRET, {"plan.py": "secret_plan = 'launch'\n"}, {"anna-gh", "owner-gh"}).commit()

    def visitor(self, person: str) -> Visitor:
        """The owner uses the app on their own computer, and everyone else over the web."""
        return Visitor(self.shop.helper, self.shop.people, person, self.woken.set, is_web=person != OWNER)

    def visitor_with(self, key: str) -> Visitor | None:
        person = self.shop.people.who_has(key)
        return self.visitor(person) if person else None

    async def settle(self) -> None:
        """Waits until the worker has nothing left to do."""
        self.woken.set()
        helper = self.shop.helper
        while any(
            (not repo.indexed_commit and not repo.problem) or helper.percent_ready(repo.id) < 100
            for repo in helper.list_repos()
        ):
            await asyncio.sleep(0.005)

    def tools(self, person: str) -> Call:
        """What an AI app sees, for one person."""

        async def call(name: str, **args: Any) -> Reply:
            async with Client(create_mcp_server(self.visitor(person))) as client:
                return await caller(client)(name, **args)

        return call

    async def sign_in(self, person: str, account: str) -> None:
        """Signs a person in to the stand-in GitHub, the way a person would through Claude."""
        call = self.tools(person)
        assert "enter the code CODE-" in (await call("add_repo", link="acme/unknown")).text
        self.shop.github.approve = account
        assert "can't read acme/unknown" in (await call("add_repo", link="acme/unknown")).text

    @asynccontextmanager
    async def web(self, visitor_with: VisitorWith | None = None) -> AsyncIterator[int]:
        """Runs web mode in this process, on a free port."""
        server = await start_web(visitor_with or self.visitor_with, "127.0.0.1", 0)
        try:
            yield server.port
        finally:
            await server.stop()

    @asynccontextmanager
    async def web_client(self, port: int, key: str | None = None) -> AsyncIterator[Client]:
        headers = {"Authorization": f"Bearer {self.key if key is None else key}"}
        async with httpx2.AsyncClient(headers=headers) as http_client:
            transport = streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http_client)
            async with Client(transport) as client:
                yield client

    async def send(
        self,
        port: int,
        body: str = "",
        method: str = "POST",
        path: str = "/mcp",
        headers: dict[str, str] | None = None,
    ) -> HttpReply:
        """One plain request, with the right key unless `headers` says otherwise."""
        all_headers = {
            "host": f"127.0.0.1:{port}",
            "connection": "close",
            "authorization": f"Bearer {self.key}",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **(headers or {}),
        }

        def request() -> HttpReply:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            try:
                chunked = "transfer-encoding" in all_headers
                try:
                    connection.request(method, path, body.encode(), all_headers, encode_chunked=chunked)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The server may stop reading a body it has refused.
                response = connection.getresponse()
                reply_headers = {name.lower(): value for name, value in response.getheaders()}
                return HttpReply(response.status, reply_headers, response.read().decode())
            finally:
                connection.close()

        return await asyncio.get_running_loop().run_in_executor(THREADS, request)


@pytest.fixture(scope="module")
async def town(shop: Shop) -> AsyncIterator[Town]:
    town = Town(shop)
    logger = logging.getLogger()
    logger.addHandler(town.log)
    working = asyncio.create_task(work(shop.helper, shop.people, town.woken))
    yield town
    working.cancel()
    logger.removeHandler(town.log)


async def test_claude_is_told_to_ask_for_a_repo_link_its_sources_and_say_it_does_not_know(town: Town) -> None:
    async with Client(create_mcp_server(town.visitor(OWNER))) as client:
        instructions = client.instructions or ""
    assert "ask them for its GitHub link" in instructions
    assert "Give the GitHub link" in instructions
    assert 'say "I don\'t know" instead of guessing' in instructions
    call = town.tools(OWNER)
    found = await call("search_code", repo=REPO, query="ResizeImage", mode="keyword")
    assert re.match(
        r"media/resize\.go:1-5\nhttps://github\.com/acme/shop/blob/\w{40}/media/resize\.go#L1-L5\n"
        r"(.*\n)*3: func ResizeImage",
        found.text,
    )
    nothing = await call("search_code", repo=REPO, query="nothing_like_this", mode="keyword")
    assert re.search("No matches.*tell the person you don't know", nothing.text)
    read = await call("read_file", repo=REPO, path="auth.py", startLine=3, endLine=3)
    assert "auth.py#L3-L3\n3: def authenticate" in read.text


@pytest.mark.parametrize("person", [OWNER, "anna"])
async def test_with_an_empty_index_an_app_adds_a_public_repo_and_searches_it(
    town: Town, person: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = town.shop.helper
    id = f"tiny/{person}"
    town.shop.make_repo(id, {"a.py": "tiny_function = signin\n"}).commit()
    call = town.tools(person)
    none = await call("search_code", repo=id, query="tiny_function", mode="keyword")
    assert none.is_error and "Add it with add_repo" in none.text

    async def no_meaning() -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(helper, "fill_meaning", no_meaning)
        assert (await call("add_repo", link=f"https://github.com/{id}")).text.startswith("Adding")
        while not helper.get_repo(id).indexed_commit:
            await asyncio.sleep(0.005)
        assert "1: tiny_function" in (await call("search_code", repo=id, query="tiny_function", mode="keyword")).text
        early = (await call("search_code", repo=id, query="login", mode="meaning")).text
        assert re.search("only 0% ready.*Tell the person so", early)
        state = f"{id}: ready to search by keyword. Search by meaning is 0% ready"
        assert state in (await call("list_repos")).text
    await town.settle()
    assert (await call("search_code", repo=id, query="login", mode="meaning")).text.startswith("a.py")
    assert "already added: ready" in (await call("add_repo", link=id)).text
    assert "Removed" in (await call("remove_repo", repo=id)).text
    assert helper.find_repo(id) is None


async def test_a_private_repo_needs_the_persons_own_github_sign_in_and_nobody_else_learns_of_it(
    town: Town, clock: Clock
) -> None:
    helper, github = town.shop.helper, town.shop.github
    anna, bob, owner = town.tools("anna"), town.tools("bob"), town.tools(OWNER)

    async def hidden(call: Call, why: str) -> None:
        assert "secret" not in (await call("list_repos")).text, why
        for tool, args in [
            ("search_code", {"query": "secret_plan", "mode": "keyword"}),
            ("read_file", {"path": "plan.py"}),
            ("remove_repo", {}),
        ]:
            real, made_up = await call(tool, repo=SECRET, **args), await call(tool, repo="acme/madeup", **args)
            assert real.is_error, why
            assert real.text.replace(SECRET, "acme/madeup") == made_up.text, why

    async def refused(call: Call, why: str) -> None:
        """Adding also says the same for a repo that exists as for one that doesn't."""

        def same(text: str) -> str:
            return re.sub(r"CODE-\d+", "", re.sub(r"acme/\w+", "", text))

        real, made_up = await call("add_repo", link=SECRET), await call("add_repo", link="acme/madeup")
        assert same(real.text) == same(made_up.text), why
        repo = helper.find_repo(SECRET)
        assert repo is None or repo.added_by != "bob", why

    for call in [anna, bob, owner]:
        await refused(call, "nobody is signed in")
    assert helper.find_repo(SECRET) is None

    prompt = (await anna("add_repo", link=SECRET)).text
    assert re.search(
        r"Open https://github\.com/login/device and enter the code CODE-\d+\. "
        r"Only do this if you asked to add a repo just now\.",
        prompt,
    )
    github.approve = "anna-gh"
    assert (await anna("add_repo", link=SECRET)).text.startswith("Adding acme/secret")
    await hidden(bob, "it is still being added")
    await town.settle()
    assert "launch" in (await anna("search_code", repo=SECRET, query="secret_plan", mode="keyword")).text
    assert "acme/secret: ready" in (await anna("list_repos")).text
    await hidden(bob, "bob is not signed in")
    await refused(bob, "bob is not signed in")
    await hidden(owner, "even the owner needs their own sign-in in an AI app")

    await town.sign_in("bob", "bob-gh")
    await hidden(bob, "bob's account can't read it")
    await refused(bob, "bob's account can't read it")

    github.state = "down"
    clock.ahead = 5 * 60 + 1
    await hidden(anna, "GitHub can't say")
    clock.ahead = 0
    github.state = "up"
    assert "secret" in (await anna("list_repos")).text

    # Losing access on GitHub ends it here within 5 minutes.
    readers = github.repos[SECRET].readers
    assert readers is not None
    readers.remove("anna-gh")
    clock.ahead = 5 * 60 + 1
    await hidden(anna, "anna lost access")
    readers.add("anna-gh")


async def test_web_mode_hides_private_repos_that_were_already_in_the_index_and_repos_that_turn_private(
    town: Town, clock: Clock
) -> None:
    helper, github = town.shop.helper, town.shop.github
    # As an older version left them: added by the owner, and never checked.
    town.shop.make_repo("acme/old", {"old.py": "old_secret = 1\n"}, {"owner-gh"}).commit()
    await helper.update("acme/old")
    await town.settle()
    assert helper.get_repo("acme/old").public_at is None
    call = town.tools("bob")
    assert "acme/old" not in (await call("list_repos")).text
    assert (await call("search_code", repo="acme/old", query="old_secret", mode="keyword")).is_error
    assert REPO in (await call("list_repos")).text

    github.repos[REPO].readers = set()
    clock.ahead = 11 * 60
    assert REPO not in (await call("list_repos")).text
    assert (await call("read_file", repo=REPO, path="auth.py")).is_error
    github.repos[REPO].readers = None
    assert REPO in (await call("list_repos")).text
    helper.remove("acme/old")


async def test_sign_ins_are_renewed_never_shown_and_deleted_on_sign_out_or_when_a_key_is_cancelled(
    town: Town, clock: Clock
) -> None:
    helper, github, people = town.shop.helper, town.shop.github, town.shop.people
    people_file = town.shop.data_dir / "people.db"
    assert stat.S_IMODE(people_file.stat().st_mode) == 0o600
    call = town.tools("anna")
    if helper.find_repo(SECRET) is None:
        await call("add_repo", link=SECRET)
    await town.settle()
    before = github.tokens_of("anna-gh")
    assert before
    clock.ahead = 9 * HOUR
    listed = (await call("list_repos")).text
    assert "secret" in listed
    assert not re.search("ghu_|ghr_", listed)
    renewed = github.tokens_of("anna-gh")
    assert renewed != before
    assert not re.search("ghu_|ghr_", town.printed.getvalue())
    clock.ahead = 0

    assert "Signed out" in (await call("sign_out")).text
    assert helper.find_repo(SECRET) is None
    for token in set(renewed) - set(before):
        assert token in github.revoked, "cancelled at GitHub too"
    for token in before + renewed:
        assert token.encode() not in people_file.read_bytes(), "no token stays in the file"

    key = people.make_key("carl")
    await town.sign_in("carl", "carl-gh")
    result = await town.shop.command("cancel", "carl")
    assert result.code == 0, result.stderr
    assert people.who_has(key) is None
    assert not people.is_signed_in("carl")
    cancelled, made = await asyncio.gather(town.shop.command("cancel", "nobody"), town.shop.command("key", "dora"))
    assert cancelled.code == 1
    match = re.search(r"\b[0-9a-f]{64}\b", made.stdout)
    assert match and people.who_has(match[0]) == "dora"
    assert match[0].encode() not in people_file.read_bytes(), "only the key's hash is kept"


async def test_unused_repos_and_sign_ins_are_deleted_for_real_and_the_owners_repos_stay(
    town: Town, clock: Clock
) -> None:
    helper, people, data_dir = town.shop.helper, town.shop.people, town.shop.data_dir
    call = town.tools("anna")
    # Long enough to leave whole empty pages.
    town.shop.make_repo("acme/public", {"p.py": "public_leftover = 1\n" * 3000}).commit()
    await call("add_repo", link="acme/public")
    await town.settle()
    await town.sign_in("anna", "anna-gh")
    await call("add_repo", link=SECRET)
    await town.settle()

    async def kept_after(hours: int) -> list[str]:
        clock.ahead = hours * HOUR
        await clean_up(helper, people)
        return [repo.id for repo in helper.list_repos() if repo.id in ("acme/public", SECRET, REPO)]

    assert await kept_after(23) == ["acme/public", SECRET, REPO]
    assert "launch" in (await call("read_file", repo=SECRET, path="plan.py")).text  # Counts as use.
    assert await kept_after(46) == ["acme/public", SECRET, REPO]
    assert await kept_after(48) == ["acme/public", REPO]
    assert not people.is_signed_in("anna")
    assert not (data_dir / "repos" / f"{SECRET}.git").exists()
    assert await kept_after(31 * 24) == [REPO]
    assert await kept_after(10_000 * 24) == [REPO]
    index_files = list(data_dir.glob("index.db*"))
    assert index_files
    for file in index_files:
        assert not re.search(b"secret_plan|public_leftover", file.read_bytes()), file
    gone = await call("search_code", repo=SECRET, query="x", mode="keyword")
    assert "Add it with add_repo" in gone.text


async def test_a_repo_stays_while_someone_else_uses_it_and_only_the_person_who_added_it_can_remove_it(
    town: Town,
) -> None:
    helper = town.shop.helper
    town.shop.make_repo("acme/both", {"b.py": "both = 1\n"}).commit()
    anna, bob = town.tools("anna"), town.tools("bob")
    await anna("add_repo", link="acme/both")
    await town.settle()
    await bob("search_code", repo="acme/both", query="both", mode="keyword")
    assert "Only the person who added" in (await bob("remove_repo", repo="acme/both")).text
    assert (await anna("remove_repo", repo=REPO)).is_error, "the owner added it"
    await anna("remove_repo", repo="acme/both")
    assert helper.get_repo("acme/both").added_by == "bob"
    await bob("remove_repo", repo="acme/both")
    assert helper.find_repo("acme/both") is None


async def test_adding_is_limited_to_one_at_a_time_20_in_all_and_not_too_big(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = town.shop.helper
    call = town.tools("anna")
    town.shop.make_repo("acme/big", {f"f/{i}.txt": "x\n" for i in range(10_001)}).commit()
    for id in ["acme/one", "acme/two"]:
        town.shop.make_repo(id, {"x.py": "x = 1\n"}).commit()
    await call("add_repo", link="acme/big")
    assert "Another repo is being added" in (await call("add_repo", link="acme/one")).text
    await town.settle()
    too_big = "acme/big: could not be added. acme/big is too big. It has 10001 files"
    assert too_big in (await call("list_repos")).text
    assert "Removed" in (await call("remove_repo", repo="acme/big")).text

    nineteen = [replace(helper.get_repo(REPO), id=f"x/{i}", added_by="bob") for i in range(19)]
    real_list = helper.list_repos
    with monkeypatch.context() as patch:
        patch.setattr(helper, "list_repos", lambda: real_list() + nineteen)
        assert (await call("add_repo", link="acme/one")).text.startswith("Adding")
    await town.settle()
    with monkeypatch.context() as patch:
        patch.setattr(helper, "list_repos", lambda: real_list() + nineteen)
        assert "No more than 20 repos" in (await call("add_repo", link="acme/two")).text


async def test_web_mode_the_right_key_gives_these_tools_and_nothing_else(town: Town) -> None:
    async with town.web() as port, town.web_client(port) as client:
        call = caller(client)
        tools = (await client.list_tools()).tools
        assert [(tool.name, tool.annotations and tool.annotations.read_only_hint) for tool in tools] == [
            ("list_repos", True),
            ("search_code", True),
            ("read_file", True),
            ("add_repo", False),
            ("remove_repo", False),
            ("sign_out", False),
        ]
        assert REPO in (await call("list_repos")).text
        found = await call("search_code", repo=REPO, query="ResizeImage", mode="keyword")
        assert "3: func ResizeImage" in found.text
        assert (await call("search_code", repo=REPO, query="signin", mode="meaning")).text.startswith("auth.py")
        assert (
            "3: def authenticate" in (await call("read_file", repo=REPO, path="auth.py", startLine=3, endLine=3)).text
        )
        for name in ["add", "update", "delete", "work", "key"]:
            assert (await call(name, repo=REPO)).is_error, name


async def test_web_mode_a_missing_wrong_or_url_key_gets_the_same_401_whatever_the_method_or_path(town: Town) -> None:
    key = town.key
    lookups = 0

    def visitor_with(key: str) -> Visitor | None:
        nonlocal lookups
        visitor = town.visitor_with(key)
        lookups += visitor is not None
        return visitor

    body = call_body("list_repos")
    async with town.web(visitor_with) as port:
        none = await town.send(port, body, headers={"authorization": ""})
        assert (none.status, none.body) == (401, "Unauthorized\n")

        async def same(why: str, body: str = body, method: str = "POST", path: str = "/mcp", **headers: str) -> None:
            sent = {name.replace("_", "-"): value for name, value in headers.items()}
            reply = await town.send(port, body, method, path, sent)
            assert reply.status == 401, why
            if method != "HEAD":
                assert reply.body == none.body, why
            assert {**reply.headers, "date": ""} == {**none.headers, "date": ""}, why

        for wrong in town.wrong_keys:
            await same(f'key "{wrong}"', authorization=f"Bearer {wrong}")
        for authorization in [key, f"Basic {key}", f"Bearer {key} x", "Bearer"]:
            await same(authorization, authorization=authorization)
        await same("key in another header", authorization="", x_api_key=key, cookie=f"key={key}")
        for query in ["key", "token", "access_token", "apiKey", "authorization"]:
            await same(query, path=f"/mcp?{query}={key}", authorization="")
        for method in ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"]:
            for path in ["/mcp", "/", "/.well-known/oauth-protected-resource", f"/{key}"]:
                why = f"{method} {path}"
                await same(why, "", method, path, authorization="")
                await same(why, "", method, path, authorization=f"Bearer {town.wrong_keys[2]}")
        # Things that the web server or this app could answer before looking at the key.
        await same("host", authorization="", host="evil.example")
        await same("origin", authorization="", origin="https://evil.example")
        await same("expect", authorization="", expect="100-continue")
        await same("expect", authorization="", expect="other")
        await same("upgrade", authorization="", upgrade="websocket", connection="Upgrade")
        await same("large body", "x" * 65 * 1024, authorization="")
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT /mcp HTTP/1.1\r\nHost: localhost\r\n\r\n")
        writer.write_eof()
        assert b" 200 " not in await reader.read()
        writer.close()

        assert lookups == 0
        with pytest.raises(Exception):  # noqa: B017
            async with town.web_client(port, town.wrong_keys[2]):
                pass
        assert lookups == 0
        assert (await town.send(port, body)).status == 200
        assert lookups == 1


async def test_web_mode_only_the_mcp_address_and_known_hosts_are_served_and_the_key_never_works_from_the_url(
    town: Town,
) -> None:
    async with town.web() as port:

        async def status(method: str = "POST", path: str = "/mcp", **headers: str) -> int:
            return (await town.send(port, LIST, method, path, headers)).status

        assert await status() == 200
        assert await status(path=f"/mcp?key={town.key}") == 404
        assert await status(path="/") == 404
        assert await status(method="GET") == 405
        assert await status(method="DELETE") == 405
        for host in ["my-pc.tail1234.ts.net", "my-pc.tail1234.ts.net:443", "localhost:8321", "[::1]:8321"]:
            assert await status(host=host) == 200, host
        for host in [
            "evil.example",
            "ts.net.evil.example",
            "evil.example/x.y.ts.net",
            "127.0.0.1.evil.example",
        ]:
            assert await status(host=host) == 403, host
        assert await status(origin="https://claude.ai") == 200
        for origin in ["https://evil.example", "null", "http://claude.ai", "https://claude.ai.evil.example"]:
            assert await status(origin=origin) == 403, origin


async def test_web_mode_large_broken_and_grouped_requests_are_refused(town: Town) -> None:
    large = call_body("search_code", repo=REPO, query="x" * 65 * 1024, mode="keyword")
    async with town.web() as port:
        assert (await town.send(port, large)).status == 413
        assert (await town.send(port, large, headers={"transfer-encoding": "chunked"})).status == 413
        for body in ["", "{", "[]", f"[{LIST},{LIST}]", "null", "{}"]:
            assert (await town.send(port, body)).status == 400, body
        assert (await town.send(port, LIST)).status == 200


async def test_web_mode_reads_outside_the_repo_are_refused_and_errors_do_not_name_local_folders(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(town.shop.root)
    async with town.web() as port, town.web_client(port) as client:
        call = caller(client)
        for path in ["../outside.txt", "billing/../../outside.txt", "/etc/passwd", "link.txt", ".env"]:
            reply = await call("read_file", repo=REPO, path=path)
            assert reply.is_error and "not an indexed file" in reply.text
            assert root not in reply.text and "outside_secret" not in reply.text
        assert "not a GitHub repo link" in (await call("read_file", repo="../acme/shop", path="auth.py")).text

        def broken(link: str) -> None:
            raise OSError(f"cannot open {root}/index.db")

        monkeypatch.setattr(town.shop.helper, "find_repo", broken)
        reply = await call("read_file", repo=REPO, path="x")
        assert "Something went wrong" in reply.text
        assert root not in reply.text and not re.search(r"\.py|Traceback|OSError", reply.text)


async def test_web_mode_two_people_work_at_once_and_too_many_requests_at_once_are_turned_away(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = 0
    gate = asyncio.Event()
    real_search = town.shop.helper.search

    async def slow_search(*args: Any) -> Any:
        nonlocal waiting
        waiting += 1
        await gate.wait()
        return await real_search(*args)

    monkeypatch.setattr(town.shop.helper, "search", slow_search)

    def search(query: str) -> dict[str, str]:
        return {"repo": REPO, "query": query, "mode": "keyword"}

    async with asyncio.timeout(10), town.web() as port:
        async with town.web_client(port) as one, town.web_client(port, town.bob_key) as two:
            first = asyncio.create_task(caller(one)("search_code", **search("ResizeImage")))
            second = asyncio.create_task(caller(two)("search_code", **search("loyalty_tier")))
            body = call_body("search_code", **search("invoiceTotal"))
            others = [asyncio.create_task(town.send(port, body)) for _ in range(14)]
            while waiting < 16:
                await asyncio.sleep(0.005)
            assert (await town.send(port, LIST)).status == 503
            gate.set()
            assert "resize.go" in (await first).text
            assert "schema.sql" not in (await first).text
            assert "schema.sql" in (await second).text
            for reply in await asyncio.gather(*others):
                assert reply.status == 200
            assert (await town.send(port, LIST)).status == 200


def other_addresses() -> list[str]:
    """This computer's addresses on its networks, which web mode must not listen on."""
    found = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    return ["127.0.0.2", *(address for address in found if ":" not in address)]


async def test_web_mode_answers_small_requests_without_delay(town: Town) -> None:
    """Without TCP_NODELAY, a short answer waits about 40 ms for the other side to confirm its first part."""
    async with town.web() as port, town.web_client(port) as client:
        times = []
        for _ in range(10):
            start = time.perf_counter()
            await caller(client)("list_repos")
            times.append(time.perf_counter() - start)
    assert sorted(times)[5] < 0.035


async def test_web_mode_hangs_up_on_connections_that_send_no_full_request(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("codebase_helper.web.FIRST_REQUEST_TIMEOUT_SECONDS", 0.2)
    async with asyncio.timeout(5), town.web() as port:
        for start in [b"", b"POST /mcp HTTP/1.1\r\nHost: loc"]:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(start)
            assert await reader.read() == b""
            writer.close()


async def test_web_mode_gives_up_on_an_answer_that_takes_too_long(town: Town, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codebase_helper.web.ANSWER_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr("codebase_helper.web.MAX_REQUESTS", 1)
    body = call_body("search_code", repo=REPO, query="ResizeImage", mode="keyword")
    async with asyncio.timeout(5), town.web() as port:
        with monkeypatch.context() as patch:
            patch.setattr(town.shop.helper, "search", lambda *args: asyncio.sleep(60))
            assert (await town.send(port, body)).status == 504
        assert (await town.send(port, body)).status == 200, "the next request gets its turn"


async def test_web_mode_says_when_its_port_is_taken(town: Town) -> None:
    async with town.web() as port:
        result = await town.shop.command("web", WEB_PORT=str(port))
    assert result.code == 1
    assert f"could not use port {port}" in result.stderr
    assert "Traceback" not in result.stderr


async def port_of(program: Process) -> tuple[int, str]:
    """Waits until web mode has started. Returns its port, and what it printed until then."""
    assert program.stderr is not None
    seen = ""
    while not (match := re.search(r":(\d+)/mcp", seen)):
        line = await program.stderr.readline()
        assert line, seen
        seen += line.decode()
    return int(match[1]), seen


@pytest.mark.parametrize("stop_with", ["SIGINT", "SIGTERM"])
async def test_web_mode_refuses_the_old_shared_key_listens_only_on_this_computer_and_stops_cleanly(
    town: Town, stop_with: str
) -> None:
    old_key = "old-shared-key-that-worked-before-the-upgrade"
    folder = str(town.shop.root / f"new-data-{stop_with}")
    if stop_with == "SIGTERM":
        await town.shop.command("key", OWNER, DATA_DIR=folder)
    async with asyncio.timeout(20):
        program = await town.shop.program("web", DATA_DIR=folder, WEB_KEY=old_key)
        try:
            port, printed = await port_of(program)
            for address in other_addresses():
                with pytest.raises(ConnectionRefusedError):
                    socket.create_connection((address, port), timeout=5)
            made = await town.shop.command("key", OWNER, DATA_DIR=folder)
            match = re.search("[0-9a-f]{64}", made.stdout)
            assert match
            assert (await town.send(port, LIST, headers={"authorization": f"Bearer {old_key}"})).status == 401
            async with town.web_client(port, match[0]) as client:
                call = caller(client)
                assert "No repos yet. Ask the person which GitHub repo" in (await call("list_repos")).text
                if stop_with == "SIGINT":
                    # The whole way through real processes: the web server hands the repo to its worker.
                    assert (await call("add_repo", link=REPO)).text.startswith("Adding")
                    while (
                        found := await call("search_code", repo=REPO, query="loyalty_tier", mode="keyword")
                    ).is_error:
                        await asyncio.sleep(0.1)
                    assert "schema.sql" in found.text
                    await call("remove_repo", repo=REPO)
                program.send_signal(getattr(signal, stop_with))
                # This ends only when every process that shares stderr has ended, including the worker.
                stdout, stderr = await program.communicate()
        finally:
            if program.returncode is None:
                program.kill()
        assert program.returncode == 0
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=5)
        printed += stdout.decode() + stderr.decode()
        assert "WEB_KEY no longer works" in printed
        assert ("Nobody has a web key yet" in printed) == (stop_with == "SIGINT")
        assert match[0] not in printed
