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

 ("M13 exact-request guard disabled",               "src/a1hunter/launcher.py", "            assert_exact_request(details, self.s, disc)\n        except RequestMismatch as e:", "            pass\n        except RequestMismatch as e:"),
 ("M14 keygen may overwrite an existing key",       "src/a1hunter/sshkeys.py",  ["        if p.exists():\n            raise FileExistsError(str(p))", "os.O_WRONLY | os.O_CREAT | os.O_EXCL"], ["        if False:\n            raise FileExistsError(str(p))", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC"]),
 ("M15 keygen prints the private key",              "src/a1hunter/cli.py",      '    out(f"SSH key pair created', '    out(priv.read_text())\n    out(f"SSH key pair created'),
 ("M16 missing private key no longer blocks plan",  "src/a1hunter/planner.py",  'if ssh.get("managed") and not ssh.get("private_exists"):', 'if False:'),
 ("M17 public-key structure check disabled",        "src/a1hunter/planner.py",  "        if problem:\n            return None,", "        if False:\n            return None,"),
 ("M18 instance-principal tenancy mismatch ignored", "src/a1hunter/ocisetup.py", "        if settings.oci.tenancy_ocid and settings.oci.tenancy_ocid != tenancy:\n            raise ValueError(\"[oci] tenancy_ocid does not match the tenancy this instance belongs to\")", "        pass"),
 ("M19 ssh state not part of the discovery-reuse key", "src/a1hunter/planner.py", ', "ssh": ssh_state_token(settings)}', "}"),
 ("M20 only the first key of a multi-key file is checked", "src/a1hunter/planner.py", "    for n, line in keys:", "    for n, line in keys[:1]:"),
]
caught = 0
for name, rel, old, new in MUT:
    work = pathlib.Path("/tmp/mut"); shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(SRC, work, ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", ".pytest_cache", "*.egg-info"))
    f = work / rel; s = f.read_text()
    olds, news = (old, new) if isinstance(old, list) else ([old], [new])
    if any(o not in s for o in olds): print(f"{name:55} !! pattern not found"); continue
    for o, n in zip(olds, news):
        s = s.replace(o, n, 1)
    f.write_text(s)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider", "tests"], cwd=work, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(work/"src")})
    failed = r.returncode != 0
    caught += failed
    first = next((l for l in r.stdout.splitlines() if l.startswith("FAILED")), "")[:95]
    print(f"{name:55} {'CAUGHT ' if failed else 'SURVIVED'} {first.replace('FAILED tests/','')}")
print(f"\n{caught}/{len(MUT)} mutations caught by the test suite")
