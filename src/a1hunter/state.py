"""Persistent state: cooldown, request spacing, pause, arming, launch intent.

Design rules (see RISK_REGISTER.md):
  * Every write is atomic (tmp + fsync + replace) and the file is 0600.
  * Corrupt/unknown state NEVER silently resets: StateCorrupt is raised and the tool refuses to run.
  * Deadlines are stored as wall-clock times but protected against clock changes:
      - in-process: the monotonic clock is the truth; wall/mono drift shifts deadlines so the
        remaining time is preserved (a forward jump cannot shorten a cooldown);
      - across restarts: if wall time is earlier than the last heartbeat we saw, the clock went
        backwards, so deadlines are shifted to preserve the remaining time as of that heartbeat.
    Not detectable: a forward clock jump while the process is NOT running (documented limitation).
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .clock import Clock

SCHEMA = 1
TOLERANCE = 2.0          # seconds of wall/mono disagreement we treat as noise
HEARTBEAT_EVERY = 10.0   # seconds between heartbeat writes


class StateCorrupt(Exception):
    pass


class LockHeld(Exception):
    pass


def default_state() -> dict:
    return {
        "version": SCHEMA,
        "last_seen_wall": 0.0,
        "cooldown": None,       # {"deadline", "reason", "set_at"}
        "capacity": {"next_allowed": 0.0, "ad_index": 0, "last": None},
        "pause": None,          # {"reason", "actions", "since"}
        "armed": None,          # {"plan_hash", "at"}
        "launch": {"state": "none", "attempts": []},
        "success": None,
    }


class Store:
    def __init__(self, directory: Path, clock: Clock | None = None, readonly: bool = False):
        self.readonly = readonly        # read-only views (status/stop/doctor --offline) must never write state
        self.dir = Path(directory)
        self.clock = clock or Clock()
        self.path = self.dir / "state.json"
        self.s: dict = default_state()
        self._prev: tuple[float, float] | None = None
        self._last_hb_save = 0.0
        self._lock_fd: int | None = None

    # ---- lock -------------------------------------------------------------------------------
    def acquire_lock(self) -> None:
        self._ensure_dir()
        fd = os.open(self.dir / "watcher.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:  # Windows (untested path, see SECURITY.md)
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise LockHeld("another a1hunter process already holds the lock for this state directory") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd

    def release_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def lock_is_held(self) -> bool:
        """True only if some live process really holds the lock (a stale pid in the file proves nothing)."""
        p = self.dir / "watcher.lock"
        if not p.exists():
            return False
        try:
            fd = os.open(p, os.O_RDWR)
        except OSError:
            return False
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
            except ImportError:  # Windows (untested path)
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                return False
            except OSError:
                return True
        except OSError:
            return True
        finally:
            os.close(fd)

    def locked_pid(self) -> int | None:
        try:
            return int((self.dir / "watcher.lock").read_text().strip())
        except (OSError, ValueError):
            return None

    # ---- persistence ------------------------------------------------------------------------
    def _ensure_dir(self) -> None:
        if self.readonly:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)

    # ---- cross-process requests (another process cannot edit a running watcher's memory) ---------
    def flag_path(self, name: str) -> Path:
        return self.dir / f"{name}.flag"

    def consume_flag(self, name: str) -> bool:
        try:
            self.flag_path(name).unlink()
            return True
        except FileNotFoundError:
            return False

    def load(self) -> dict:
        self._ensure_dir()
        if not self.path.exists():
            self.s = default_state()
            self.save()          # no-op in read-only mode
            return self.s
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or data.get("version") != SCHEMA:
                raise ValueError(f"unsupported schema version {data.get('version') if isinstance(data, dict) else '?'}")
            base = default_state()
            base.update(data)
            for key in ("capacity", "launch"):
                merged = default_state()[key]
                merged.update(base[key])
                base[key] = merged
            self.s = base
        except (ValueError, OSError) as e:
            raise StateCorrupt(
                f"state file {self.path} is unreadable ({e}). The tool will NOT guess or reset it. "
                "Inspect it, then run 'state-reset' (which keeps a backup, disarms, and applies a fresh cooldown)."
            ) from e
        return self.s

    def save(self) -> None:
        if self.readonly:
            return
        self._ensure_dir()
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.s, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---- clock safety -----------------------------------------------------------------------
    def _deadlines(self):
        if self.s["cooldown"]:
            yield self.s["cooldown"], "deadline"
        yield self.s["capacity"], "next_allowed"

    def _shift(self, delta: float) -> None:
        for obj, key in self._deadlines():
            if obj[key]:
                obj[key] += delta

    def observe(self) -> None:
        """Call before any decision based on time. Corrects deadlines for clock changes."""
        if self.readonly:
            return
        w, m = self.clock.wall(), self.clock.mono()
        changed = False
        if self._prev is None:
            last = self.s["last_seen_wall"]
            if last and w < last - TOLERANCE:      # clock went backwards across a restart
                self._shift(w - last)
                changed = True
        else:
            pw, pm = self._prev
            drift = (w - pw) - (m - pm)
            if abs(drift) > TOLERANCE:
                self._shift(drift)
                changed = True
        self._prev = (w, m)
        self.s["last_seen_wall"] = w
        if changed or m - self._last_hb_save >= HEARTBEAT_EVERY or self._last_hb_save == 0.0:
            self._last_hb_save = m
            self.save()

    # ---- cooldown ---------------------------------------------------------------------------
    def cooldown_remaining(self) -> float:
        c = self.s["cooldown"]
        return max(0.0, c["deadline"] - self.clock.wall()) if c else 0.0

    def start_cooldown(self, seconds: float, reason: str) -> float:
        """Never shortens an existing cooldown. Returns the effective deadline."""
        now = self.clock.wall()
        old = self.s["cooldown"]["deadline"] if self.s["cooldown"] else 0.0
        deadline = max(old, now + seconds)
        self.s["cooldown"] = {"deadline": deadline, "reason": reason, "set_at": now}
        self.save()
        return deadline

    # ---- capacity spacing -------------------------------------------------------------------
    def capacity_wait_remaining(self) -> float:
        return max(0.0, self.s["capacity"]["next_allowed"] - self.clock.wall())

    def mark_capacity_request(self, interval: float, jitter: float) -> None:
        """Persisted BEFORE the request is sent, so a crash mid-call still counts as a request."""
        self.s["capacity"]["next_allowed"] = self.clock.wall() + interval + max(0.0, jitter)
        self.save()

    # ---- pause / arm / launch ---------------------------------------------------------------
    def pause(self, reason: str, actions: list[str] | None = None) -> None:
        self.s["pause"] = {"reason": reason, "actions": actions or [], "since": self.clock.wall()}
        self.s["armed"] = None   # any pause disarms
        self.save()

    def clear_pause(self) -> None:
        self.s["pause"] = None
        self.save()

    def arm(self, plan_hash: str, image_id: str | None = None) -> None:
        self.s["armed"] = {"plan_hash": plan_hash, "image_id": image_id, "at": self.clock.wall()}
        self.save()

    def disarm(self) -> None:
        self.s["armed"] = None
        self.save()

    def launches_last_24h(self) -> int:
        cutoff = self.clock.wall() - 86400
        return sum(1 for t in self.s["launch"]["attempts"] if t >= cutoff)
