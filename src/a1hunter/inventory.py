"""Read-only inventory of A1 usage and boot/block storage across ALL active compartments.

Conservative interpretation (documented in RISK_REGISTER.md):
  * every non-TERMINATED instance counts, including STOPPED ones (Oracle's rules for stopped A1 flex
    instances were not verifiable from official sources, so we assume they still consume allowance);
  * every non-TERMINATED boot/block volume counts, including volumes left behind by terminated instances;
  * a compartment we cannot inspect is NEVER assumed empty.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import oci

from .config import A1_SHAPE
from .gate import ApiGate

DENIED = {403, 404}      # 404 == "does not exist OR you may not see it" in OCI. 401 (bad credentials) is NOT a per-compartment fact


@dataclass
class Usage:
    ocpus: float = 0.0
    memory_gb: float = 0.0
    instances: list[dict] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)   # A1 instances whose size we could not read


@dataclass
class Inventory:
    compartments: list[dict] = field(default_factory=list)       # {"id","name"}
    uninspectable: list[dict] = field(default_factory=list)      # {"id","name","why"}
    a1: Usage = field(default_factory=Usage)
    boot_gb: int = 0
    block_gb: int = 0
    volumes: list[dict] = field(default_factory=list)
    instance_ids: set[str] = field(default_factory=set)

    @property
    def storage_gb(self) -> int:
        return self.boot_gb + self.block_gb


def a1_usage(instances) -> Usage:
    u = Usage()
    for i in instances:
        if i.lifecycle_state == "TERMINATED" or i.shape != A1_SHAPE:
            continue
        sc = getattr(i, "shape_config", None)
        if sc is None or sc.ocpus is None or sc.memory_in_gbs is None:
            u.unknown.append(i.id)
            continue
        u.ocpus += float(sc.ocpus)
        u.memory_gb += float(sc.memory_in_gbs)
        u.instances.append({"id": i.id, "name": i.display_name, "state": i.lifecycle_state,
                            "ocpus": sc.ocpus, "memory_gb": sc.memory_in_gbs,
                            "compartment_id": i.compartment_id})
    return u


def storage_gb(volumes, kind: str) -> tuple[int, list[dict]]:
    total, items = 0, []
    for v in volumes:
        if v.lifecycle_state == "TERMINATED":
            continue
        total += int(v.size_in_gbs or 0)
        items.append({"id": v.id, "name": v.display_name, "kind": kind, "state": v.lifecycle_state,
                      "size_gb": int(v.size_in_gbs or 0), "compartment_id": v.compartment_id})
    return total, items


def collect(gate: ApiGate, clients, tenancy: str, ad_names: list[str], pace: float = 0.3) -> Inventory:
    clock = gate.store.clock
    inv = Inventory()
    subs = gate.paged("identity.list_compartments", clients.identity.list_compartments, tenancy,
                      compartment_id_in_subtree=True, access_level="ANY", lifecycle_state="ACTIVE")
    comps = [{"id": tenancy, "name": "<root>"}] + [{"id": c.id, "name": c.name} for c in subs]
    all_instances = []
    for c in comps:
        failed = None
        try:
            clock.sleep(pace)
            ins = gate.paged("compute.list_instances", clients.compute.list_instances, c["id"])
            all_instances += ins
            inv.instance_ids |= {i.id for i in ins}
            clock.sleep(pace)
            vols = gate.paged("blockstorage.list_volumes", clients.block.list_volumes, c["id"])
            gb, items = storage_gb(vols, "block")
            inv.block_gb += gb
            inv.volumes += items
            for ad in ad_names:
                clock.sleep(pace)
                bvs = gate.paged("blockstorage.list_boot_volumes", clients.block.list_boot_volumes, ad, c["id"])
                gb, items = storage_gb(bvs, "boot")
                inv.boot_gb += gb
                inv.volumes += items
        except oci.exceptions.ServiceError as e:
            if e.status in DENIED:
                failed = f"HTTP {e.status} {e.code}"
            else:
                raise
        (inv.uninspectable if failed else inv.compartments).append(
            {**c, "why": failed} if failed else c)
    inv.a1 = a1_usage(all_instances)
    return inv
