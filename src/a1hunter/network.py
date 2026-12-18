"""Read-only suitability checks for an EXISTING subnet. This module never creates or modifies anything."""
from __future__ import annotations

import ipaddress

from .gate import ApiGate


def _net(s):
    try:
        return ipaddress.ip_network(s, strict=False)
    except (ValueError, TypeError):
        return None


def rule_allows_ssh(protocol, tcp_options, source) -> bool:
    if str(protocol) not in ("6", "all"):
        return False
    if str(protocol) == "6" and tcp_options is not None:
        pr = getattr(tcp_options, "destination_port_range", None)
        if pr is not None and not (pr.min <= 22 <= pr.max):
            return False
    return _net(source) is not None


def ssh_exposure(rules, allowed_cidr: str | None) -> tuple[bool, bool]:
    """(open_to_world, covers_allowed_cidr) from ingress rules given as (protocol, tcp_options, source)."""
    world = covered = False
    want = _net(allowed_cidr) if allowed_cidr else None
    for proto, tcp, src in rules:
        if not rule_allows_ssh(proto, tcp, src):
            continue
        n = _net(src)
        if n.prefixlen == 0:
            world = True
        if want is not None and n.version == want.version and want.subnet_of(n):
            covered = True
    return world, covered


def check(gate: ApiGate, clients, subnet_id: str, assign_public_ip: bool, ssh_cidr: str, nsg_ids: list[str]):
    """Returns (facts, issues) where issues are (level, code, message, action)."""
    facts, issues = {}, []
    sn = gate.call("network.get_subnet", clients.net.get_subnet, subnet_id).data
    facts.update(subnet_id=sn.id, subnet_name=sn.display_name, vcn_id=sn.vcn_id, subnet_state=sn.lifecycle_state,
                 subnet_ad=sn.availability_domain, subnet_cidr=sn.cidr_block,
                 prohibit_public_ip=bool(sn.prohibit_public_ip_on_vnic))
    if sn.lifecycle_state != "AVAILABLE":
        issues.append(("BLOCK", "subnet_state", f"subnet is {sn.lifecycle_state}, not AVAILABLE", "Fix or choose another subnet."))
        return facts, issues
    if assign_public_ip and sn.prohibit_public_ip_on_vnic:
        issues.append(("BLOCK", "subnet_private", "subnet prohibits public IPs but assign_public_ip=true",
                       "Choose a public subnet or set assign_public_ip=false."))
    # route table: default route to an Internet Gateway?
    rt = gate.call("network.get_route_table", clients.net.get_route_table, sn.route_table_id).data
    igw_id = next((r.network_entity_id for r in rt.route_rules
                   if r.destination in ("0.0.0.0/0",) and str(r.network_entity_id).startswith("ocid1.internetgateway")), None)
    facts["default_route_to_igw"] = bool(igw_id)
    if igw_id:
        igw = gate.call("network.get_internet_gateway", clients.net.get_internet_gateway, igw_id).data
        facts["igw_enabled"] = bool(igw.is_enabled) and igw.lifecycle_state == "AVAILABLE"
    if assign_public_ip and not (igw_id and facts.get("igw_enabled")):
        issues.append(("BLOCK", "no_internet_route",
                       "subnet route table has no enabled default route (0.0.0.0/0) to an Internet Gateway",
                       "In the Console add the route yourself (see NETWORK_SETUP.md); this tool never edits route tables."))
    # SSH ingress (security lists + NSGs), report only
    rules = []
    for sl_id in sn.security_list_ids or []:
        sl = gate.call("network.get_security_list", clients.net.get_security_list, sl_id).data
        rules += [(r.protocol, r.tcp_options, r.source) for r in sl.ingress_security_rules]
    for nsg_id in nsg_ids:
        nsg = gate.call("network.get_nsg", clients.net.get_network_security_group, nsg_id).data
        if nsg.lifecycle_state != "AVAILABLE" or nsg.vcn_id != sn.vcn_id:
            issues.append(("BLOCK", "nsg_invalid", f"NSG {nsg_id} is not AVAILABLE or belongs to another VCN", "Fix nsg_ids."))
            continue
        for r in gate.paged("network.list_nsg_rules", clients.net.list_network_security_group_security_rules, nsg_id):
            if r.direction == "INGRESS":
                rules.append((r.protocol, r.tcp_options, r.source))
    world, covered = ssh_exposure(rules, ssh_cidr or None)
    facts.update(ssh_open_to_world=world, ssh_cidr_allowed=covered)
    if world:
        issues.append(("WARN", "ssh_world_open",
                       "an EXISTING rule allows SSH (22) from 0.0.0.0/0. This tool will not change it.",
                       "Consider tightening it yourself in the Console."))
    if assign_public_ip and ssh_cidr and not covered:
        issues.append(("BLOCK", "ssh_not_allowed",
                       f"no existing ingress rule allows TCP/22 from {ssh_cidr}",
                       "Add that ingress rule yourself (security list or NSG). This tool never edits firewalls."))
    if not assign_public_ip:
        issues.append(("INFO", "private_only",
                       "assign_public_ip=false: the VM will have no internet-reachable address.",
                       "Plan how you will reach it (OCI Bastion, VPN, or another host in the VCN). See NETWORK_SETUP.md."))
    return facts, issues
