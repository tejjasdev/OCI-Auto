"""Preflight: read-only discovery -> Discovery dict -> Plan (issues + plan hash + human report)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import oci

from . import inventory, network, sshkeys
from .config import A1_SHAPE, Settings
from .gate import ApiGate
from .hostcheck import detect_host

BLOCK, WARN, INFO = "BLOCK", "WARN", "INFO"


@dataclass
class Plan:
    issues: list[tuple]            # (level, code, message, action)
    plan_hash: str
    facts: dict

    @property
    def blocked(self) -> bool:
        return any(i[0] == BLOCK for i in self.issues)


def read_ssh_key(path: str) -> tuple[str | None, str | None]:
    """Returns (public_key_text, error)."""
    try:
        text = Path(path).expanduser().read_text().strip()
    except OSError as e:
        return None, f"cannot read ssh_public_key_file: {e}"
    if "PRIVATE KEY" in text:
        return None, "ssh_public_key_file contains a PRIVATE key. Point it at the .pub file; never put private keys here."
    if not text.startswith(("ssh-", "ecdsa-", "sk-")):
        return None, "ssh_public_key_file does not look like an OpenSSH public key"
    keys = [(n, ln.strip()) for n, ln in enumerate(text.splitlines(), 1) if ln.strip() and not ln.lstrip().startswith("#")]
    if not keys:
        return None, "ssh_public_key_file contains no key"
    for n, line in keys:                      # a file may hold several keys; a broken one must not slip through
        problem = sshkeys.validate_public_line(line)
        if problem:
            return None, f"ssh public key problem (line {n}): {problem}"
    return text, None


def _image_ok(img, boot_gb: int) -> list[str]:
    bad = []
    name = (img.display_name or "").lower()
    if img.lifecycle_state != "AVAILABLE":
        bad.append(f"image is {img.lifecycle_state}")
    if "aarch64" not in name and "arm64" not in name:
        bad.append(f"image name '{img.display_name}' does not look aarch64/arm64")
    if img.size_in_mbs and img.size_in_mbs / 1024 > boot_gb:
        bad.append(f"image needs {img.size_in_mbs/1024:.0f} GB but boot volume is {boot_gb} GB")
    return bad


def discover(settings: Settings, clients, gate: ApiGate, image_id: str | None = None) -> dict:
    """`image_id` pins the image approved earlier, so a newer platform image never invalidates an approval."""
    t, n, clock = settings.target, settings.network, gate.store.clock
    d: dict = {"created_at": clock.wall(), "region": clients.region, "tenancy": clients.tenancy, "issues": []}
    add = lambda *i: d["issues"].append(list(i))  # noqa: E731

    ten = gate.call("identity.get_tenancy", clients.identity.get_tenancy, clients.tenancy).data
    subs = gate.paged("identity.list_region_subscriptions", clients.identity.list_region_subscriptions, clients.tenancy)
    home = next((s.region_name for s in subs if s.is_home_region), None)
    d.update(tenancy_name=ten.name, home_region=home)
    if home is None:
        add(BLOCK, "home_unknown", "could not determine the tenancy home region", "Check IAM permission to read region subscriptions.")
    elif home != clients.region:
        add(BLOCK, "not_home_region", f"your OCI profile region is {clients.region} but the home region is {home}",
            "Always Free A1 and Always Free volumes exist only in the home region. Use a profile for the home region.")

    if home == "ap-chuncheon-1":
        add(WARN, "chuncheon_a1", "Oracle's Always Free page lists South Korea North (Chuncheon) as an exception for Ampere A1 placement",
            "Check in the Console that VM.Standard.A1.Flex can be created in your home region before waiting for capacity.")

    ads = [a.name for a in gate.paged("identity.list_availability_domains", clients.identity.list_availability_domains, clients.tenancy)]
    d["all_ads"] = ads
    wanted = t.availability_domains or ads
    unknown = [a for a in wanted if a not in ads]
    if unknown:
        add(BLOCK, "bad_ad", f"availability_domains not found in {clients.region}: {unknown}", f"Valid names: {ads}")
    d["ads"] = [a for a in wanted if a in ads]

    inv = inventory.collect(gate, clients, clients.tenancy, ads, pace=settings.watch.discovery_pace_seconds)
    d["inventory"] = {
        "compartments": inv.compartments, "uninspectable": inv.uninspectable,
        "a1_ocpus": inv.a1.ocpus, "a1_memory_gb": inv.a1.memory_gb, "a1_instances": inv.a1.instances,
        "a1_unknown": inv.a1.unknown, "boot_gb": inv.boot_gb, "block_gb": inv.block_gb, "volumes": inv.volumes,
    }

    host = detect_host()
    d["host"] = host
    if host and host["instance_id"] and host["instance_id"] not in inv.instance_ids:
        add(BLOCK, "host_not_in_inventory",
            "this machine is an OCI instance that did not appear in the inventory (incomplete visibility)",
            "Grant read access to the compartment that holds this host, then re-run.")

    d["limits"] = {}
    for ad in d["ads"]:
        row = {}
        for key, lim in (("cores", "standard-a1-core-count"), ("memory", "standard-a1-memory-count")):
            try:
                r = gate.call("limits.get_resource_availability", clients.limits.get_resource_availability,
                              "compute", lim, clients.tenancy, availability_domain=ad).data
                row[key] = {"available": r.available, "used": r.used}
            except oci.exceptions.ServiceError as e:
                if e.status == 429:
                    raise
                row[key] = {"error": f"HTTP {e.status} {e.code}"}
        d["limits"][ad] = row

    d["limits_regional"] = {}          # tenancy-wide variants named in an Oracle community error message (not in the docs I fetched)
    for key, lim in (("cores", "standard-a1-core-regional-count"), ("memory", "standard-a1-memory-regional-count")):
        try:
            r = gate.call("limits.get_resource_availability", clients.limits.get_resource_availability,
                          "compute", lim, clients.tenancy).data
            d["limits_regional"][key] = {"available": r.available, "used": r.used}
        except oci.exceptions.ServiceError as e:
            d["limits_regional"][key] = {"error": f"HTTP {e.status} {e.code}"}     # 404 = "not supported for this limit" per Oracle

    img = None
    pinned = image_id or t.image_id
    if pinned:
        try:
            img = gate.call("compute.get_image", clients.compute.get_image, pinned).data
        except oci.exceptions.ServiceError as e:
            if e.status not in (403, 404):
                raise
            add(BLOCK, "image_gone", f"the chosen/approved image {pinned} is no longer available (HTTP {e.status})",
                "Run 'plan' again to pick the current image, review it, and re-arm.")
        if img is not None:
            compat = gate.paged("compute.list_images", clients.compute.list_images, clients.tenancy,
                                operating_system=img.operating_system, operating_system_version=img.operating_system_version,
                                shape=A1_SHAPE)
            if img.id not in {i.id for i in compat}:
                add(BLOCK, "image_incompatible", "the chosen image is not listed as compatible with VM.Standard.A1.Flex", "Pick an aarch64 platform image.")
            if img.compartment_id is not None:
                add(WARN, "custom_image", "image is a custom image, not an Oracle platform image: Always Free eligibility NOT verified", "Verify in the Console.")
    else:
        imgs = gate.paged("compute.list_images", clients.compute.list_images, clients.tenancy,
                          operating_system=t.image_os, operating_system_version=t.image_os_version, shape=A1_SHAPE,
                          sort_by="TIMECREATED", sort_order="DESC", lifecycle_state="AVAILABLE")
        img = next((i for i in imgs if i.compartment_id is None and not _image_ok(i, t.boot_volume_gb)), None)
        if img is None:
            add(BLOCK, "no_image", f"no usable aarch64 platform image for {t.image_os} {t.image_os_version}",
                "Change [target] image_os/image_os_version or set image_id.")
    if img is not None:
        problems = _image_ok(img, t.boot_volume_gb)
        for p in problems:
            add(BLOCK, "image_problem", p, "Choose a different image.")
        d["image"] = {"id": img.id, "name": img.display_name, "os": img.operating_system,
                      "os_version": img.operating_system_version, "size_gb": round((img.size_in_mbs or 0) / 1024, 1)}
    else:
        d["image"] = None

    facts, nissues = network.check(gate, clients, n.subnet_id, n.assign_public_ip, n.ssh_source_cidr, n.nsg_ids)
    d["network"] = facts
    d["issues"] += [list(i) for i in nissues]
    if facts.get("subnet_ad") and d["ads"]:      # AD-specific subnet restricts us to that AD
        d["ads"] = [a for a in d["ads"] if a == facts["subnet_ad"]]
        if not d["ads"]:
            add(BLOCK, "subnet_ad_mismatch", f"subnet lives only in {facts['subnet_ad']}, which is not in your AD selection", "Use a regional subnet or adjust availability_domains.")

    pub = settings.ssh_pub_path
    key, err = read_ssh_key(str(pub))
    if err:
        add(BLOCK, "ssh_key", err, "Run 'a1hunter keygen' (or set [target] ssh_public_key_file to your own .pub file).")
    priv = pub.with_suffix("") if pub.suffix == ".pub" else None
    d["ssh"] = {"path": str(pub), "managed": pub.parent == settings.state_dir / "ssh",
                "private_path": str(priv) if priv else None, "private_exists": bool(priv and priv.exists()),
                "fingerprint": sshkeys.fingerprint(key) if key else None}
    d["ssh_key_sha256"] = hashlib.sha256(key.encode()).hexdigest() if key else None
    return d


def ssh_state_token(settings: Settings) -> str:
    """Local facts about the SSH key (content + whether the private half exists). They are re-read from disk, never from a
    reused discovery, so fixing the key is seen by the very next 'plan'."""
    pub = settings.ssh_pub_path
    try:
        content = hashlib.sha256(pub.read_bytes()).hexdigest()
    except OSError:
        content = None
    priv = pub.with_suffix("") if pub.suffix == ".pub" else None
    return f"{content}:{bool(priv and priv.exists())}"


def inputs_hash(settings: Settings) -> str:
    """Everything that changes what OCI must be asked (not the entitlement/watch numbers). Lets 'plan' reuse a fresh discovery."""
    t, n = settings.target, settings.network
    core = {"target": [t.compartment_id, t.shape, t.ocpus, t.memory_gb, t.boot_volume_gb, t.image_id, t.image_os,
                       t.image_os_version, t.ssh_public_key_file, sorted(t.availability_domains), t.display_name],
            "network": [n.subnet_id, n.assign_public_ip, n.ssh_source_cidr, sorted(n.nsg_ids)], "oci": [settings.oci.auth, settings.oci.profile], "ssh": ssh_state_token(settings)}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


def plan_hash(settings: Settings, d: dict) -> str:
    t, n, e = settings.target, settings.network, settings.entitlement
    core = {"entitlement": [e.account_type, e.a1_ocpu_limit, e.a1_memory_gb_limit, e.storage_gb_limit,
                            e.acknowledged, sorted(e.accepted_uninspectable)],
            "region": d.get("region"), "tenancy": d.get("tenancy"), "ads": d.get("ads"), "shape": t.shape,
            "ocpus": t.ocpus, "memory_gb": t.memory_gb, "boot_gb": t.boot_volume_gb,
            "image": (d.get("image") or {}).get("id"), "subnet": n.subnet_id, "compartment": t.compartment_id,
            "public_ip": n.assign_public_ip, "nsgs": sorted(n.nsg_ids), "name": t.display_name,
            "ssh_sha256": d.get("ssh_key_sha256")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


def make_plan(settings: Settings, d: dict) -> Plan:
    t, e = settings.target, settings.entitlement
    issues = [tuple(i) for i in d.get("issues", [])]
    add = lambda *i: issues.append(tuple(i))  # noqa: E731
    inv = d["inventory"]

    if not e.acknowledged or e.account_type == "unknown":
        add(BLOCK, "entitlement_unverified",
            "billing/entitlement not confirmed: [entitlement] account_type is 'unknown' or acknowledged=false",
            "Open OCI Console > Governance > Limits, Quotas and Usage and Billing; set the real account_type and your real allowance, then acknowledged=true. The tool cannot determine this reliably via API.")
    ssh = d.get("ssh") or {}
    if ssh.get("managed") and not ssh.get("private_exists"):
        add(BLOCK, "ssh_private_missing", f"the generated public key {ssh['path']} has no private key next to it: nobody could log in to the new VM",
            "Oracle cannot recover a lost private key. Restore the private key file, or delete the .pub and run 'a1hunter keygen' again.")
    elif ssh.get("managed"):
        add(INFO, "ssh_key_backup", f"SSH key made by this tool ({ssh['fingerprint']}); private key: {ssh['private_path']}. Oracle cannot recover a lost "
            "private key (the only remedy is a NEW VM), so copy it off this server now (scp) and keep it safe.", "")
    elif ssh.get("fingerprint"):
        add(INFO, "ssh_key_user", f"SSH key {ssh['fingerprint']}: make sure you hold the matching private key — Oracle cannot recover it.", "")
    for c in inv["uninspectable"]:
        if c["id"] not in e.accepted_uninspectable:
            add(BLOCK, "uninspectable", f"cannot inspect compartment '{c['name']}' ({c['id']}): {c['why']}",
                "Grant inspect/read access, or (only if you KNOW it holds no A1/volumes) list its OCID in [entitlement] accepted_uninspectable.")
    if inv["a1_unknown"]:
        add(BLOCK, "a1_size_unknown", f"A1 instances with unreadable OCPU/memory: {inv['a1_unknown']}", "Fix read permissions.")

    need_o, need_m = t.ocpus, t.memory_gb
    left_o, left_m = e.a1_ocpu_limit - inv["a1_ocpus"], e.a1_memory_gb_limit - inv["a1_memory_gb"]
    if need_o > left_o + 1e-9 or need_m > left_m + 1e-9:
        add(BLOCK, "a1_over_allowance",
            f"A1 would exceed your declared allowance: in use {inv['a1_ocpus']:g} OCPU / {inv['a1_memory_gb']:g} GB, "
            f"allowance {e.a1_ocpu_limit:g} / {e.a1_memory_gb_limit:g}, requested {need_o:g} / {need_m:g} "
            f"(shortfall {max(0, need_o-left_o):g} OCPU, {max(0, need_m-left_m):g} GB)",
            "Not changed automatically. Free allowance yourself or lower the target; this tool never stops/resizes/deletes instances.")
    used_s = inv["boot_gb"] + inv["block_gb"]
    if used_s + t.boot_volume_gb > e.storage_gb_limit:
        add(BLOCK, "storage_over_allowance",
            f"storage would exceed the allowance: in use {used_s} GB (boot {inv['boot_gb']} + block {inv['block_gb']}), "
            f"allowance {e.storage_gb_limit} GB, requested {t.boot_volume_gb} GB "
            f"(shortfall {used_s + t.boot_volume_gb - e.storage_gb_limit} GB)",
            "The boot volume size is NOT reduced automatically. Free storage yourself or change boot_volume_gb.")
    for ad, row in d.get("limits", {}).items():
        c, m = row.get("cores", {}), row.get("memory", {})
        if "error" in c or "error" in m:
            add(WARN, "limits_unverified", f"Limits API cross-check unavailable for {ad} ({c.get('error') or m.get('error')})", "Manual numbers above still apply.")
        elif (c["available"] is not None and c["available"] < need_o) or (m["available"] is not None and m["available"] < need_m):
            add(BLOCK, "limits_insufficient", f"Limits API says only {c['available']} cores / {m['available']} GB available in {ad}", "Resolve in the Console (Limits, Quotas and Usage).")
    reg = d.get("limits_regional", {})
    rc, rm = reg.get("cores", {}), reg.get("memory", {})
    if rc or rm:
        if "error" in rc or "error" in rm:
            add(WARN, "limits_regional_unverified", f"regional Limits cross-check unavailable ({rc.get('error') or rm.get('error')})", "The AD-level and manual numbers still apply.")
        elif (rc.get("available") is not None and rc["available"] < need_o) or (rm.get("available") is not None and rm["available"] < need_m):
            add(BLOCK, "limits_insufficient", f"regional Limits API says only {rc.get('available')} cores / {rm.get('available')} GB available", "Resolve in the Console (Limits, Quotas and Usage).")
    if e.account_type in ("payg", "trial"):
        add(INFO, "billing_paid_account",
            f"{e.account_type} account: usage above the free monthly allowance is billable. This plan stays within the allowance you declared; confirm it matches Oracle's current terms.", "")
    if e.account_type == "always_free":
        add(INFO, "always_free_overage",
            "On Always Free tenancies Oracle states that exceeding the A1 allowance disables ALL A1 instances (later deleted). The budget check above exists to prevent that.", "")
    if not settings.network.assign_public_ip:
        pass  # INFO already added by network.check
    add(WARN, "idle_reclamation",
        "Oracle may reclaim idle Always Free instances (7 days of CPU p95, network and A1 memory all under the documented threshold, currently 20%). This tool never fakes load. Use the VPS for real work or accept the risk.", "")
    add(INFO, "no_reservation", "A capacity report is a point-in-time signal, not a reservation. The launch can still fail.", "")

    return Plan(issues, plan_hash(settings, d), {
        "region": d["region"], "home_region": d["home_region"], "ads": d["ads"], "image": d["image"]})


def render_plan(settings: Settings, d: dict, p: Plan) -> str:
    t, n, e = settings.target, settings.network, settings.entitlement
    inv = d["inventory"]
    L = ["=" * 72, "PLAN (read-only; nothing has been created)", "=" * 72,
         f"Region / home region   : {d['region']} / {d['home_region']}",
         f"Availability domains   : {', '.join(d['ads']) or '-'}  (checked round-robin, one request per interval)",
         f"Shape / size           : {t.shape}  {t.ocpus:g} OCPU / {t.memory_gb:g} GB RAM",
         f"Boot volume            : {t.boot_volume_gb} GB (NOT an extra data disk)",
         f"Image                  : {(d['image'] or {}).get('name', '-')}",
         f"Instance compartment   : {t.compartment_id}",
         f"Subnet                 : {d['network'].get('subnet_name')} ({n.subnet_id})",
         f"Public IP              : {'YES (ephemeral; cost acknowledged by you)' if n.assign_public_ip else 'no'}",
         f"SSH source CIDR        : {n.ssh_source_cidr or '-'}",
         f"A1 in use              : {inv['a1_ocpus']:g} OCPU / {inv['a1_memory_gb']:g} GB  in {len(inv['a1_instances'])} instance(s)",
         f"Declared allowance     : {e.a1_ocpu_limit:g} OCPU / {e.a1_memory_gb_limit:g} GB / {e.storage_gb_limit} GB storage  [{e.account_type}, acknowledged={e.acknowledged}]",
         f"Storage in use         : {inv['boot_gb']} boot + {inv['block_gb']} block = {inv['boot_gb'] + inv['block_gb']} GB",
         f"Compartments inspected : {len(inv['compartments'])}   not inspectable: {len(inv['uninspectable'])}",
         f"Running on OCI host    : {d['host'] or 'no / unknown'}", ""]
    for level in (BLOCK, WARN, INFO):
        for lv, code, msg, action in p.issues:
            if lv == level:
                L.append(f"[{lv}] {code}: {msg}")
                if action:
                    L.append(f"        -> {action}")
    L += ["", f"PLAN HASH: {p.plan_hash}",
          "STATUS   : " + ("BLOCKED - fix the [BLOCK] items above, then run 'plan' again" if p.blocked
                           else "READY - review everything above. Approve with:  watch --arm-launch --approve-plan-hash " + p.plan_hash)]
    return "\n".join(L)
