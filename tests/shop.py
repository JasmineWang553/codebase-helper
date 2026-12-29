"""A small repo on the stand-in GitHub, and the app's parts pointed at it."""

import asyncio
import os
import subprocess
import sys
from asyncio.subprocess import PIPE, Process
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from codebase_helper.embed import LocalEmbedder
from codebase_helper.helper import CodebaseHelper, UpdateResult
from codebase_helper.models import Embedder, SearchMode, Vector
from codebase_helper.people import People

from .github import ServedRepo, StandIn

ROOT = Path(__file__).parent.parent
REPO = "acme/shop"

# A tiny stand-in for the real model: words with the same meaning share a slot.
MEANINGS = [
    ("login", "signin", "authenticate", "password"),
    ("money", "price", "invoice", "total"),
    ("picture", "image", "resize"),
]


class FakeEmbedder:
    # The real model's name, so that programs started by tests accept indexes made here.
    id = LocalEmbedder.id

    def __init__(self) -> None:
        self.count = 0
        """How many texts were embedded."""

    async def embed(self, texts: Sequence[str]) -> list[Vector]:
        self.count += len(texts)
        return [self._vector(text.lower()) for text in texts]

    def _vector(self, text: str) -> Vector:
        slots = [0.01 + sum(word in text for word in words) for words in MEANINGS]
        vector = np.array([*slots, 0.01], dtype=np.float32)
        scaled: Vector = vector / np.linalg.norm(vector)
        return scaled


FILES = {
    "auth.py": "import hashlib\n\ndef authenticate(user, password):\n"
    "    return hashlib.sha256(password).hexdigest() == user.digest\n",
    "billing/Invoice.java": "class Invoice {\n  int invoiceTotal() {\n    return 42;\n  }\n}\n",
    "media/resize.go": "package media\n\nfunc ResizeImage(width int) int {\n\treturn width / 2\n}\n",
    "db/schema.sql": "CREATE TABLE customers (\n  id INTEGER,\n  loyalty_tier TEXT\n);\n",
    "scripts/deploy.sh": "#!/bin/sh\nrsync_release production\n",
    "lib/Mailer.rb": "class Mailer\n  def deliver_newsletter\n    :sent\n  end\nend\n",
    "src/core.rs": "pub fn checksum_block(data: &[u8]) -> u32 {\n    data.len() as u32\n}\n",
    "src/build/plan.ts": "\n".join(
        f'export function step{i}() {{\n  return "marker_{i}_end";\n}}\n' for i in range(40)
    ),
    "docs/guide.md": "# Guide\n\nHow to frobnicate.\n",
    "logo.bin": "binary_blob\0\0",
    "prod.env": "SECRET=do_not_index_me\n",
    "Parser.cs": "class Parser {\n  void ParseHeader() { }\n}\n",
    ".env": "SECRET=do_not_index_me\n",
    "node_modules/x/index.js": "do_not_index_me()\n",
}


class SourceRepo:
    """A repo on the stand-in GitHub, which tests can change."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        settings = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", *settings, *args], cwd=self.folder, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def write(self, path: str, content: str) -> None:
        file = self.folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    def commit(self) -> str:
        """Returns the new commit's id."""
        self.git("add", "-A", "-f")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD")


@dataclass
class Done:
    """What a command printed, and how it ended."""

    code: int
    stdout: str
    stderr: str


class Shop:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.data_dir = root / "data"
        self.github = StandIn()
        self.git_config = root / "gitconfig"
        self.git_config.write_text(f'[url "{self.github.address}/"]\n\tinsteadOf = https://github.com/\n')
        os.environ["TEST_GITHUB"] = self.github.address
        os.environ["GIT_CONFIG_GLOBAL"] = str(self.git_config)
        (root / "outside.txt").write_text("outside_secret\n")
        self.source = self.make_repo(REPO, FILES)
        (self.source.folder / "link.txt").symlink_to(root / "outside.txt")
        self.source.commit()
        self.embedder = FakeEmbedder()
        self.helper, _ = self.open()
        self.people = People(self.data_dir)

    def stop(self) -> None:
        self.helper.close()
        self.people.close()
        self.github.stop()

    def make_repo(self, id: str, files: dict[str, str], readers: set[str] | None = None) -> SourceRepo:
        """Makes a repo on the stand-in. Without readers, it is public."""
        repo = SourceRepo(self.root / "github" / id)
        for path, content in files.items():
            repo.write(path, content)
        self.github.repos[id] = ServedRepo(repo.folder, readers)
        return repo

    def open(self, embedder: Embedder | None = None, folder: Path | None = None) -> tuple[CodebaseHelper, list[str]]:
        """Opens the data folder, as another process would, and records its messages."""
        messages: list[str] = []
        return CodebaseHelper(folder or self.data_dir, embedder or self.embedder, messages.append), messages

    async def update(self, id: str = REPO) -> UpdateResult:
        """Adds or updates a repo, and waits until all of it can be searched."""
        result = await self.helper.update(id)
        await self.fill()
        return result

    async def fill(self) -> None:
        while await self.helper.fill_meaning():
            pass

    async def paths(self, query: str, mode: SearchMode = "keyword") -> list[str]:
        return [hit.citation.path for hit in await self.helper.search(REPO, query, mode)]

    async def program(self, *args: str, **env: str) -> Process:
        """Starts a real command of the app on this data."""
        settings = {
            "DATA_DIR": str(self.data_dir),
            "PYTHONPATH": f"{ROOT / 'tests/startup'}:{ROOT}",
            "WEB_KEY": "",
            "WEB_HOST": "",
            "WEB_PORT": "0",
        }
        return await asyncio.create_subprocess_exec(
            sys.executable, "-m", "codebase_helper", *args,
            env={**os.environ, **settings, **env}, stdin=PIPE, stdout=PIPE, stderr=PIPE,
        )  # fmt: skip

    async def command(self, *args: str, **env: str) -> Done:
        """Runs a command to its end."""
        process = await self.program(*args, **env)
        stdout, stderr = await process.communicate()
        assert process.returncode is not None
        return Done(process.returncode, stdout.decode(), stderr.decode())
