"""Break each safety guard on purpose and check that the test suite notices.  Usage: python tools/mutation_check.py
(run it inside the virtualenv that has the dev requirements; it works on a temporary copy and never edits the project)."""
import shutil, subprocess, sys, os, pathlib
SRC = pathlib.Path(__file__).resolve().parents[1]
MUT = [
 ("M1 remove per-call NoneRetryStrategy",           "src/a1hunter/gate.py",     '        kwargs["retry_strategy"] = NO_RETRY            # per-call layer; always wins over client/global\n', ''),
 ("M2 cooldown ignores the 30-min floor",           "src/a1hunter/gate.py",     "max(self.throttle_cooldown, ra)", "(ra or 1)"),
 ("M3 intent NOT persisted before the launch call", "src/a1hunter/launcher.py", "        self.store.save()                                                              # <- intent + token are on disk BEFORE the call\n", ''),
 ("M4 watch-only no longer disarms",                "src/a1hunter/cli.py",      "        ctx.store.disarm()                      # approval is never inherited from an earlier run\n", ''),
 ("M5 accept 'available ' (case/space tolerant)",   "src/a1hunter/capacity.py", 'if status == "AVAILABLE":', 'if str(status).strip().upper() == "AVAILABLE":'),
 ("M6 clock drift correction disabled",             "src/a1hunter/state.py",    "            if abs(drift) > TOLERANCE:\n                self._shift(drift)\n                changed = True", "            pass"),
 ("M7 any 5xx treated as 'definitely no capacity'", "src/a1hunter/launcher.py", "        return Outcome.UNCERTAIN              # 5xx without a capacity message, 408, 409 ...", "        return Outcome.NO_CAPACITY"),
 ("M8 config type checks removed",                  "src/a1hunter/config.py",   "        if prob:\n            errors.append", "        if False:\n            errors.append"),
 ("M9 stop signals pid without lock check",         "src/a1hunter/cli.py",      "    if not ctx.store.lock_is_held():              # a stale pid in the lock file could belong to an unrelated process\n        out(\"No running watcher found for this state directory.\")\n        return 0\n", ""),
 ("M10 status writes state again",                  "src/a1hunter/cli.py",      "ctx = Ctx(a, need_lock=False, readonly=True)      # read-only: a status call must never overwrite a running watcher's state", "ctx = Ctx(a, need_lock=False)"),
 ("M11 pinned image ignored at revalidation",       "src/a1hunter/launcher.py", 'image_id=approved.get("image_id"))', 'image_id=None)'),
 ("M12 destructive call sneaks in (static test)",   "src/a1hunter/launcher.py", "    def pause_uncertain(self, why: str) -> None:", "    def terminate_instance(self):\n        return self.c.compute.terminate_instance('x')\n\n    def pause_uncertain(self, why: str) -> None:"),
]
caught = 0
for name, rel, old, new in MUT:
    work = pathlib.Path("/tmp/mut"); shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(SRC, work, ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", ".pytest_cache", "*.egg-info"))
    f = work / rel; s = f.read_text()
    if old not in s: print(f"{name:55} !! pattern not found"); continue
    f.write_text(s.replace(old, new, 1))
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider", "tests"], cwd=work, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(work/"src")})
    failed = r.returncode != 0
    caught += failed
    first = next((l for l in r.stdout.splitlines() if l.startswith("FAILED")), "")[:95]
    print(f"{name:55} {'CAUGHT ' if failed else 'SURVIVED'} {first.replace('FAILED tests/','')}")
print(f"\n{caught}/{len(MUT)} mutations caught by the test suite")
