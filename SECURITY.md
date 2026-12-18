# Security notes

## Credentials
* The tool reads your OCI profile (`~/.oci/config`) through the official SDK. It never prints, logs, copies or stores key
  material; no secret belongs in `config.toml` (unknown keys are rejected). A test asserts the source never touches `key_content`/`pass_phrase`.
* `doctor` fails if the API signing key is readable by group/other (`chmod 600`).
* `ssh_public_key_file` must be a **public** key; a file containing `PRIVATE KEY` is rejected.
* Keep keys out of Git (`.gitignore` covers `*.pem`, `*.key`, `.oci/`, `config.toml`, `state/`) and out of Docker images
  (the Dockerfile only mounts them read-only at run time).
* Create a **dedicated IAM user/group** for this tool with the minimal policy in `IAM_POLICY_GUIDE.md`, not your admin user.
  Rotate/delete its API key when you are done.

## What the tool talks to
Only OCI endpoints (via the SDK) and, for host detection, the link-local metadata service `169.254.169.254`.
No telemetry, no analytics, no proxies, no third-party services, no auto-update. Logs and the audit file contain call labels,
HTTP status and `opc-request-id` only. Files in the state dir are `0600`, the dir `0700`.

## Integrity of state
Writes are atomic (temp + fsync + rename). A corrupt or unknown-version state file stops *every* command; it is never reset
silently. `state-reset` (typed confirmation) archives the file, disarms, applies a fresh 30-minute cooldown and leaves the tool
paused until you check the Console for an instance this tool may have launched.

## Process safety
One lock per state directory prevents two watchers on the same host (POSIX `flock`; the Windows `msvcrt` path is untested).
**A lock cannot see another machine.** Never run a second watcher for the same tenancy.

## Dependencies
Runtime: `oci==2.195.0` only (fully pinned set in `requirements.lock`). `pip-audit` on 2026-12-18: no known vulnerabilities.
The SDK vendors its own `requests`. Dev-only: pytest, ruff, bandit, pip-audit.
Tooling note: while preparing this project I installed Vercel's `find-skills` helper (`npx skills add …`, telemetry disabled)
into a **scratch directory outside the project**; nothing from it is part of this repository.

## Third-party hosting
Platform-as-a-service hosts would receive your OCI API key (or you would have to use instance principals, impossible off-OCI).
That key can create compute in your tenancy. Prefer your own machine or an existing OCI VM with instance principals.

## Reporting
This is a personal tool without a disclosure process; if you fork it, add one.
