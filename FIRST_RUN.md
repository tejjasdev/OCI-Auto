# First run — the exact order (≈ 30 minutes, then wait)

Nothing below creates anything in OCI until step 9, and step 9 is optional until *you* decide.

## 1. Collect (OCI Console) — keep these on your machine, never paste keys anywhere
| What | Where | Goes into |
|---|---|---|
| Home region | Profile menu → *Tenancy* → *Home region* | must equal the region of your OCI profile |
| API key + config | Profile → *My profile* → *API keys* → *Add API key* → download private key, copy the config snippet to `~/.oci/config`; `chmod 600` the key | `[oci]` |
| Compartment OCID for the VM | Identity → Compartments (the tenancy OCID itself = root compartment is fine) | `[target] compartment_id` |
| Subnet OCID | Networking → Virtual cloud networks → your VCN → Subnets | `[network] subnet_id` |
| Your A1 and storage limits | Governance & Administration → *Limits, Quotas and Usage* → Service *Compute* → filter `standard-a1` (and *Block Volume*) | `[entitlement]` (expect 2 cores / 12 GB / 200 GB on Always Free) |
| Account type | Console banner "You are using a Free Tier account" ⇒ `always_free`; otherwise `payg` / `trial` | `[entitlement] account_type` |
| SSH key | easiest: run `a1hunter keygen` (first command in step 4, after you edited `config.toml`) — the private key stays on the server, **copy it to your computer right away**. Or bring your own `.pub` | `[target] ssh_public_key_file` (`""` = the generated key) |
| Your public IP (only if you want a public IP) | ask your ISP / a "what is my IP" site, use `x.x.x.x/32` | `[network] ssh_source_cidr` |

## 2. IAM
Create a dedicated group/user and the policy from `IAM_POLICY_GUIDE.md`. For a **watch-only trial, leave out the LaunchInstance statements.**

## 3. Install
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.lock && pip install --no-deps -e .
cp config.example.toml config.toml   # edit with the values from step 1; set acknowledged = true only after checking the numbers
```

## 4. Commands, in this order — and what to expect
| # | Command | Good result | Stop and look if… |
|---|---|---|---|
| 0 | `a1hunter keygen` (once; skip if you use your own `.pub`) | prints the key **path** + fingerprint, never the private key — copy the private key to your computer now | `Refusing to overwrite` = a key already exists (fine, keep it) |
| 1 | `a1hunter doctor` | all `[ok]`, clock skew under 30 s | `FAIL` on key permissions (`chmod 600`), skew ≥ 30 s (fix your clock first), 401/403 |
| 2 | `a1hunter discover` | your instances/volumes listed, "NOT inspectable: none" | any compartment not inspectable → grant read access |
| 3 | `a1hunter plan` | `STATUS: READY` and a PLAN HASH | any `[BLOCK]` — fix it yourself, then `plan` again |
| 4 | `a1hunter check` | `Verdict: OUT_OF_HOST_CAPACITY` (or `AVAILABLE`) and raw fields printed | `INVALID … does not echo OCPU/memory` → send me this output; do **not** loosen `strict_config_echo` blindly |
| 5 | `a1hunter watch` (leave it running for a day) | a line every ≥ 5 min in `watch.log`; `api-audit.log` contains only `compute.create_compute_capacity_report` | PAUSED, any 429 (the tool then sleeps ≥ 30 min by itself) |
| 6 | `a1hunter status` | shows last result and next permitted request | |

State and logs live in `~/.local/state/oci-a1-hunter/` (`watch.log`, `api-audit.log`, `state.json`, `plan.txt`).

## 5. Only when steps 1–6 were clean
```bash
a1hunter plan                      # note the PLAN HASH again
a1hunter watch --arm-launch        # read the plan, type: ARM <hash>
```
It will make **one** launch attempt per `AVAILABLE` report (max 3 per day, ≥ 15 min apart), then stop by itself on success.

## 6. After the VM exists
`ssh -i <your-private-key> ubuntu@<public-ip>` (Oracle Linux: `opc`). Put real work on it — an idle VM can be reclaimed (all of CPU p95, network and memory under 20 % for 7 days).
Log into the Console from time to time (account inactivity rule). Never delete the tool's `state` before checking `success.json`.

## 7. Emergency brakes (any time)
`a1hunter disarm` (withdraw launch approval, keep watching) · `a1hunter stop` · `a1hunter status` · after an uncertain launch: follow the instructions in `status`, then `a1hunter resolve …`.

## 8. Never
Run two watchers for one tenancy (also not from another laptop) · edit `state.json` by hand · put keys in `config.toml` or Git · ask the tool to delete or resize anything (it cannot).
