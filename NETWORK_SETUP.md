# Network setup

The tool **reuses an existing subnet you name** (`[network] subnet_id`). It never creates, edits or deletes a VCN, subnet, route table,
gateway, security list, NSG or IP. `plan` only *reads* and reports what is missing; you fix it by hand and re-run `plan`.

## What `plan` checks (read-only)
subnet is `AVAILABLE` and in the home region/AD set · public-IP prohibition on the subnet · route table has `0.0.0.0/0` → an **enabled**
Internet Gateway (needed only if `assign_public_ip = true`) · existing ingress rules for TCP/22 in the subnet's security lists and your NSGs:
a warning if any rule exposes SSH to `0.0.0.0/0`, a **block** if `assign_public_ip = true` and nothing allows your `ssh_source_cidr`.

## Inspecting by hand (Console)
Networking → Virtual cloud networks → your VCN → *Subnets* (public/private) → the subnet → *Route table* and *Security lists*.
Compare with the `plan` output (`Subnet`, `default_route_to_igw`, `ssh_cidr_allowed`).

## Manual changes you may be asked to make
| Plan message | What to do | Why | Risk if done wrong |
|---|---|---|---|
| `no_internet_route` | Add a route rule: destination `0.0.0.0/0`, target = your Internet Gateway | public IP traffic needs a route | wrong target breaks the subnet's other VMs |
| `ssh_not_allowed` | Add an **ingress** rule: TCP, destination port 22, source = **your** `/32` | lets you SSH | `0.0.0.0/0` exposes SSH to the world (brute force) |
| `ssh_world_open` (warning) | consider replacing that rule with your CIDR | reduce exposure | locking yourself out of other VMs |

## Public IP
`assign_public_ip = false` (default) gives a private-only VM — **you cannot reach it from the internet**. Use OCI Bastion, a VPN, or another host in the VCN.
`true` requests an *ephemeral* public IPv4 at launch (reserved IPs are never created by this tool). Evidence on cost: Oracle's Always Free page says the
Micro shape "includes one VNIC with one public IP address", Oracle's VCN FAQ says "there is no charge for creating and using VCNs", an Oracle announcement states reserved public IPs
have no charge, and a 2026 reading of the Networking price list found no public-IP row (AWS, Azure and GCP all charge $0.005/h). I could **not** fetch Oracle's current price list myself, so the tool
still asks for `public_ip_cost_ack = true` — look at the *Networking* section of Oracle's price list once, then set it.
**OCI Bastion is free for free and paid accounts** (Oracle's Always Free page, 2026-12-18) — a good way to reach a private-only VM; this tool does not create one.

## If you have no suitable network
Do it manually (not automated by design). A minimal, publicly reachable design:

| Resource | Needed? | Purpose | Notes |
|---|---|---|---|
| VCN `10.0.0.0/16` | yes | container | |
| Regional public subnet `10.0.0.0/24` | yes | where the VM's VNIC lives | regional (not AD-specific) so any AD works |
| Internet Gateway + route `0.0.0.0/0` → IGW | only for a public IP | internet path | |
| Security list/NSG: ingress TCP/22 from **your** CIDR, egress all | yes | SSH + updates | no other ports |
| NAT gateway, load balancer, reserved IP | **no** | — | not needed; NAT gateways were reported removed from the free tier — avoid |
| Bastion | optional | SSH to a private-only VM | free per Oracle; create it yourself in the Console if you choose `assign_public_ip = false` |

Beware: the Console's *"Create VCN with Internet Connectivity"* wizard also creates a **private subnet, NAT gateway and service gateway**. Prefer creating the
VCN, subnet and Internet Gateway individually, or inspect what the wizard made and decide yourself what to remove — this tool will never delete it for you.
Costs: Oracle's VCN FAQ says there is no charge for creating and using VCNs. Free Tier tenancies (no paid account, no trial credits) can have **at most 2 VCNs** (Always Free page) — reuse an existing one if you can.
