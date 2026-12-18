"""The watch loop. Between scheduled capacity checks it makes NO OCI calls of any kind."""
from __future__ import annotations

import random

import oci
from oci._vendor import requests

from . import capacity
from .capacity import Expected, Kind
from .config import Settings
from .gate import LAST_LABEL, ApiGate, CooldownActive, Throttled
from .launcher import Launcher, Outcome
from .state import Store

EXIT_OK, EXIT_PAUSED, EXIT_STOPPED = 0, 3, 4
TRANSIENT_LIMIT = 3


class Watcher:
    def __init__(self, settings: Settings, clients, gate: ApiGate, store: Store, disc: dict,
                 log=print, rng: random.Random | None = None):
        self.s, self.c, self.gate, self.store, self.disc = settings, clients, gate, store, disc
        self.log, self.rng = log, rng or random.Random()
        self.launcher = Launcher(settings, clients, gate, store, log)
        self.stop = False
        self.bad_streak = 0
        self.transient = 0
        self._announced_cooldown = False

    def _sleep(self, seconds: float) -> None:
        self.store.clock.sleep(max(0.0, min(seconds, 5.0)))     # short slices so stop signals are prompt

    def _pause(self, reason: str, actions: list[str]) -> int:
        self.store.pause(reason, actions)
        self.log(f"PAUSED: {reason}")
        for a in actions:
            self.log(f"   -> {a}")
        return EXIT_PAUSED

    def run(self, max_requests: int | None = None) -> int:
        """Any unexpected error pauses (and disarms) instead of crashing or retrying blindly."""
        try:
            return self._run(max_requests)
        except (Throttled, CooldownActive):
            raise
        except Exception as e:  # noqa: BLE001 - deliberate catch-all: unknown error => stop safely
            msg = f"unexpected {type(e).__name__}: {str(e)[:200]}"
            self.log(f"PAUSED: {msg}")
            try:
                self.store.pause(msg, ["Read watch.log, fix the cause, then 'resume --ack-manual-action'. If a launch was in flight it is treated as UNCERTAIN."])
            except Exception:  # noqa: BLE001 - even saving failed (disk full?)
                self.log("could not persist the pause; state on disk is unchanged")
            return EXIT_PAUSED

    def _run(self, max_requests: int | None = None) -> int:
        w = self.s.watch
        sent = 0
        if not self.disc.get("ads"):
            return self._pause("no availability domain can be used (check [target] availability_domains and the subnet's AD)",
                               ["Run 'plan' and fix the [BLOCK] items."])
        if self.store.s["launch"]["state"] == "intent":          # crashed between persisting intent and hearing back
            self.launcher.pause_uncertain("the previous process stopped while a launch request was in flight")
        while not self.stop:
            self.store.observe()
            if self.store.consume_flag("disarm"):          # 'a1hunter disarm' from another terminal
                self.store.disarm()
                self.log("disarm requested: launch is now DISARMED (watching continues)")
            st = self.store.s
            if st["pause"]:
                self.log(f"PAUSED (manual action needed): {st['pause']['reason']}")
                for a in st["pause"]["actions"]:
                    self.log(f"   -> {a}")
                return EXIT_PAUSED
            lstate = st["launch"]["state"]
            if lstate == "succeeded":
                self.log("launch already succeeded; nothing to do")
                return EXIT_OK
            rem = self.store.cooldown_remaining()
            if rem > 0:
                if not self._announced_cooldown:
                    self.log(f"cooldown: no OCI calls for another {int(rem)}s ({st['cooldown']['reason']})")
                    self._announced_cooldown = True
                self._sleep(rem)
                continue
            self._announced_cooldown = False
            try:
                if lstate == "needs_verify":
                    self.launcher.verify_after_throttle()
                    if self.store.s["launch"]["state"] == "succeeded":
                        return EXIT_OK
                    continue
                if lstate == "submitted":
                    self.launcher.track()
                    if self.store.s["launch"]["state"] == "succeeded":
                        return EXIT_OK
                    continue
                if lstate == "uncertain":
                    return self._pause("launch outcome uncertain", ["run 'status' and follow the pending actions"])
            except (Throttled, CooldownActive):
                continue
            except oci.exceptions.ServiceError as e:
                return self._pause(f"API error during launch follow-up: HTTP {e.status} {e.code}", ["Check IAM permissions / the Console, then 'resume'."])

            wait = self.store.capacity_wait_remaining()
            if wait > 0:
                self._sleep(wait)
                continue
            if max_requests is not None and sent >= max_requests:
                return EXIT_OK
            ads = self.disc["ads"]
            ad = ads[self.store.s["capacity"]["ad_index"] % len(ads)]
            self.store.mark_capacity_request(w.capacity_poll_interval_seconds, self.rng.uniform(0, w.jitter_max_seconds))
            self.store.s["capacity"]["ad_index"] = (self.store.s["capacity"]["ad_index"] + 1) % len(ads)
            self.store.save()
            exp = Expected(self.c.tenancy, ad, self.s.target.shape, self.s.target.ocpus, self.s.target.memory_gb)
            sent += 1
            try:
                v = capacity.request_capacity(self.gate, self.c, exp, w.max_report_age_seconds, w.strict_config_echo)
            except (Throttled, CooldownActive):
                continue
            except oci.exceptions.ServiceError as e:
                if e.status >= 500:
                    if self._transient(f"HTTP {e.status}"):
                        return self._pause("repeated server errors from the capacity report API", ["Wait, check Oracle status, then 'resume'."])
                    continue
                kind = {401: "authentication failed (wrong key/profile, or your system clock is off by more than ~5 minutes)", 403: "not authorized", 404: "not authorized or not found"}.get(e.status, f"request rejected (HTTP {e.status})")
                return self._pause(f"capacity report: {kind} [{e.code}] (call: {LAST_LABEL['v']})",
                                   ["Check ~/.oci/config, the key, and IAM policy 'manage compute-capacity-reports' (see IAM_POLICY_GUIDE.md).", "Then 'resume'."])
            except (requests.exceptions.RequestException, OSError) as e:
                if self._transient(type(e).__name__):
                    return self._pause("repeated network errors reaching OCI", ["Check connectivity, then 'resume'."])
                continue
            self.transient = 0
            self.store.s["capacity"]["last"] = {"ad": ad, "kind": v.kind.value, "status": v.status_raw, "reason": v.reason,
                                                "time_created": v.time_created, "at": self.store.clock.wall()}
            self.store.save()
            self.log(f"[{ad}] {v.kind.value}: {v.reason}")
            if v.kind in (Kind.INVALID, Kind.STALE):
                self.bad_streak += 1
                if self.bad_streak >= 3:
                    return self._pause(f"3 consecutive unusable capacity reports (last: {v.reason})", ["Run 'check' and read the output; see README 'Config echo'."])
                continue
            self.bad_streak = 0
            if v.kind in (Kind.UNSUPPORTED, Kind.UNKNOWN_STATUS):
                return self._pause(f"capacity report says {v.status_raw!r} for {ad}", ["Verify shape/region/AD in the Console, adjust [target], then 'resume'."])
            if v.kind is Kind.AVAILABLE:
                if not self.store.s["armed"]:
                    self.log("AVAILABLE reported, but launch is NOT armed (watch-only): doing nothing.")
                    continue
                try:
                    out = self.launcher.attempt(ad)
                except (Throttled, CooldownActive):
                    continue
                except oci.exceptions.ServiceError as e:
                    return self._pause(f"revalidation failed: HTTP {e.status} {e.code}", ["Check IAM read permissions, then re-plan and re-arm."])
                if out is Outcome.SUCCESS:
                    return EXIT_OK
                if self.store.s["pause"]:
                    return EXIT_PAUSED
        return EXIT_STOPPED

    def _transient(self, what: str) -> bool:
        self.transient += 1
        self.log(f"transient error ({what}); next attempt only at the normal scheduled time")
        return self.transient >= TRANSIENT_LIMIT
