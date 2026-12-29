"""The small types that the other files share."""

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import numpy as np
from numpy.typing import NDArray

# "keyword" finds exact words. "meaning" finds code that does what the words describe.
SearchMode = Literal["keyword", "meaning"]

Vector = NDArray[np.float32]


class UserError(Exception):
    """A mistake in what was asked for. Its message is safe to show to anyone who may search."""


@dataclass(frozen=True)
class Repo:
    id: str
    """ "owner/name" in lower case."""
    indexed_commit: str
    """Commit the index was built from. Empty until the repo has been added."""
    added_by: str | None
    """The person who added it through an AI app, or None if the owner added it on this computer."""
    public_at: int | None
    """When GitHub last showed it to someone who isn't signed in, or None if it didn't."""
    problem: str | None
    """Why it could not be added, if it could not."""


class Embedder(Protocol):
    """Turns text into vectors. Swappable so tests need no model download."""

    id: str
    """Changing this rebuilds the index on the next update."""

    async def embed(self, texts: Sequence[str]) -> list[Vector]: ...


def now_ms() -> int:
    """The time in milliseconds, which is how the databases store it."""
    return int(time.time() * 1000)
