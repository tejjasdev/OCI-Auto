# Review of the original prompt — what was wrong, missing, or changed

Checked 2026-12-18. "Verified" = read from official docs / SDK source / observed in tests. "Unverified" is stated plainly.

## Factual problems / conflicts found

1. **The A1 allowance is not a settled number — update 2026-12-18: Oracle's current official page now states 2 OCPU / 12 GB (1,500 OCPU-h / 9,000 GB-h per month) for Always Free tenancies and 200 GB combined boot+block storage in the home region, matching the defaults here; the conflicting 3,000/18,000 copy below is an older cached copy (several guides date the cut to 15 June 2026). The tool still takes the numbers from *your* `[entitlement]`, because they differ by tenancy type.** Original finding: The prompt says 1,500 OCPU-h / 9,000 GB-h = 2 OCPU / 12 GB. In my research,
   one copy of Oracle's *Always Free Resources* page (docs.oracle.com) still says 3,000 OCPU-h / 18,000 GB-h (= 4 OCPU / 24 GB)
   for Always Free tenancies, while an Oracle Community announcement says the Always Free A1 allocation was *updated*, other
   community posts mention an enforcement date (18 Aug 2026), a thread is titled "Clarification Required … New PAYG Tenancies —
   December 2026", and several third-party summaries state 1,500 / 9,000 = 2 OCPU / 12 GB. I could not establish from an authoritative
   page which rule applies to *your* tenancy type, so the tool does not decide it.
   **Change:** the allowance is *your* declared `[entitlement]` (default is the conservative 2/12/200); `account_type = unknown`
   or `acknowledged = false` blocks launching. The Limits API (`standard-a1-core-count`, `standard-a1-memory-count`) is used
   as a cross-check, not as proof of *free*.
2. **`ASSIGN_PUBLIC_IP = False` as default contradicts "I want a VPS".** A VM without a public IP is unreachable from the internet.
   **Change:** private-only is allowed but the plan states it loudly; `assign_public_ip = true` needs `public_ip_cost_ack = true`
   and a real `ssh_source_cidr`. Cost evidence is strong but indirect (see `NETWORK_SETUP.md`); I could not fetch Oracle's current price list
   (one Oracle slide deck says "no charge", a My Oracle Support note on reserved-IP charges exists but is login-walled).
3. **`available_count`:** the prompt correctly warns it may be absent. The reference project C's README says quantities depend on
   OCI support for the tenancy and renders zero as "-". **Change:** informational only; `0`/`None` never proves or disproves capacity.
4. **Idle-reclamation thresholds change.** Community reports show 10 % → 15 % → 20 %. Documented as "currently 20 %, check".
5. **Dangerous switches in the proposed config.** `AUTO_DELETE_EXISTING_RESOURCES` and `AUTO_CREATE_NETWORK` are footguns even
   when `False`. **Change:** neither exists. There is *no* delete/terminate/cleanup code (structural test enforces it);
   the network is reuse-only and changes are manual steps listed in `NETWORK_SETUP.md`.
6. **"Limited revalidation" is under-specified.** A narrow re-check can miss a new compartment or a newly created A1.
   **Change:** full re-discovery after an `AVAILABLE` report (still read-only, capped by a daily launch limit).
7. **LaunchInstance needs `manage instances`** (Oracle's permission table), which includes delete. A verb-level policy cannot
   exclude deletion. **Change:** documented honestly + an optional `request.permission` hardening in `IAM_POLICY_GUIDE.md`.

## Gaps in the prompt that I filled

* **SDK retries can be switched on from the environment** (`OCI_SDK_DEFAULT_RETRY_ENABLED`) — disabling "one layer" is not enough.
  Three layers are disabled and a real-HTTP test proves one call = one request (with a control showing the SDK *does* retry otherwise).
* **Instance-principal signer talks to OCI auth endpoints in its constructor**, outside any gate → the tool waits out a cooldown
  before constructing it.
* **Clock safety:** wall/monotonic drift correction in-process; rollback detection across restarts; report age measured against
  Oracle's `Date` header, not the local clock.
* **Idempotency is only half the story:** retry tokens expire (~24 h) and can be invalidated, so launches are also **tagged**
  (`intent-id`) so a human or the tool can find the instance afterwards. Ambiguous ⇒ stop; the token is never reused.
* **Non-interactive arming** (systemd/Docker) via a *plan hash* — approval is bound to the exact configuration and invalidated by any change.
* **Launch-rate guards:** `launch_min_gap_seconds` and `max_launch_attempts_per_day` so a flapping "AVAILABLE" can't cause API spam.
* **Host visibility check:** if the tool runs on an OCI VM that doesn't appear in the inventory, it blocks (incomplete visibility).
* **Per-call audit log** (`api-audit.log`: label, HTTP status, `opc-request-id`; no credentials) + the last failing call in errors,
  so a missing IAM permission is identifiable.

## Not done / deliberately out of scope

* Live testing against OCI; Docker build; Windows locking path.
* Koyeb/Render research; additional open-source repos beyond the three named (only A, B, C were source-inspected).
* Network *creation* (manual instructions instead), cleanup of tool-created resources (nothing is ever deleted by code),
  notifications, dashboards.
* Work Requests API polling (the launch response's `opc-work-request-id` is recorded; completion is tracked via `get_instance`).
