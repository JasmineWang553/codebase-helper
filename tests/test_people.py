"""Several people: their keys, their GitHub sign-ins, private repos, web mode, limits and clean-up."""

import asyncio
import http.client
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from codebase_helper.people import OWNER
from codebase_helper.tools import create_mcp_server
from codebase_helper.visitor import Visitor
from codebase_helper.web import VisitorWith, start_web
from codebase_helper.worker import work

from .shop import REPO, Shop

pytestmark = pytest.mark.anyio


@dataclass
class Reply:
    is_error: bool
    text: str


# Calls one MCP tool: await call("list_repos")
Call = Callable[..., Awaitable[Reply]]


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


class Town:
    """A shop with several people, and a worker in this process."""

    def __init__(self, shop: Shop) -> None:
        self.shop = shop
        self.key = shop.people.make_key("anna")
        self.bob_key = shop.people.make_key("bob")
        self.wrong_keys = ["", self.key[:-1], f"{self.key}x", self.key.upper(), "x" * len(self.key)]
        self.woken = asyncio.Event()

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
    working = asyncio.create_task(work(shop.helper, shop.people, town.woken))
    yield town
    working.cancel()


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
        assert "3: def authenticate" in (await call("read_file", repo=REPO, path="auth.py", startLine=3, endLine=3)).text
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
