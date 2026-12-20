# Setup guide for an AI agent (e.g. Hermes) — install a1hunter as a daemon on the existing OCI server

You are setting up a tool that, once armed, creates ONE real VM in the user's Oracle account. Read the rules first.

## Rules (non-negotiable)
1. **Never print, `cat`, copy into chat, or log a private key** — not `…/ssh/oci-a1`, not anything under `~/.oci/`. The tool never prints it either. Your transcript is not a safe place for it.
2. **Never arm the launch (`--arm-launch`) on your own.** Show the user the *complete* output of `a1hunter plan` and wait for an explicit "yes, launch" in this chat.
3. If any command prints `BLOCK`, `PAUSED`, `Refusing`, `COOLDOWN`, `THROTTLED` or exits non-zero: **stop, show the exact message to the user, do not work around it.** Never edit `state.json`, never delete the state directory, never lower `capacity_poll_interval_seconds` (300) or `throttle_cooldown_seconds` (1800) — the tool refuses lower values anyway.
4. Run **one** watcher only. Never start a second one (another terminal, another machine, Docker + systemd…).
5. Do not create/modify IAM policies, VCNs, instances, volumes or billing yourself. If something in OCI must change, tell the user exactly what and where (the tool's `plan` output says).
6. The tool only ever: reads inventory, asks the Capacity Report API every ≥5 min, and (armed) launches one VM with exactly the configured size. Do not "improve" that.

## 1. Ask the user (and wait for the answers)
| Need | Where the user finds it |
|---|---|
| Is this server an OCI VM? Its **shape** | Console → Compute → Instances. *If it is `VM.Standard.A1.Flex`, its OCPU/RAM count against the free 2 OCPU / 12 GB and the new VM will be blocked — the plan shows the exact shortfall.* |
| Compartment OCID for the new VM (root = tenancy OCID is fine) | Identity → Compartments |
| Subnet OCID to reuse | Networking → VCN → Subnets |
| Public IP wanted? If yes: the user's IP as `x.x.x.x/32` | needed to be reachable; otherwise the VM is private-only |
| A1 / storage limits and account type | Governance → Limits, Quotas and Usage (expect 2 cores / 12 GB / 200 GB on Always Free) |
| Image preference | default: Canonical Ubuntu 24.04 aarch64 (Always Free eligible) |

## 2. The user prepares IAM (you cannot, and must not)
Give the user the **"Instance principals"** section of `IAM_POLICY_GUIDE.md`. Explain: after creating the dynamic group allow **up to one hour**.
For a watch-only trial the LaunchInstance statements can be omitted.

## 3. Install (Linux, systemd)
```bash
sudo useradd --system --create-home --home-dir /var/lib/a1hunter --shell /usr/sbin/nologin a1hunter
sudo install -d -m 755 /opt/a1hunter
sudo git clone https://github.com/tejjasdev/OCI-Auto.git /opt/a1hunter/src      # or copy the project there
git -C /opt/a1hunter/src log -1 --format='%H %an %s'    # show this to the user: it must be the commit they reviewed and merged
sudo python3 -m venv /opt/a1hunter/.venv
sudo /opt/a1hunter/.venv/bin/pip install -r /opt/a1hunter/src/requirements.lock
sudo /opt/a1hunter/.venv/bin/pip install --no-deps /opt/a1hunter/src
sudo install -d -m 750 -o root -g a1hunter /etc/a1hunter
sudo cp /opt/a1hunter/src/config.example.toml /etc/a1hunter/config.toml
sudo chown root:a1hunter /etc/a1hunter/config.toml && sudo chmod 640 /etc/a1hunter/config.toml
```
Edit `/etc/a1hunter/config.toml` with the user's answers (nothing secret goes in it):
```toml
[oci]
auth = "instance_principal"
[target]
compartment_id = "<ocid>"
ssh_public_key_file = ""                       # = the key made by 'keygen' below
[network]
subnet_id = "<ocid>"
assign_public_ip = true                        # only if the user wants it ...
public_ip_cost_ack = true                      # ... and has checked Oracle's current pricing (the tool insists)
ssh_source_cidr = "x.x.x.x/32"                 # the user's IP, never 0.0.0.0/0
[entitlement]
account_type = "always_free"                   # what the user confirmed
acknowledged = true                            # only after the user confirmed the limits
[paths]
state_dir = "/var/lib/a1hunter/state"
```
Helper for every command below: `A='sudo -u a1hunter env A1HUNTER_CONFIG=/etc/a1hunter/config.toml /opt/a1hunter/.venv/bin/a1hunter'`

## 4. Key, then checks (stop at the first problem)
```bash
$A keygen            # prints only the PATH + fingerprint. Tell the user to fetch the private key THEMSELVES from their own computer:
                     #   ssh <user>@<server> 'sudo cat /var/lib/a1hunter/state/ssh/oci-a1' > ~/.ssh/oci-a1 && chmod 600 ~/.ssh/oci-a1
$A doctor            # all [ok]; clock skew < 30 s
$A discover
$A plan              # READY + PLAN HASH.  Show the WHOLE output to the user.
$A check             # one capacity report; show the output (raw fields). 'does not echo OCPU/memory' => report to the user, do NOT loosen settings
```
Ask the user to confirm they **saved the private key** before going further (Oracle cannot recover it; a lost key means a new VM).

## 5. Start the daemon in WATCH-ONLY mode
```bash
sudo cp /opt/a1hunter/src/deploy/a1hunter.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now a1hunter
sleep 900; $A status; sudo tail -n 20 /var/lib/a1hunter/state/watch.log
sudo tail -n 3 /var/lib/a1hunter/state/api-audit.log | cut -d'"' -f6          # the newest calls must all be compute.create_compute_capacity_report
```
Expect one line per ≥5 minutes (`OUT_OF_HOST_CAPACITY` is normal). If it says PAUSED, read the reason to the user.

## 6. Arming — only after the user's explicit "yes"
1. `$A plan` again → show it → user says yes → note the PLAN HASH.
2. `sudo systemctl edit --full a1hunter` → change `ExecStart=… watch` to `ExecStart=… watch --arm-launch --approve-plan-hash <HASH>` → `sudo systemctl restart a1hunter`.
3. `$A status` must say `launch armed: True`.
4. Do **not** run `$A plan` again while armed unless the user wants to re-approve: it re-reads OCI and may produce a new hash (e.g. a newer image) that no longer matches the one in `ExecStart`.
Emergency brake any time: `$A disarm` (withdraw approval, keep watching) or `sudo systemctl stop a1hunter`.

## 7. When it succeeds
The watcher exits by itself (exit 0) after the VM is `RUNNING` and writes `/var/lib/a1hunter/state/success.json` (IPs, `ssh -i … ` hint). Then:
`sudo systemctl disable --now a1hunter` (so nothing re-arms on reboot). Tell the user the IP, the key location, and: *put real work on the VM — an idle Always Free VM can be reclaimed; log into the Console now and then.*
If the watcher says **UNCERTAIN**, do nothing yourself: show the user the instructions from `$A status` (they must look in the Console).

## 8. Report back to the user
Plan output, the first `check` output, a screenshot-free summary of `status`, and anything you were unsure about. Never claim "done" without showing `$A status`.
