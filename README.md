# a1hunter — safety-first Oracle Cloud A1 capacity watcher

Watches for **exact** `VM.Standard.A1.Flex` capacity with Oracle's official *Compute Capacity Report* API
(one request per 5 minutes, globally) and — only if you explicitly arm it — makes **one** logical `LaunchInstance`
for the configuration you approved. It never deletes, resizes, stops or edits anything that already exists.

> **Status of verification (read this).** 225 automated tests pass (see `REVIEW.md` for the adversarial code review and mutation test) against mocks, an in-memory fake OCI and a real
> SDK talking to a local fake HTTP server (to count actual requests). **It has never been run against a real OCI
> account.** Response shapes come from the pinned SDK models, not from a live call. Your first `check` prints the raw
> report fields so you can confirm them (see *Config echo*). Docker and Windows paths are unverified.

## What it guarantees (and what it cannot)

| Guarantee | How it is enforced |
|---|---|
| ≤ 1 capacity request / 5 min, globally, sequential, round-robin over ADs | persisted `next_allowed`; config floors (300 s / 1800 s cannot be lowered); positive-only jitter |
| No hidden SDK retries | `NoneRetryStrategy` per call + per client + global (the SDK can be switched to retry by an env var); proven with a real HTTP counter test |
| 429 ⇒ ≥ 30 min cooldown for **all** OCI calls, survives restarts and clock changes | every call goes through one `ApiGate`; no health checks during cooldown; `Retry-After` honoured if longer |
| Nothing between scheduled checks | the watch loop sleeps with zero OCI calls (tested: only `capacity_report` calls appear) |
| `AVAILABLE` for a different shape/OCPU/RAM/AD, stale, malformed or unknown ⇒ never launches | strict evaluator, 28 tests |
| Watch-only can never launch; arming needs your approval of the exact plan hash and is never inherited | `watch` disarms at start; `--arm-launch` needs `--approve-plan-hash` or a typed phrase |
| One logical launch, no duplicates | intent + `opc-retry-token` persisted **before** the call; any ambiguous result ⇒ stop and ask you |
| Never touches existing resources | structural tests: no delete/terminate/update code exists; only `launch_instance` + the capacity report mutate/create |

**Cannot guarantee:** that a second watcher on another machine is not running (a local lock can't see it);
that Oracle's rules stay as documented; that capacity ever appears; a forward clock jump *while the tool is off*.

## Quick start (Linux / macOS / WSL2)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.lock && pip install --no-deps -e .
cp config.example.toml config.toml        # edit: compartment_id, subnet_id, ssh key, [entitlement]
```

1. **Create the API key yourself** in the OCI Console (Profile → API keys) and keep it in `~/.oci/`, `chmod 600`.
   Never paste keys into chats or this repo.
2. **IAM:** read `IAM_POLICY_GUIDE.md`; ask your admin (or yourself) to create the policy. The tool never edits IAM.
3. **Entitlement:** open *Governance → Limits, Quotas and Usage* and *Billing*; set `account_type`, the A1/storage
   numbers **your tenancy shows**, then `acknowledged = true`. Oracle's current *Always Free Resources* page (checked 2026-12-18)
   says **2 OCPU / 12 GB of A1 and 200 GB of combined boot+block storage** (1,500 OCPU-hours and 9,000 GB-hours per month; older
   pages and many tutorials still say 4/24). Until you acknowledge, the tool refuses to launch.
4. `a1hunter keygen` (once) → makes the SSH key pair for the new VM **on this server**; prints only the *path* and fingerprint, never the private key.
   **Copy the private key to your own computer right now** (the command shows how) — Oracle cannot recover it. Skip this step only if you set `ssh_public_key_file` to your own `.pub`.
5. `a1hunter doctor` → local checks + **one** read-only call to prove authentication and measure clock skew.
6. `a1hunter discover` → read-only inventory of *all* compartments (A1, volumes, image, subnet).
7. `a1hunter plan` → human-readable plan, `[BLOCK]` items, exact shortfalls, and a **plan hash**.
   Fix every `[BLOCK]` yourself (the tool never edits your network or resources). See `examples/example_output.txt`.
8. `a1hunter check` → exactly one capacity report; shows the raw fields.
9. `a1hunter watch` → watch-only monitoring (logs `AVAILABLE`, does nothing else).
10. When you are ready to allow provisioning:
   `a1hunter watch --arm-launch` (type `ARM <hash>` after reading the plan) or
   `a1hunter watch --arm-launch --approve-plan-hash <hash>` (non-interactive).

## SSH key (so you can log in to the VM later)
Oracle never stores a private key for you ("without it the only remedy is a new instance"), and the API cannot generate one. So `a1hunter keygen` makes an
Ed25519 pair **on the server running the tool** (platform images accept RSA/ECDSA/Ed25519) *before* any launch; the private half stays in
`<state_dir>/ssh/oci-a1` (mode 0600) and is **never printed**; `plan` blocks launching if it is missing and shows the fingerprint. **Copy it to your own computer
right after `keygen`** (the command prints how). Prefer your own key? Set `[target] ssh_public_key_file` to your `.pub`.

## Commands

| Command | OCI calls | Changes anything in OCI? |
|---|---|---|
| `doctor [--offline]` | 1 (`get_tenancy`), 0 offline | no |
| `discover` / `plan [--refresh]` | read-only inventory (≈ 5–10 calls per compartment) | no |
| `check` | exactly 1 capacity report, only if spacing/cooldown allow | no |
| `watch` | 1 report per ≥ 5 min | no |
| `watch --arm-launch` | + revalidation + ≤ 1 `LaunchInstance` per AVAILABLE | **creates the one approved VM** |
| `status [--json]` | none (read-only: never writes state) | no |
| `keygen` | none | no (writes a key pair **locally**; the private key is never printed) |
| `stop` / `disarm` / `resume --ack-manual-action` | none | no (`disarm` withdraws launch approval of a running watcher; `resume` clears a pause, never arms) |
| `resolve --found OCID \| --not-created` | ≤ 1 read | no |
| `state-reset` | none | no (archives state, fresh cooldown, paused) |

Exit codes: `0` done, `1` blocked/config, `2` auth/authz stop, `3` paused (manual action), `4` stopped by signal, `5` cooldown.

## What happens when capacity shows up (armed)

1. Valid report: right AD, exact shape/OCPU/RAM, fresh (age measured with Oracle's `Date` header), `AVAILABLE`.
2. Guards: not paused, launch state clean, ≤ `max_launch_attempts_per_day`, ≥ `launch_min_gap_seconds` since the last try.
3. **Final revalidation** — a full re-discovery (A1 usage, all storage, image, subnet/route/SSH rule) and the plan hash
   must equal what you approved. Any change ⇒ pause, nothing launched. (Deliberately more thorough than "limited":
   it only runs when capacity is reported, and is capped by the daily limit.)
4. Intent + token written to disk, then one `LaunchInstance` (tagged `created-by=oci-a1-hunter`, `intent-id=…`).
5. Outcome: *success* → tracks `get_instance` to `RUNNING`, records IPs, **disarms and stops**; *out of host capacity*
   → definite, keep waiting for a new report; *4xx* → stop; *429* → cooldown, then verify by tag that nothing exists;
   *anything ambiguous* (timeout, 5xx, 409…) → **stop** and tell you what to check (`resolve`).

## Config echo (`strict_config_echo`)

To prove a report is for exactly 2 OCPU / 12 GB the tool requires the response to echo that configuration. I could not
call the live API, so I don't know whether Oracle always echoes it. If `check` says *"report does not echo OCPU/memory"*,
the tool refuses to launch (safe). Only then — after you read the raw output — may you set
`strict_config_echo = false`; the tool will still require exactly one entry for the exact shape/AD/compartment you sent.

## Before you start: three things about your *account* (not the tool)
* **Account inactivity:** Oracle's Free Tier FAQ (as quoted by several 2026 guides; I could not fetch the FAQ page itself) says accounts idle for
  **30 days or more may be treated as abandoned and suspended/terminated**. Whether API calls count as "activity" is not documented —
  also log in to the Console now and then (weekly is common advice).
* **Capacity may never come on a pure Free Tier tenancy.** Oracle's own page says "out of host capacity" is temporary and suggests another AD, waiting,
  or upgrading to **Pay As You Go** (which "gives access to more types of Compute resources"; Oracle states Always Free resources stay free after
  upgrading and only usage *above* the free limits is charged). This tool will **never** upgrade or change billing. If you ever upgrade yourself,
  note the allowance is then expressed as 1,500 OCPU-hours + 9,000 GB-hours per month: 2 OCPU / 12 GB running 24/7 (≈1,488 / 8,928 in a 31-day month)
  fits, but **any other A1 usage is billed**.
* **Out-of-capacity errors are not an Oracle ban signal**, and I found no report of accounts terminated for API provisioning — but Oracle reserves
  the right to act on any account, and this one request every 5 minutes is deliberately far gentler than the 1–2 minute loops common in the wild.

## Idle reclamation (Always Free)

Oracle may reclaim idle Always Free instances. Idle means **all three** of CPU p95, network and (A1 only) memory stay under **20 %** for 7 days
(confirmed on Oracle's current page 2026-12-18; earlier copies said 10 % and 15 %), so a VM doing real work is normally not idle. This tool never generates fake
load or evades it. Use the VM for real work, monitor the 7-day graphs, or accept the risk. Also: on Always Free
tenancies Oracle states that exceeding the A1 allowance disables *all* A1 instances — the budget check exists for that.

## Deployment

* **Laptop / any Linux box you control — recommended.** Credentials stay with you.
* **Existing OCI VM (your case) + an AI agent such as Hermes:** use `auth = "instance_principal"` (no key file on disk; the tenancy is read from the VM) and follow **`AGENT_SETUP.md`**
  — a step-by-step procedure written for the agent, with rules it must obey (never print the private key, never arm without your explicit yes). The host's own A1 usage is counted automatically.
  usage is counted automatically (and the tool blocks if it can't see its own host in the inventory).
* **Laptops that sleep:** on Linux suspend time counts as elapsed (no stretched waits); on macOS/Windows waits can be longer after sleep (never shorter).
* **systemd:** `deploy/a1hunter.service` (hardened, no auto-restart on paused/auth errors). Watch-only by default.
* **Docker:** `Dockerfile` (non-root, read-only creds, state on a volume). Untested here.
* **Koyeb / Render / other PaaS:** *not evaluated in this session and not recommended* — you would hand them your OCI
  API key and rely on persistent disks for the cooldown state. If you still want it, research the provider's current
  background-worker, disk and secret features first.
* **Never run two watchers against one tenancy.** The lock only protects one state directory.

## Files

`config.example.toml` · `src/a1hunter/` · `tests/` · `RESEARCH.md` · `PROMPT_REVIEW.md` · `SECURITY.md` ·
`FIRST_RUN.md` · `IAM_POLICY_GUIDE.md` · `NETWORK_SETUP.md` · `RISK_REGISTER.md` · `deploy/` · `Dockerfile` · `examples/`

## Development

`pip install -r requirements-dev.txt && pytest` ; `python tools/mutation_check.py` re-runs the 12-guard mutation check described in `REVIEW.md` · lint: `ruff check src` · deps: `pip-audit -r requirements.txt`.
