"""Time source. Tests swap in a fake so cooldown/clock-change behaviour is deterministic."""
import time


class Clock:
    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        # CLOCK_BOOTTIME (Linux) keeps counting while the machine is suspended, so a laptop that sleeps
        # does not look like a wall-clock jump (which would stretch cooldowns). Elsewhere: plain monotonic.
        if hasattr(time, "CLOCK_BOOTTIME"):
            return time.clock_gettime(time.CLOCK_BOOTTIME)
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
