"""What pytest prepares for the tests."""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from .github_redirect import install
from .shop import Shop

install()


class Clock:
    """Lets tests jump ahead in time."""

    def __init__(self) -> None:
        self.ahead = 0.0
        """Seconds added to what time.time() returns."""
        self.waits_ahead = 0.0
        """Seconds that waits, such as asyncio.sleep, are ahead."""


CLOCK = Clock()


class ClockLoop(asyncio.SelectorEventLoop):
    def time(self) -> float:
        return super().time() + CLOCK.waits_ahead


@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, Any]]:
    return "asyncio", {"loop_factory": ClockLoop}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    real_time: Callable[[], float] = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + CLOCK.ahead)
    yield CLOCK
    CLOCK.ahead = 0


@pytest.fixture(scope="module")
async def shop(anyio_backend: object, tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Shop]:
    """One shop for all the tests in a file. They run in order, and later ones build on earlier ones."""
    before = dict(os.environ)
    shop = Shop(tmp_path_factory.mktemp("shop"))
    await shop.update()
    yield shop
    shop.stop()
    os.environ.clear()
    os.environ.update(before)
