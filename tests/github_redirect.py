"""Points github.com addresses at the stand-in GitHub, and refuses the rest of the internet."""

import os

import httpx2

GITHUB_HOSTS = ("github.com", "api.github.com")


def install() -> None:
    really_send = httpx2.AsyncHTTPTransport.handle_async_request

    async def send(self: httpx2.AsyncHTTPTransport, request: httpx2.Request) -> httpx2.Response:
        if request.url.host in GITHUB_HOSTS:
            stand_in = httpx2.URL(os.environ["TEST_GITHUB"])
            request.url = request.url.copy_with(scheme="http", host=stand_in.host, port=stand_in.port)
        if request.url.host != "127.0.0.1":
            raise AssertionError(f"Tests must not use the internet: {request.url}")
        return await really_send(self, request)

    httpx2.AsyncHTTPTransport.handle_async_request = send  # type: ignore[method-assign]
