"""Serves the MCP tools over HTTP, at the single address /mcp."""

import asyncio
import re
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.protocols.http.h11_impl import H11Protocol

from .models import UserError
from .tools import create_mcp_server
from .visitor import Visitor

MAX_BODY_BYTES = 64 * 1024
MAX_REQUESTS = 16
MAX_CONNECTIONS = 100
FIRST_REQUEST_TIMEOUT_SECONDS = 10
ANSWER_TIMEOUT_SECONDS = 120
# Longer than Tailscale keeps an idle connection (90 seconds), so it never reuses one just as we close it.
KEEP_ALIVE_SECONDS = 120
SHUTDOWN_GRACE_SECONDS = 3

# This computer, or the name Tailscale gives it. Any other name means a web page is posing as this server.
ALLOWED_HOST = re.compile(
    r"(localhost|127\.0\.0\.1|\[::1\]|[a-z0-9-]+\.[a-z0-9-]+\.ts\.net)(:[0-9]{1,5})?", re.IGNORECASE
)
# Only browsers send an Origin. Claude connects from Anthropic's servers.
ALLOWED_ORIGINS = {None, "https://claude.ai", "https://claude.com"}

# Finds who a key belongs to, or None.
VisitorWith = Callable[[str], Visitor | None]


def refuse(status: int, text: str, **headers: str) -> PlainTextResponse:
    """Closing the connection avoids having to read the rest of a request that was turned away."""
    return PlainTextResponse(f"{text}\n", status, {"Connection": "close", **headers})


class DoorCheck:
    """Middleware that lets in only requests with a valid key and a known host. The key says who is asking."""

    def __init__(self, app: ASGIApp, visitor_with: VisitorWith) -> None:
        self._app = app
        self._visitor_with = visitor_with

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        key = re.fullmatch(r"Bearer +(\S+)", request.headers.get("authorization", ""), re.IGNORECASE)
        visitor = self._visitor_with(key[1]) if key else None
        # Before anything else, so that nobody without the key learns more than that there is one.
        if visitor is None:
            return await refuse(401, "Unauthorized", **{"WWW-Authenticate": "Bearer"})(scope, receive, send)
        host_is_known = ALLOWED_HOST.fullmatch(request.headers.get("host", ""))
        if not host_is_known or request.headers.get("origin") not in ALLOWED_ORIGINS:
            return await refuse(403, "Forbidden")(scope, receive, send)
        if request.url.query:  # The address is exactly /mcp, so that nobody puts a key in it.
            return await refuse(404, "Not found")(scope, receive, send)
        request.state.visitor = visitor
        await self._app(scope, receive, send)


class McpEndpoint:
    """Answers MCP requests. Each one is separate, so there are no sessions to steal or use up."""

    def __init__(self) -> None:
        self._active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._active >= MAX_REQUESTS:
            return await refuse(503, "Too many requests at once", **{"Retry-After": "1"})(scope, receive, send)
        server = create_mcp_server(Request(scope).state.visitor)
        # Of the app that this makes, only the part that answers requests is used: DoorCheck does the other checks.
        server.streamable_http_app(
            stateless_http=True,
            json_response=True,
            max_request_body_size=MAX_BODY_BYTES,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        manager = server.session_manager
        self._active += 1
        try:
            async with asyncio.timeout(ANSWER_TIMEOUT_SECONDS), manager.run():
                await manager.handle_request(scope, receive, send)
        except TimeoutError:
            await refuse(504, "Took too long")(scope, receive, send)
        finally:
            self._active -= 1


def create_app(visitor_with: VisitorWith) -> Starlette:
    app = Starlette(
        routes=[Route("/mcp", McpEndpoint(), methods=["POST"])],
        middleware=[Middleware(DoorCheck, visitor_with=visitor_with)],
    )
    app.router.redirect_slashes = False
    return app


class ImpatientProtocol(H11Protocol):
    """Hangs up on a connection that sends no full request soon. Otherwise strangers could use up all connections."""

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        self.loop.call_later(FIRST_REQUEST_TIMEOUT_SECONDS, self._hang_up_if_silent)

    def _hang_up_if_silent(self) -> None:
        if self.cycle is None:
            self.transport.close()


class Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Leaves Ctrl+C to our own code, which also has a worker to stop."""
        yield


class RunningWeb:
    """The web server while it runs. Make one with `start_web`."""

    def __init__(self, server: Server, serving: asyncio.Task[None], host: str, port: int) -> None:
        self._server = server
        self._serving = serving
        self.host = host
        self.port = port

    async def stop(self) -> None:
        """Lets requests that are being answered finish, but not for long."""
        self._server.should_exit = True
        await self._serving


def listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    # Naming TCP makes asyncio send small answers at once. Otherwise each one waits about 40 ms.
    listener = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((host, port))
    except OSError as error:
        listener.close()
        raise UserError(f"The app could not use port {port} on {host}. {error.strerror}.") from error
    return listener


async def start_web(visitor_with: VisitorWith, host: str, port: int) -> RunningWeb:
    """Port 0 means any free port."""
    listener = listen(host, port)
    config = uvicorn.Config(
        create_app(visitor_with),
        http=ImpatientProtocol,
        ws="none",
        lifespan="off",
        log_config=None,
        log_level="error",
        access_log=False,
        server_header=False,
        proxy_headers=False,
        limit_concurrency=MAX_CONNECTIONS,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
        timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS,
    )
    server = Server(config)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    address, actual_port = listener.getsockname()[:2]
    return RunningWeb(server, serving, address, actual_port)
