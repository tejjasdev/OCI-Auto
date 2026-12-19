# Research log (checked 2026-12-18)

## 1. Official sources used

| Topic | Source | What I took from it |
|---|---|---|
| Capacity report (CLI ref 3.99.0) | https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report/create.html | required: availability domain, compartment, shape availabilities; **compartment-id should always be the root compartment** |
| Always Free resources | https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm (+ other copies) | A1 allowance (**sources conflict**, see PROMPT_REVIEW); idle reclamation = 7 days, CPU p95 / network / A1 memory under 20 %; more than the allowance ⇒ A1 instances disabled (secondary sources) |
| IAM permissions | https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/corepolicyreference_topic-Permissions_Required_for_Each_API_Operation.htm | `CreateComputeCapacityReport` = `COMPUTE_CAPACITY_REPORT_CREATE`; `LaunchInstance` = `INSTANCE_CREATE`, `INSTANCE_IMAGE_READ`, `VNIC_CREATE`, `VNIC_ATTACH`, `SUBNET_ATTACH` (+ NSG perms if NSGs); `ListInstances` = `INSTANCE_READ` |
| Verb/resource table | https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/corepolicyreference_topic-Details_for_Verb__ResourceType_Combinations.htm | LaunchInstance also needs *manage instances, read instance-images, use vnics, use subnets* |
| `compute-capacity-reports` is in `instance-family` | https://docs.oracle.com/iaas/Content/Identity/Reference/corepolicyreference.htm | resource-type membership |
| Public IPs | https://docs.oracle.com/iaas/Content/Network/Tasks/managingpublicIPs.htm | ephemeral (≤1 per VNIC) vs reserved; instance needs public subnet + public IP to be internet-reachable. **Pricing not confirmed** |
| `opc-retry-token` | OCI SDK 2.195.0 docstring of `ComputeClient.launch_instance` | tokens expire after 24 h and may be invalidated sooner by conflicting operations |
| SDK retry behaviour | OCI Python SDK 2.195.0 **source** (`base_client.py`, `retry/__init__.py`) | precedence per-call > client > global; global default is `None` **unless** env `OCI_SDK_DEFAULT_RETRY_ENABLED`; `NoneRetryStrategy` is truthy so it wins; circuit breaker is opt-in via env |
| Capacity report models | SDK 2.195.0 models | `ComputeCapacityReport(time_created, availability_domain, compartment_id, shape_availabilities[])`; availability: `AVAILABLE`, `OUT_OF_HOST_CAPACITY`, `HARDWARE_NOT_SUPPORTED`; optional `available_count`, `instance_shape_config` |

Doc URLs from the original prompt that I did **not** fetch individually: the *Launching an instance* page and the SDK retries page
(the same facts were verified in SDK source instead).

## 2. Open-source projects (source inspected via `git clone`, read-only; nothing executed)

Stars/forks/open-issue counts: **not retrieved** (GitHub API rate-limited from the sandbox) — and not used as a trust signal.

| | Project | Lang / license | HEAD | Activity | Capacity Report API? |
|---|---|---|---|---|---|
| A | deeplabua/oci-arm-catcher | Rust / **MIT** | `4719ecf` 2026-11-15 "Release 0.1.11" | 31 commits, 3 contributors, since 2026-06-07 | **No** (grep: no reference) |
| B | filipbob/oracle-cloud-a1-capacity-retry | Bash + Python / **no license file** | `eb6ef84` 2026-10-13 | 8 commits, 2 contributors, since 2026-08-02 | yes (via OCI CLI) |
| C | Olygo/OCI_ComputeCapacityReport | Python / **MIT** | `af5a2ed` 2026-11-23 | 26 commits, 2 contributors, since 2024-03-13 | yes (read-only reporting tool) |

**A — what the source shows** (`crates/core/src/catcher.rs`): a loop of blind `LaunchInstance` calls with a random `opc-retry-token`;
the token is reused after network errors (good) but **rotated after any other failure including 5xx** (a 500 can hide a created
instance ⇒ duplicate risk); **429 is retried at the same fixed interval** (no cooldown); no inventory/quota/storage/network checks.
Adopted: reuse the token only for the *same* ambiguous attempt (we go further and stop). Rejected: blind retries, 5xx-as-failure, no cooldown.

**B — ideas only, no code copied (no license ⇒ all rights reserved).** Observed: an explicit `OCI_NO_RETRY` switch for the CLI, jitter,
a bootstrap network helper. Adopted as *ideas*: disable CLI/SDK retries explicitly; jitter. Rejected: shell/CLI orchestration, network bootstrap.

**C:** builds one request for the **root compartment** with `shape_availabilities`; README states `available_count` is tied to specific
tenancy programmes. Adopted: root compartment, `available_count` informational. Code not copied (MIT would allow it; unnecessary).

**Gap:** the prompt asked me to look for *other* repositories as well; I source-inspected only A–C in this session.

## 3. Independent verification performed (not just reading)

* Real SDK → local HTTP server counting requests: 500/503/429 with client **and** global retries enabled ⇒ **exactly 1** request; control without the gate ⇒ several.
* 130 tests: clocks (rollback/forward jump), cooldown persistence, launch idempotency, uncertain outcomes, budget/storage/inventory blocking, network safety, structural no-destructive-API test.
* `ruff` (E,F,W,B,S) clean, `bandit` (only constant link-local IMDS URL / `timedatectl` / jitter RNG flagged — justified), `pip-audit` on `oci==2.195.0`: no known vulnerabilities (2026-12-18).

## 3b. Added during the code review (2026-12-18)

* Limit names `standard-a1-core-count` / `standard-a1-memory-count` (scope: availability domain) are listed in Oracle's *Limits by Service* and *Compute Quotas* pages;
  Oracle documents that `GetResourceAvailability` returns **404 when a limit does not support it** (the tool downgrades that to a WARN).
* `standard-a1-core-regional-count` / `standard-a1-memory-regional-count` appear in an Oracle community error message, **not** in the docs pages I fetched — treated as best-effort.
* The SDK model rewrites unknown enum strings (including lowercase `available`) to `UNKNOWN_ENUM_VALUE`; the evaluator treats that as an unknown status and the watcher pauses.
* The SDK's `RequestException` is a subclass of both the vendored `requests` exception and `OSError` (checked against a refused port and a hung server).
* A1 memory rule from Oracle's Compute Shapes page: at least 1 GB per OCPU, up to 64 GB per OCPU — matches the config validation.

## 4. Still unverified

Live API response shapes (config echo, `time_created`), whether `get_resource_availability` needs extra IAM, Oracle's treatment of
*stopped* A1 instances for allowance/billing (assumed to count), exact public-IPv4 pricing, Koyeb/Render plans, Docker/Windows behaviour.

## 5. Final cross-verification (2026-12-18)

| Claim | Evidence | Status |
|---|---|---|
| Always Free A1 = 2 OCPU / 12 GB; 1,500 OCPU-h + 9,000 GB-h per month | Oracle *Always Free Resources* page fetched 2026-12-18 (page metadata: last modified 2026-06-12) | **verified (official)** |
| 200 GB combined boot+block in the **home region**; outside home region is billed; 5 backups | same page | **verified (official)** |
| Minimum boot volume | same page says both 47 GB and 50 GB; the tool enforces ≥ 50 | consistent with the stricter number |
| Idle = CPU p95 < 20 % **and** network < 20 % **and** (A1) memory < 20 % over 7 days | same page | **verified (official)** |
| Always Free-eligible A1 images: Oracle Linux, Ubuntu (and Cloud Developer) | same page | **verified (official)** |
| A1 "any AD except South Korea North (Chuncheon)" | same page | verified; tool warns |
| Free Tier tenancies: max 2 VCNs; Bastion free; outbound port 25 blocked; 10 TB/month egress free | same page | **verified (official)** |
| "Out of host capacity" is temporary; try another AD, wait, or upgrade to PAYG | same page | **verified (official)** |
| `LaunchInstance` / `CreateComputeCapacityReport` request shapes | real SDK → local server capture (`tests/test_wire_contract.py`): path, `opc-retry-token` header, JSON field names | **verified by test** (not against live Oracle) |
| Both out-of-capacity wordings (`Out of host capacity.` / `Out of capacity for shape …`) | official page + 2026 community write-ups; both classified as definite "nothing created" | tested |
| Account idle 30 days ⇒ may be suspended | Free Tier FAQ as quoted by several 2026 guides (FAQ page itself not fetched) | **secondary source** |
| No public IPv4 charge on OCI | Oracle VCN FAQ + Oracle announcements + 2026 reading of the price list (not fetched by me) | **strong but indirect** |
| PAYG "returns A1 to 4/24 and stops idle reclamation" | one blog only; contradicts the official hours-based wording | **not trusted** |
| No reports of terminations for API provisioning | one project README (self-reported) | **unverified**; Oracle may act on any account |


## 6. Review of the repo you found: Godly18/oci-node-provisioner (read-only, nothing executed) — 2026-12-18
`HEAD cc31182` (2026-09-24), 28 commits, 2 contributors, since 2026-06-26, **no license file** ⇒ ideas only, no code copied. 82-line `bot.py` + a GitHub Actions workflow.

| What it does | Why it is not what you want |
|---|---|
| Workflow cron `*/5 * * * *`; each run loops **60 attempts × 60 s** (≈ 1 hour) | runs overlap (no `concurrency` guard) ⇒ roughly a dozen parallel jobs, each calling `LaunchInstance` about once a minute: the "aggressive retries" you want to avoid |
| Blind `LaunchInstance`, **no Capacity Report API** | no way to know whether capacity exists |
| No `opc-retry-token`, no state | overlapping runs can create **duplicate** instances |
| Any HTTP 500 is treated as "capacity"; 401/403/429 just print and continue | auth/quota/permission problems and throttling are not handled; no cooldown |
| Hard-coded Phoenix ADs, name `FX-Backend-Server`, boot 100 GB, compartment = tenancy, public IP always on | not configurable / not your config |
| OCI **private key stored as a GitHub secret** | key leaves your control |
| No inventory / quota / storage check | can exceed the free allowance |

Only idea worth noting: it refuses to start when the SSH public key is empty — a1hunter does this (and more) already. Nothing adopted.

## 7. Facts verified for this update (official Oracle docs, 2026-12-18)
* **SSH keys:** platform images support RSA, DSA/DSS, ECDSA and Ed25519; the Console-generated private key is **not stored by Oracle** ("the only remedy is a new instance"); keep a copy (*Managing Key Pairs on Linux Instances*).
* **Instance principals:** dynamic group rule `All {instance.id = '<ocid>'}`, policy `Allow dynamic-group <name> to <verb> <resource> in tenancy`; matching-rule changes need **about one hour**; every instance principal has `compartment_inspect`; Oracle's own launch example is `manage instance-family` + `use volume-family` (*Calling Services from an Instance*, *Managing Dynamic Groups*).
* **IAM permissions:** `GetTenancy`/`ListRegionSubscriptions` = `TENANCY_INSPECT` (`inspect tenancies`); `ListAvailabilityDomains`/`ListCompartments` = `COMPARTMENT_INSPECT` (*IAM policy reference*).
* The signer exposes `tenancy_id` (SDK 2.195.0 source) — the tool uses it, so `tenancy_ocid` is optional on an OCI VM.
