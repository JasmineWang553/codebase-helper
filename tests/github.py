"""A stand-in for GitHub, so that tests need no internet and no real account. It serves real Git repos over HTTP."""

import base64
import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit


@dataclass
class ServedRepo:
    folder: Path
    readers: set[str] | None = None
    """Accounts that can read it. None means it is public."""
    git_needs_login: bool = False
    """Turns away downloads too."""


class StandIn:
    def __init__(self) -> None:
        self.repos: dict[str, ServedRepo] = {}
        self.tokens: dict[str, str] = {}
        """GitHub account of each live token."""
        self.revoked: list[str] = []
        self.state: Literal["up", "down", "silent"] = "up"
        """ "up" answers, "down" fails, and "silent" never answers."""
        self.approve: str | None = None
        """Lets the next sign-in finish, as this account."""
        self._codes = 0
        self._stopped = threading.Event()
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                stand_in._answer(self)

            do_POST = do_GET

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.address = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        self._server.shutdown()
        self._server.server_close()

    def tokens_of(self, account: str) -> list[str]:
        return [token for token, owner in self.tokens.items() if owner == account]

    def _answer(self, request: BaseHTTPRequestHandler) -> None:
        if self.state == "silent":
            self._stopped.wait()
            return
        body = request.rfile.read(int(request.headers.get("Content-Length", 0)))
        if self.state == "down":
            return respond(request, 503)
        url = urlsplit(request.path)
        login = request.headers.get("Authorization")
        if url.path == "/credentials/revoke":
            if login:
                return respond(request, 403)
            for token in json.loads(body)["credentials"]:
                self.tokens.pop(token, None)
                self.revoked.append(token)
            return respond(request, 202)
        if url.path.startswith("/login/"):
            fields = {name: values[0] for name, values in parse_qs(body.decode()).items()}
            return respond(request, 200, json.dumps(self._sign_in(url.path, fields)).encode())

        match = re.fullmatch(r"/([^/]+/[^/]+?)\.git(/.*)", url.path.lower())
        repo = self.repos.get(match[1]) if match else None
        token = base64.b64decode((login or "").replace("Basic ", "")).decode().replace("x-access-token:", "")
        # Git does not send the token here, because the token is only for github.com itself.
        # So only the app's own checks are refused.
        is_git = request.headers.get("User-Agent", "").startswith("git/")
        if is_git and repo and repo.git_needs_login and not login:
            return respond(request, 401, headers={"WWW-Authenticate": "Basic"})
        if not match or not repo:
            return respond(request, 401)
        if repo.readers is not None and not is_git and self.tokens.get(token) not in repo.readers:
            return respond(request, 401)
        output = subprocess.run(
            ["git", "-c", "safe.directory=*", "http-backend"],
            input=body,
            capture_output=True,
            env={
                "PATH": os.environ["PATH"],
                "GIT_PROJECT_ROOT": str(repo.folder / ".git"),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": match[2],
                "QUERY_STRING": url.query,
                "REQUEST_METHOD": request.command,
                "CONTENT_TYPE": request.headers.get("Content-Type", ""),
                "HTTP_CONTENT_ENCODING": request.headers.get("Content-Encoding", ""),
            },
        ).stdout
        head, _, content = output.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if line)
        respond(request, int(headers.pop("Status", "200")[:3]), content, headers)

    def _sign_in(self, path: str, fields: dict[str, str]) -> dict[str, Any]:
        self._codes += 1
        if path == "/login/device/code":
            return {"device_code": f"device-{self._codes}", "user_code": f"CODE-{self._codes}", "interval": 5}
        renewing = fields.get("refresh_token")
        account = self.tokens.pop(renewing, None) if renewing else self.approve
        if account is None:
            return {"error": "bad_refresh_token" if renewing else "authorization_pending"}
        self.approve = None
        access, refresh = f"ghu_{account}-{self._codes}", f"ghr_{account}-{self._codes}"
        self.tokens |= {access: account, refresh: account}
        return {"access_token": access, "refresh_token": refresh, "expires_in": 8 * 3600}


def respond(
    request: BaseHTTPRequestHandler, status: int, body: bytes = b"{}", headers: dict[str, str] | None = None
) -> None:
    request.send_response(status)
    for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
        request.send_header(name, value)
    request.send_header("Content-Length", str(len(body)))
    request.end_headers()
    request.wfile.write(body)
