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
`true` requests an *ephemeral* public IPv4 at launch (reserved IPs are never created by this tool). I could not confirm Oracle's current public-IPv4 pricing from an
authoritative page: check Oracle's price list/Always Free page yourself, then set `public_ip_cost_ack = true`. A Bastion also has its own pricing/limits to verify.

## If you have no suitable network
Do it manually (not automated by design). A minimal, publicly reachable design:

| Resource | Needed? | Purpose | Notes |
|---|---|---|---|
| VCN `10.0.0.0/16` | yes | container | |
| Regional public subnet `10.0.0.0/24` | yes | where the VM's VNIC lives | regional (not AD-specific) so any AD works |
| Internet Gateway + route `0.0.0.0/0` → IGW | only for a public IP | internet path | |
| Security list/NSG: ingress TCP/22 from **your** CIDR, egress all | yes | SSH + updates | no other ports |
| NAT gateway, load balancer, reserved IP, Bastion | **no** | — | potentially billable; community reports say NAT gateways were removed from the free tier |

Beware: the Console's *"Create VCN with Internet Connectivity"* wizard also creates a **private subnet, NAT gateway and service gateway**. Prefer creating the
VCN, subnet and Internet Gateway individually, or inspect what the wizard made and decide yourself what to remove — this tool will never delete it for you.
Costs of VCN/subnet/IGW/route tables/security lists: believed to be free but **not verified here** — confirm on Oracle's pricing page before creating.
