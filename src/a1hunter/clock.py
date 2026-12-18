"""Time source. Tests swap in a fake so cooldown/clock-change behaviour is deterministic."""
import time


class Clock:
    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
