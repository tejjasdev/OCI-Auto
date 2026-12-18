import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a1hunter.state import Store  # noqa: E402


class FakeClock:
    def __init__(self, wall=1_800_000_000.0, mono=1000.0):
        self.w, self.m = wall, mono

    def wall(self):
        return self.w

    def mono(self):
        return self.m

    def sleep(self, s):
        self.advance(s)

    def advance(self, s):          # real time passes: both clocks move
        self.w += s
        self.m += s

    def jump_wall(self, s):        # clock change: only wall moves
        self.w += s


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "state", clock)
    s.load()
    return s
