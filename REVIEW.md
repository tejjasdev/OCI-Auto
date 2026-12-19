# Code review of a1hunter 0.1.0 → 0.2.0

**What this change does:** a second, adversarial read of the whole code base (code, tests, deploy files). Every finding below was
**reproduced with a failing test first**, then fixed. Afterwards the safety guards were *mutation-tested*: each one was broken on purpose
and the suite had to notice (12 of 12 caught; one of them first showed a vacuous test, fixed as finding 19).

## Must fix (all fixed)

1. **A text value could switch a safety check off** (`config.py`)
   - *What this is:* the config loader copies TOML values into settings.
   - *Problem:* `acknowledged = "false"` is a text string, and any non-empty string is "true" in Python — so the billing/entitlement block was skipped.
     `ocpus = "2"` crashed with a traceback instead of a clear message.
   - *Fix:* every key is type-checked (true/false, whole number, number, text, list of text) before value checks run. Wrong type = config error.
   - *If we skip it:* a typo silently disables the main billing guard.
2. **`status` could erase a fresh cooldown** (`cli.py`, `state.py`)
   - *Problem:* `status`, `stop` and `doctor --offline` loaded the state file and wrote it back (heartbeat). If the watcher saved a new 429 cooldown in between, the read-only command overwrote it.
   - *Fix:* a read-only Store mode that never writes (and does not even create the state dir). Test: file bytes identical before/after `status`.
3. **`stop` could kill an unrelated process** (`cli.py`)
   - *Problem:* it sent SIGTERM to the pid written in the lock file even if the watcher had crashed long ago and the pid was reused. On Windows `os.kill(pid, 0)` in `status` would *terminate* the process.
   - *Fix:* a pid is trusted only if the lock is really held (a probe, not a pid check). `stop` is refused on Windows.
4. **A new Oracle image would cancel your approval at the worst moment** (`launcher.py`, `planner.py`)
   - *Problem:* the final re-check re-picked "the newest image". Oracle publishes images regularly, so after days of waiting the plan hash differed and the tool paused exactly when capacity appeared.
   - *Fix:* the approved image is pinned (stored with the approval) and re-verified; if it is gone → clear `image_gone` block and pause.
5. **"Launch accepted" was reported as success** (`launcher.py`, `watcher.py`)
   - *Problem:* if the VM never reached RUNNING, the watcher still exited 0. A transient 404/5xx/network error right after launch (404 right after create is normal in OCI) paused with a wrong message or crashed.
   - *Fix:* new `SUBMITTED` outcome; tracking retries transient errors; exit 0 only when `RUNNING` is confirmed. The tool never relaunches in any of these cases.
6. **Any unexpected exception crashed the watcher** (`watcher.py`) — exit 1, which the systemd unit deliberately does not restart. *Fix:* catch-all → pause + disarm + clear message.
7. **HTTP 401 (bad credentials) was shown as "compartment cannot be inspected"** (`inventory.py`). *Fix:* only 403/404 are per-compartment denials; 401 stops the command.
8. **Empty AD list → ZeroDivisionError** (`watcher.py`). *Fix:* clean pause.

## Should fix (all fixed)

9. **Laptop sleep stretched cooldowns/spacing** — the drift correction could not tell suspend from a clock change. Linux now uses `CLOCK_BOOTTIME` (counts suspend). macOS/Windows: still conservative (waits are never *shortened*, but may be longer after sleep).
10. **Request was built after the intent was saved** — a bug there would leave a phantom "uncertain launch". Now built first.
11. **`resolve` refused an `intent` left by a crash.** Now accepted.
12. **Approval hash ignored your entitlement numbers**; and editing `[entitlement]` forced a full re-discovery. Hash now covers entitlement; `plan` reuses fresh discovery via a separate `inputs_hash`.
13. **No way to withdraw approval from a running watcher** (another process cannot edit its memory). New `disarm` command (flag file checked every loop and just before a launch is sent).
14. **Unbounded growth** of `watch.log`, `api-audit.log` and the launch-attempt list. Logs rotate (2 MB + one `.1`); attempts older than 24 h are dropped.
15. **Network errors printed Python tracebacks** in `plan/discover/check`. Now a clear "nothing changed" stop (exit 2); Ctrl+C is handled.
16. **`check` used up the 5-minute slot before auth setup and did not record its result.** Fixed.
17. **Missing regional Limits cross-check** (`standard-a1-*-regional-count`, seen in an Oracle community error message). Added; unsupported (404) degrades to a WARN.
18. **Dockerfile:** a fresh `/state` volume was root-owned, so the non-root user could not write state. Now created and chowned first.
19. **Vacuous test (found by mutation testing):** the "case-mangled status" test could never fail because the SDK rewrites unknown enum strings to `UNKNOWN_ENUM_VALUE`. Added tests that bypass the SDK model.

## Nice to have (added)
`discovery_pace_seconds` setting · SSH connection hint + "matches request" flag in `success.json` · watch-only mode tells you if arming would currently be refused.

## Checked and found NOT to be a bug
* Transport errors in the capacity call: the SDK's `RequestException` inherits from both the vendored `requests` exception and `OSError` (verified against a refused port and a hung server), so the watcher already handled it.

## Verification after the changes
* **176 tests pass**, also from a clean virtualenv built from `requirements.lock` and with `OCI_SDK_DEFAULT_RETRY_ENABLED=true` in the environment.
* **Mutation test:** 12 deliberate breakages (remove retry guard, shorten cooldown, skip persist-before-send, no disarm, tolerant status match, no clock correction, 5xx=no-capacity, no type check, unsafe stop, writing status, ignore pinned image, add a terminate call) → all caught.
* `ruff` (E,F,W,B,S) and `bandit` (medium+) clean; `pip-audit` no known vulnerabilities in `oci==2.195.0`.

**Verdict: fix 1–8 first — done.** Ship for a *watch-only* trial. Arming should wait until your first live `check` confirms the real response shape.

**Not checked:** a live OCI account (response echo of OCPU/RAM, `time_created`), Docker build, Windows, Koyeb/Render.

## Final verification pass (0.2.1, 2026-12-18)
Fresh research + a wire-level check, no new defects found in the safety logic. Changes: wire-contract tests (real SDK → local server; path, `opc-retry-token`
header, JSON field names for both API calls), tests for both known out-of-capacity wordings, a Chuncheon A1 warning, realistic-OCID tests, and documentation
corrected to Oracle's *current* official page (2 OCPU / 12 GB, 200 GB, idle rules, Bastion free, 2-VCN limit). See `RESEARCH.md` §5 for the evidence table and
`FIRST_RUN.md` for the exact setup order.
