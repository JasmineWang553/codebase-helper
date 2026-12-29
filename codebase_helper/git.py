"""Talks to GitHub with HTTP and Git."""

import asyncio
import base64
import os
import re
import shutil
import signal
from asyncio.subprocess import DEVNULL, PIPE
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx2

from .models import UserError

CHECK_TIMEOUT_SECONDS = 10
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024

REPO_LINK = re.compile(r"(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:\.git)?/?(?:[?#].*)?")
NEWEST_COMMIT = re.compile(rb"001e# service=git-upload-pack\n0000\w{4}([0-9a-f]{40,64}) HEAD\0")


@dataclass(frozen=True)
class TreeFile:
    path: str
    sha: str
    size: int


def repo_id(link: str) -> str:
    """Turns a github.com link or "owner/name" into "owner/name".

    Nothing else is accepted, so it can never lead to another host or a local path.
    """
    match = REPO_LINK.fullmatch(link.strip())
    if match is None or match[2] in (".", ".."):
        raise UserError("That is not a GitHub repo link. Use one like https://github.com/owner/name")
    return f"{match[1]}/{match[2]}".lower()


def repo_url(id: str) -> str:
    return f"https://github.com/{id}"


def web_client() -> httpx2.AsyncClient:
    """An HTTP client for GitHub.

    trust_env=False means that this computer's own settings, such as a proxy, are not used.
    No saved GitHub login may be used either, because the owner's private repos would then look public.
    """
    return httpx2.AsyncClient(trust_env=False, follow_redirects=True, timeout=CHECK_TIMEOUT_SECONDS)


def authorization(token: str) -> str:
    return "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


async def latest_commit(id: str, token: str | None = None) -> str | None:
    """Asks GitHub for the newest commit of the default branch, without downloading anything.

    Returns None if GitHub won't show the repo, which is also its answer for one that doesn't exist.
    Without a token, a commit means the repo is public.
    """
    url = f"{repo_url(id)}.git/info/refs?service=git-upload-pack"
    headers = {"Authorization": authorization(token)} if token else {}
    start = b""
    try:
        async with (
            asyncio.timeout(CHECK_TIMEOUT_SECONDS),
            web_client() as client,
            client.stream("GET", url, headers=headers) as response,
        ):
            status = response.status_code
            if status == 200:
                # The newest commit comes first. The rest can be very long, so it is not read.
                async for part in response.aiter_bytes():
                    start += part
                    if len(start) > 200:
                        break
    except (httpx2.HTTPError, TimeoutError) as error:
        raise UserError("Could not reach GitHub. Check the internet connection, then try again.") from error
    if status in (401, 403, 404):
        return None
    if status != 200:
        raise UserError(f"GitHub is having trouble (error {status}). Try again later.")
    match = NEWEST_COMMIT.match(start)
    if match is None:
        raise UserError("This repo is empty.")
    return match[1].decode()


def git_env(token: str | None = None) -> dict[str, str]:
    """Passes a token through the environment: never in arguments, the address, or Git's settings on disk."""
    # An empty credential helper stops Git from using a GitHub login saved on this computer.
    settings = {"credential.helper": ""}
    if token:
        settings["http.https://github.com/.extraHeader"] = f"Authorization: {authorization(token)}"
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        # Give up on a download that has received nothing for a minute.
        "GIT_HTTP_LOW_SPEED_LIMIT": "1",
        "GIT_HTTP_LOW_SPEED_TIME": "60",
        "GIT_CONFIG_COUNT": str(len(settings)),
    }
    for number, (key, value) in enumerate(settings.items()):
        env[f"GIT_CONFIG_KEY_{number}"] = key
        env[f"GIT_CONFIG_VALUE_{number}"] = value
    return env


async def git(folder: Path, *args: str, stdin: bytes = b"") -> bytes:
    """Runs one Git command on a downloaded repo and returns what it printed."""
    process = await asyncio.create_subprocess_exec(
        "git", "--git-dir", str(folder), *args, env=git_env(), stdin=PIPE, stdout=PIPE, stderr=PIPE
    )
    stdout, stderr = await process.communicate(stdin)
    if process.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed.\n{stderr.decode(errors='replace').strip()}")
    return stdout


async def download(folder: Path, id: str, token: str | None) -> None:
    """Fetches the newest commit. Stops if it is too big, or if this process is told to end."""
    packs = folder / "objects/pack"
    limit = folder_size(packs) + MAX_DOWNLOAD_BYTES
    # Git starts helper processes that outlive it if only git is stopped. In a session of their own, they can
    # all be stopped together.
    process = await asyncio.create_subprocess_exec(
        "git", "--git-dir", str(folder),
        "fetch", "--quiet", "--no-auto-maintenance", "--depth", "1", "--no-tags", f"{repo_url(id)}.git", "HEAD",
        env=git_env(token), stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE, start_new_session=True,
    )  # fmt: skip
    finished = asyncio.create_task(process.communicate())
    try:
        while not finished.done():
            await asyncio.wait([finished], timeout=0.5)
            if folder_size(packs) > limit:
                raise UserError(f"{id} is too big. The limit is {MAX_DOWNLOAD_BYTES // 1024 // 1024} MB.")
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGTERM)
    _, stderr = await finished
    if process.returncode != 0:
        raise RuntimeError(f"Could not download {id}.\n{stderr.decode(errors='replace').strip()}")


def folder_size(folder: Path) -> int:
    total = 0
    for file in folder.iterdir():
        try:
            total += file.stat().st_size
        except FileNotFoundError:
            pass  # Git renames its temporary files.
    return total


async def fetch_latest(folder: Path, id: str, token: str | None = None) -> str:
    """Downloads the newest commit of the default branch and returns its id.

    The clone is bare: files stay inside Git's database and are never written out,
    so a symlink or odd path in a repo has nothing on disk to point at.
    Git can't run two downloads into one copy, so the caller must hold the repo's lock.
    """
    is_new = not folder.exists()
    try:
        if is_new:
            await git(folder, "init", "--quiet", "--bare")
            # Old commits must survive until the index has moved off them.
            await git(folder, "config", "gc.auto", "0")
        (folder / "shallow.lock").unlink(missing_ok=True)  # Left behind if an earlier download was killed.
        await download(folder, id, token)
        return (await git(folder, "rev-parse", "FETCH_HEAD")).decode().strip()
    except BaseException:
        if is_new:
            shutil.rmtree(folder, ignore_errors=True)
        raise


async def list_files(folder: Path, commit: str) -> list[TreeFile]:
    """Regular files only: symlinks (120000) and submodules (160000) are left out."""
    files: list[TreeFile] = []
    listing = await git(folder, "ls-tree", "-r", "-z", "-l", commit)
    for entry in listing.decode(errors="replace").split("\0"):
        details, _, path = entry.partition("\t")
        # A name that isn't valid UTF-8 cannot be told apart from similar ones, so it is left out.
        if details.startswith("100") and "\ufffd" not in path:
            _, _, sha, size = details.split()
            files.append(TreeFile(path, sha, int(size)))
    return files


async def read_blobs(folder: Path, shas: Sequence[str]) -> list[bytes]:
    """Reads many files with one git process. Results are in the same order as `shas`."""
    if not shas:
        return []
    output = await git(folder, "cat-file", "--batch", stdin="".join(f"{sha}\n" for sha in shas).encode())
    blobs: list[bytes] = []
    at = 0
    for sha in shas:
        # Each answer is a line "<sha> blob <size>", then that many bytes, then a line break.
        line_end = output.find(b"\n", at)
        header = output[at:line_end].decode().split(" ")
        if line_end < 0 or header[:2] != [sha, "blob"]:
            raise RuntimeError(f"Git could not read object {sha}")
        start = line_end + 1
        end = start + int(header[2])
        blobs.append(output[start:end])
        at = end + 1
    return blobs
