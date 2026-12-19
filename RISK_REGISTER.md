# Risk register

L = likelihood, I = impact (H/M/L). "Residual" is what remains after the mitigation.

| # | Risk | L | I | Mitigation in this tool | Residual |
|---|---|---|---|---|---|
| R1 | Hidden SDK retries multiply requests | M | H | `NoneRetryStrategy` at call/client/global layer; real-HTTP request-count test with a control | env/other layers in future SDKs — pinned SDK, re-verify before bumping |
| R2 | 429 ignored or cooldown lost on restart | M | H | single `ApiGate`; persisted ≥1800 s deadline; `Retry-After` honoured; no health checks | none known |
| R3 | Clock set back/forward shortens cooldown | L | M | monotonic drift correction in-process; rollback detection across restarts; report age from `Date` header | forward jump while the tool is **off** is undetectable |
| R4 | Duplicate instances | L | H | intent + token persisted *before* sending; ambiguous ⇒ stop; token never reused; tag `intent-id`; one-shot disarm on success | human error in `resolve --not-created` (typed phrase required) |
| R5 | Exceeding free A1/storage allowance ⇒ bills or A1 disabled | M | H | budget + storage math over **all** compartments; stopped/terminating counted; orphan volumes counted; Limits API cross-check; exact shortfall; no auto-shrink | allowance numbers are *yours* — wrong declaration ⇒ wrong math |
| R6 | Oracle's allowance rules conflict/changing | H | H | not hardcoded; `account_type=unknown` blocks; re-check at launch | you must verify in the Console |
| R7 | Public IP / networking cost | M | M | default no public IP; `public_ip_cost_ack`; no NAT/reserved IP creation | pricing not verified by me |
| R8 | Idle reclamation deletes/stops the VM | M | M | documented; no fake load by design | real risk of an unused VM |
| R9 | `AVAILABLE` is not a reservation | H | L | launch failure is classified as definite (out of capacity) and retried only after a new report, min gap, daily cap | may never win |
| R10 | Live response differs from SDK model (e.g. no config echo) | M | M | strict validator pauses after 3 unusable reports; `check` prints raw fields; relaxation is explicit | **never tested live** |
| R11 | Second watcher on another machine | M | H | local lock only; documented | not preventable by this tool |
| R12 | State corruption / accidental reset | L | H | atomic writes; refuse on corruption; `state-reset` archives, disarms, cooldown, paused | |
| R13 | Credential exposure | L | H | no secrets in config; key perms check; public-key-only SSH field; no key material in code/logs/images | local machine compromise |
| R14 | Supply-chain compromise | L | H | one pinned runtime dep (+ lock); `pip-audit` clean on 2026-12-18 | transitive deps unchecked for malice |
| R15 | Uncertain launch outcome | M | H | stop, persist, instructions, tag lookup, typed resolution | manual work |
| R16 | Over-broad IAM | M | H | dedicated user/group, scoped statements; watch-only needs no launch permission | `manage instances` includes delete (R20) |
| R17 | Stopped A1 instances treated wrongly | M | M | assumed to **count** (conservative) | may refuse a launch that Oracle would allow — block message shows numbers |
| R18 | Revalidation delay loses a short capacity window | M | L | accepted trade-off for safety | slower than blind launchers |
| R19 | Docker/Windows paths wrong | M | L | marked untested | |
| R20 | Compromised tool/credentials can delete instances (IAM verb limits) | L | H | no delete code (AST test); optional `request.permission` hardening | IAM verbs cannot exclude delete |
| R21 | Plan approved, world changes before launch | M | M | plan hash + full revalidation; mismatch ⇒ pause | |
| R22 | Tool misreports as success | L | M | success only when `get_instance` = `RUNNING` and VNIC read; else `SUBMITTED` + pause (fixed in review) | |
| R23 | A read-only command overwrites the watcher's state (lost update) | L | H | `status`/`stop`/`disarm`/`doctor --offline` use a read-only Store that never writes | two *writers* are still excluded only by the lock |
| R24 | `stop` signals an unrelated process (stale pid) | L | H | pid trusted only if the lock is really held; refused on Windows | |
| R25 | Wrong-typed config value silently disables a guard (`"false"` is truthy) | M | H | strict type validation of every key | |
| R26 | Approval invalidated by a newer Oracle image at the critical moment | M | M | approved image pinned with the approval; if it disappears → explicit `image_gone` pause | pinned image may be retired by Oracle after weeks |
| R27 | Unexpected exception leaves the watcher dead (no auto-restart on exit 1) | L | M | catch-all → pause + disarm + log; in-flight launch becomes UNCERTAIN on restart | |
| R28 | Running armed watcher cannot be disarmed without killing it | L | M | `disarm` command (flag file, checked every loop and before sending) | up to a few seconds of delay; a request already in flight cannot be recalled |
| R29 | Account flagged as idle/abandoned (Oracle FAQ: ~30 days of inactivity) | L | H | documented in README; log into the Console periodically | whether API calls count as activity is not documented |
| R30 | Capacity never appears on a pure Free Tier tenancy | H | L | patient watcher; no aggressive retries; no upgrade by the tool | upgrading to Pay As You Go is *your* decision (Oracle says it widens capacity; usage above the free hours is billed) |
| R31 | Oracle rules change after this verification (allowance, idle thresholds) | M | M | numbers come from *your* `[entitlement]`; Limits API cross-check at plan time and again just before launch | re-read Oracle's page when in doubt |
| R32 | Oracle words an out-of-capacity error differently | L | L | unknown wording ⇒ UNCERTAIN ⇒ the tool stops and asks you (the safe direction) | manual `resolve` |
| R33 | Private SSH key lost ⇒ the VM is unreachable (Oracle cannot recover it; a new VM means hunting capacity again) | M | H | key generated **before** launch; `plan` BLOCKs if the private half is missing; fingerprint + copy-it-off instructions | the user must actually copy it |
| R34 | An AI agent leaks a key, or arms the launch without consent | L | H | `keygen` never prints the private key; `AGENT_SETUP.md` rules; arming needs the plan hash | an agent with root can still read the file |
| R35 | The existing server is itself an A1 VM and eats the free allowance | M | M | counted automatically; `plan` shows the exact shortfall and refuses | the user must decide what to free |
| R36 | Dynamic-group/policy propagation (~1 h) misread as a bug | M | L | documented in IAM guide + AGENT_SETUP | |
| R37 | Request sent differs from the configuration ("a smaller VM") | L | H | `assert_exact_request` compares 10 fields against config right before sending; mismatch ⇒ pause, nothing sent | |
