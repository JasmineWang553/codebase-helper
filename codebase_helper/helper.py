"""The index: adds repos, searches them and reads their files."""

import re
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .chunk import CHUNKER_VERSION, chunk_text, decode_text, is_generated, should_index, split_lines, split_sections
from .citation import Citation, Snippet
from .git import fetch_latest, list_files, read_blobs, repo_id, repo_url
from .lock import try_lock, wait_for_lock
from .models import Embedder, Repo, SearchMode, UserError, Vector, now_ms

# Pieces whose meaning is worked out in one go: a few seconds of work.
MEANING_GROUP = 12
MAX_READ_LINES = 400
MAX_FILES = 10_000

# Words that say nothing about which code a question is about.
FILLER = set(
    "a an and any are as at be been before by can could did do does for from get gets had has have how i if in into "
    "is it its me my of on or our should so some something that the their them then there these they this to was we "
    "were what when where which who why will with would you your".split()
)

SCHEMA = """
    PRAGMA journal_mode = WAL;
    PRAGMA secure_delete = ON; -- Overwrites what is deleted, instead of only marking it as free.
    CREATE TABLE IF NOT EXISTS repos (
      id TEXT PRIMARY KEY, url TEXT NOT NULL, indexed_commit TEXT NOT NULL, index_version TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS files (
      repo_id TEXT NOT NULL, path TEXT NOT NULL, sha TEXT NOT NULL, PRIMARY KEY (repo_id, path)
    );
    CREATE TABLE IF NOT EXISTS chunks (
      id INTEGER PRIMARY KEY, repo_id TEXT NOT NULL, path TEXT NOT NULL,
      start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, text TEXT NOT NULL, vector BLOB NOT NULL
    );
    CREATE INDEX IF NOT EXISTS chunks_by_file ON chunks (repo_id, path);
    CREATE INDEX IF NOT EXISTS chunks_without_meaning ON chunks (repo_id) WHERE length(vector) = 0;
    CREATE TABLE IF NOT EXISTS uses (
      repo_id TEXT NOT NULL, person TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (repo_id, person)
    );
    CREATE VIRTUAL TABLE IF NOT EXISTS chunk_words
      USING fts5 (path, text, parts, tokenize = "unicode61 tokenchars '_'");
"""


@dataclass(frozen=True)
class UpdateResult:
    repo: Repo
    changed: int
    removed: int
    files: int
    skipped: int


@dataclass(frozen=True)
class Score:
    """How close one piece is to a question: as a whole, and by its closest section."""

    chunk_id: int
    whole: float
    section: float


def without_filler(question: str) -> str:
    words = [word for word in re.findall(r"\w+", question) if word.lower() not in FILLER]
    return " ".join(words) or question


def split_name(name: str) -> list[str]:
    """Splits getUserName or user_name into its words. HTTPServer becomes HTTP and Server."""
    spaced = ""
    for i, letter in enumerate(name):
        if letter.isupper() and i > 0:
            before, after = name[i - 1], name[i + 1 : i + 2]
            if before.islower() or before.isnumeric() or (before.isupper() and after.islower()):
                spaced += " "
        spaced += letter
    return spaced.replace("_", " ").split()


def name_parts(text: str) -> str:
    """The parts of names like getUserName and user_name, so "user name" finds them."""
    parts: dict[str, None] = {}  # A dict keeps its order, and each part only once.
    for name in re.findall(r"\w+", text):
        words = split_name(name)
        if words != [name]:
            parts.update(dict.fromkeys(word.lower() for word in words))
    return " ".join(parts)


def meaning_texts(path: str, text: str) -> list[str]:
    """The whole piece, then each section, whose meaning can be lost among unrelated neighbours."""
    sections = split_sections(text)
    texts = [text, *sections] if len(sections) > 1 else [text]
    return [f"{path}\n{part}" for part in texts]


class CodebaseHelper:
    """Database calls here are short and block on purpose, so no other request can run in the middle of one."""

    def __init__(
        self, data_dir: Path, embedder: Embedder, on_progress: Callable[[str], None] = lambda message: None
    ) -> None:
        self._data_dir = data_dir
        self._embedder = embedder
        self._on_progress = on_progress
        data_dir.mkdir(parents=True, exist_ok=True)
        # isolation_level=None means that transactions start and end only where this file says so.
        self._db = sqlite3.connect(data_dir / "index.db", timeout=10, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        # Columns that older indexes don't have. Empty means the owner added the repo, so it is never cleaned up.
        with self._write():
            columns = [row["name"] for row in self._db.execute("PRAGMA table_info(repos)")]
            for name, kind in [("added_by", "TEXT"), ("public_at", "INTEGER"), ("problem", "TEXT")]:
                if name not in columns:
                    self._db.execute(f"ALTER TABLE repos ADD COLUMN {name} {kind}")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        """Saves all the changes made inside it, or none of them."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    @contextmanager
    def _snapshot(self) -> Iterator[None]:
        """Reads inside it see one unchanging view of the index, even if another process updates it."""
        self._db.execute("BEGIN")
        try:
            yield
        finally:
            self._db.execute("COMMIT")

    # Repos and who uses them

    def list_repos(self) -> list[Repo]:
        rows = self._db.execute("SELECT id, indexed_commit, added_by, public_at, problem FROM repos ORDER BY id")
        return [Repo(**dict(row)) for row in rows]

    def find_repo(self, link: str) -> Repo | None:
        """Accepts "owner/name" or the repo's link."""
        id = repo_id(link)
        return next((repo for repo in self.list_repos() if repo.id == id), None)

    def get_repo(self, link: str) -> Repo:
        repo = self.find_repo(link)
        if repo is None:
            raise UserError(f'"{link}" has not been added here, or was deleted after a time without use. Add it first.')
        return repo

    def request(self, id: str, person: str) -> None:
        """Notes a repo for the worker to add. It has no commit until then."""
        self._db.execute(
            """INSERT INTO repos (id, url, indexed_commit, index_version, added_by) VALUES (?, ?, '', '', ?)
               ON CONFLICT (id) DO UPDATE SET problem = NULL""",
            (id, repo_url(id), person),
        )
        self.note_use(id, person)

    def set_problem(self, id: str, problem: str) -> None:
        self._db.execute("UPDATE repos SET problem = ? WHERE id = ?", (problem, id))

    def set_public(self, id: str, is_public: bool) -> None:
        """Records what a check without any sign-in found."""
        self._db.execute("UPDATE repos SET public_at = ? WHERE id = ?", (now_ms() if is_public else None, id))

    def set_added_by(self, id: str, person: str | None) -> None:
        """Makes someone responsible for a repo. Nobody (None) means it stays until the owner removes it."""
        self._db.execute("UPDATE repos SET added_by = ? WHERE id = ?", (person, id))

    def note_use(self, id: str, person: str) -> None:
        self._db.execute(
            "INSERT INTO uses VALUES (?, ?, ?) ON CONFLICT (repo_id, person) DO UPDATE SET at = excluded.at",
            (id, person, now_ms()),
        )

    def forget_use(self, id: str, person: str) -> None:
        self._db.execute("DELETE FROM uses WHERE repo_id = ? AND person = ?", (id, person))

    def users_since(self, id: str, since: float) -> list[str]:
        """Who used a repo after a point in time, latest first."""
        rows = self._db.execute("SELECT person FROM uses WHERE repo_id = ? AND at >= ? ORDER BY at DESC", (id, since))
        return [row["person"] for row in rows]

    def remove(self, id: str, still_unwanted: Callable[[], bool] = lambda: True) -> bool:
        """Deletes the download and the index of a repo that is still unwanted once no update of it is running.

        Returns False if one is running.
        """
        lock = try_lock(self._lock_file(id))
        if lock is None:
            return False
        with closing(lock), self._write():
            if still_unwanted():
                shutil.rmtree(self._git_dir(id), ignore_errors=True)
                self._db.execute(
                    "DELETE FROM chunk_words WHERE rowid IN (SELECT id FROM chunks WHERE repo_id = ?)", (id,)
                )
                for table in ("chunks", "files", "uses"):
                    self._db.execute(f"DELETE FROM {table} WHERE repo_id = ?", (id,))
                self._db.execute("DELETE FROM repos WHERE id = ?", (id,))
                # Drops deleted words, which FTS5 keeps for a while.
                self._db.execute("INSERT INTO chunk_words (chunk_words) VALUES ('optimize')")
        self.erase()
        return True

    def erase(self) -> None:
        """Empties the write-ahead log, which can still hold deleted text.

        If another process is reading, the next call does it.
        """
        self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def _git_dir(self, id: str) -> Path:
        return self._data_dir / "repos" / f"{id}.git"

    def _lock_file(self, id: str) -> Path:
        return self._data_dir / "repos" / f"{id}.git.update.lock"

    # Adding and updating

    async def update(self, id: str, token: str | None = None) -> UpdateResult:
        """Downloads a repo and indexes its words. Adds it if it is new. `fill_meaning` does the slow rest."""
        lock = await wait_for_lock(
            self._lock_file(id), lambda: self._on_progress(f"Waiting for another update of {id}")
        )
        with closing(lock):
            return await self._index(id, token)

    async def _index(self, id: str, token: str | None) -> UpdateResult:
        """The caller holds the repo's lock, so nothing else changes its download or its files in the index."""
        version = f"{CHUNKER_VERSION}:{self._embedder.id}"
        folder = self._git_dir(id)
        self._on_progress(f"Downloading {id}")
        commit = await fetch_latest(folder, id, token)
        everything = await list_files(folder, commit)
        wanted = [file for file in everything if should_index(file.path, file.size)]
        if len(wanted) > MAX_FILES:
            known_repo = self.find_repo(id)
            if known_repo is None or not known_repo.indexed_commit:
                shutil.rmtree(folder, ignore_errors=True)
            raise UserError(f"{id} is too big. It has {len(wanted)} files to index, and the limit is {MAX_FILES}.")

        old = self._db.execute("SELECT index_version FROM repos WHERE id = ?", (id,)).fetchone()
        same_version = old is not None and old["index_version"] == version
        known: dict[str, str] = {
            row["path"]: row["sha"] for row in self._db.execute("SELECT path, sha FROM files WHERE repo_id = ?", (id,))
        }
        changed = [file for file in wanted if not same_version or known.get(file.path) != file.sha]
        removed = known.keys() - {file.path for file in wanted}
        stale = removed | {file.path for file in changed} if same_version else known.keys()
        blobs = await read_blobs(folder, [file.sha for file in changed])

        with self._write():
            for path in stale:
                self._drop_file(id, path)
            for file, blob in zip(changed, blobs, strict=True):
                self._add_file(id, file.path, file.sha, blob)
            self._db.execute(
                """INSERT INTO repos (id, url, indexed_commit, index_version) VALUES (?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                     indexed_commit = excluded.indexed_commit,
                     index_version = excluded.index_version,
                     problem = NULL""",
                (id, repo_url(id), commit, version),
            )
        return UpdateResult(
            repo=self.get_repo(id),
            changed=len(changed),
            removed=len(removed),
            files=len(wanted),
            skipped=len(everything) - len(wanted),
        )

    def _drop_file(self, id: str, path: str) -> None:
        self._db.execute(
            "DELETE FROM chunk_words WHERE rowid IN (SELECT id FROM chunks WHERE repo_id = ? AND path = ?)", (id, path)
        )
        self._db.execute("DELETE FROM chunks WHERE repo_id = ? AND path = ?", (id, path))
        self._db.execute("DELETE FROM files WHERE repo_id = ? AND path = ?", (id, path))

    def _add_file(self, id: str, path: str, sha: str, blob: bytes) -> None:
        self._db.execute("INSERT INTO files (repo_id, path, sha) VALUES (?, ?, ?)", (id, path, sha))
        text = decode_text(blob)
        if text is None or is_generated(text):
            return
        for piece in chunk_text(text):
            row = self._db.execute(
                "INSERT INTO chunks (repo_id, path, start_line, end_line, text, vector) VALUES (?, ?, ?, ?, ?, x'')",
                (id, path, piece.start_line, piece.end_line, piece.text),
            )
            self._db.execute(
                "INSERT INTO chunk_words (rowid, path, text, parts) VALUES (?, ?, ?, ?)",
                (row.lastrowid, path, piece.text, name_parts(f"{path} {piece.text}")),
            )

    async def fill_meaning(self) -> bool:
        """Works out the meaning of the next few pieces that don't have it yet.

        Returns False if there are none, or if another process is doing it.
        Stopping at any moment loses only those few pieces.
        """
        lock = try_lock(self._data_dir / "meaning.lock")
        if lock is None:
            return False
        with closing(lock):
            pieces = self._db.execute(
                "SELECT id, path, text FROM chunks WHERE length(vector) = 0 LIMIT ?", (MEANING_GROUP,)
            ).fetchall()
            if not pieces:
                return False  # Before the model is loaded, which can mean a long download.
            texts = [meaning_texts(piece["path"], piece["text"]) for piece in pieces]
            vectors = iter(await self._embedder.embed([text for group in texts for text in group]))
            with self._write():
                for piece, group in zip(pieces, texts, strict=True):
                    joined = b"".join(next(vectors).tobytes() for _ in group)
                    # A piece may have been replaced meanwhile, and its number used again, so its text must still match.
                    self._db.execute(
                        "UPDATE chunks SET vector = ? WHERE id = ? AND path = ? AND text = ?",
                        (joined, piece["id"], piece["path"], piece["text"]),
                    )
            return True

    def percent_ready(self, id: str) -> int:
        """How much of a repo can be searched by meaning, from 0 to 100."""
        count = "SELECT count(*) FROM chunks WHERE repo_id = ?"
        total: int = self._db.execute(count, (id,)).fetchone()[0]
        missing: int = self._db.execute(f"{count} AND length(vector) = 0", (id,)).fetchone()[0]
        return 100 if total == 0 else (total - missing) * 100 // total

    # Searching and reading

    async def search(self, id: str, query: str, mode: SearchMode, limit: int = 10) -> list[Snippet]:
        """Finds pieces of code, best first.

        A search by meaning takes turns between three lists, so the best of each always gets in: pieces that share
        words with the query, pieces closest in meaning as a whole, and pieces with the closest section.
        """
        self.get_repo(id)  # Fail before loading the model.
        if not query.strip():
            return []
        if mode == "keyword":
            with self._snapshot():
                return self._by_words(self.get_repo(id), query, limit)
        words = without_filler(query)
        # Until something is ready to be compared by meaning, don't make anyone wait for the model.
        if self.percent_ready(id) == 0:
            with self._snapshot():
                return self._by_words(self.get_repo(id), words, limit)
        [target] = await self._embedder.embed([query])
        with self._snapshot():
            repo = self.get_repo(id)
            lists = [self._by_words(repo, words, limit), *self._by_meaning(repo, target, limit)]
        merged: dict[tuple[str, int], Snippet] = {}
        for rank in range(limit):
            for found in lists:
                if rank < len(found):
                    citation = found[rank].citation
                    merged.setdefault((citation.path, citation.start_line), found[rank])
        return list(merged.values())[:limit]

    def _by_words(self, repo: Repo, query: str, limit: int) -> list[Snippet]:
        words = dict.fromkeys(re.findall(r"\w+", query))
        if not words:
            return []
        # Quoted, so nothing in the query is treated as search syntax.
        match = " OR ".join(f'"{word}"' for word in words)
        rows = self._db.execute(
            """SELECT chunks.path, start_line, end_line, chunks.text, bm25(chunk_words, 2.0, 1.0, 0.5) AS rank
               FROM chunk_words JOIN chunks ON chunks.id = chunk_words.rowid
               WHERE chunk_words MATCH ? AND repo_id = ? ORDER BY rank LIMIT ?""",
            (match, repo.id, limit),
        )
        return [to_snippet(repo, row) for row in rows]

    def _by_meaning(self, repo: Repo, target: Vector, limit: int) -> tuple[list[Snippet], list[Snippet]]:
        """Ranks pieces by their meaning as a whole, and by their closest section."""
        scores: list[Score] = []
        for row in self._db.execute(
            "SELECT id, vector FROM chunks WHERE repo_id = ? AND length(vector) > 0", (repo.id,)
        ):
            # The stored bytes are the vector of the whole piece, then one for each section.
            vectors = np.frombuffer(row["vector"], dtype=np.float32).reshape(-1, len(target))
            whole, *sections = (vectors @ target).tolist()
            scores.append(Score(row["id"], whole, max(sections, default=whole)))
        scores.sort(key=lambda score: score.whole, reverse=True)
        whole_best = scores[:limit]
        scores.sort(key=lambda score: score.section, reverse=True)
        section_best = scores[:limit]
        return self._snippets(repo, whole_best), self._snippets(repo, section_best)

    def _snippets(self, repo: Repo, scores: list[Score]) -> list[Snippet]:
        query = "SELECT path, start_line, end_line, text FROM chunks WHERE id = ?"
        return [to_snippet(repo, self._db.execute(query, (score.chunk_id,)).fetchone()) for score in scores]

    async def read_file(
        self, id: str, path: str, start_line: int = 1, end_line: int | None = None
    ) -> tuple[Snippet, int]:
        """Returns the lines asked for, and how many lines the file has.

        Only files listed in this repo's index can be read. Anything else, including ../, is refused.
        """
        with self._snapshot():
            repo = self.get_repo(id)
            file = self._db.execute("SELECT sha FROM files WHERE repo_id = ? AND path = ?", (repo.id, path)).fetchone()
        if file is None:
            raise UserError(f'"{path}" is not an indexed file in {repo.id}')
        [blob] = await read_blobs(self._git_dir(repo.id), [file["sha"]])
        text = decode_text(blob)
        if text is None:
            raise UserError(f'"{path}" is not a text file')
        lines = split_lines(text)
        last_allowed = start_line + MAX_READ_LINES - 1
        if end_line is None:
            end_line = last_allowed
        if start_line < 1 or start_line > len(lines) or end_line < start_line:
            raise UserError(f'Lines {start_line}-{end_line} are not valid; "{path}" has {len(lines)} lines')
        end = min(end_line, len(lines), last_allowed)
        citation = Citation(repo.id, repo.indexed_commit, path, start_line, end)
        return Snippet(citation, "\n".join(lines[start_line - 1 : end])), len(lines)


def to_snippet(repo: Repo, row: sqlite3.Row) -> Snippet:
    citation = Citation(repo.id, repo.indexed_commit, row["path"], row["start_line"], row["end_line"])
    return Snippet(citation, row["text"])
