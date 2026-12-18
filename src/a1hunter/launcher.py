"""One logical launch, with a persisted intent, an idempotency token and an uncertain-outcome stop."""
from __future__ import annotations

import enum
import json
import uuid
from pathlib import Path

import oci

from . import planner
from .config import Settings
from .gate import ApiGate, CooldownActive, Throttled, is_throttle
from .state import Store

M = oci.core.models
TRACK_INTERVAL, TRACK_POLLS = 60, 30            # <= 30 get_instance calls after a successful launch


class Outcome(str, enum.Enum):
    SUCCESS = "success"
    NO_CAPACITY = "no_capacity"      # definite: nothing was created
    REJECTED = "rejected"            # definite 4xx: auth/permission/limit/bad request. STOP.
    THROTTLED = "throttled"          # 429: rejected before processing; verify then continue
    UNCERTAIN = "uncertain"          # may or may not have been created. STOP until a human verifies.


def classify_launch_error(e: BaseException) -> Outcome:
    if isinstance(e, Throttled):
        return Outcome.THROTTLED
    if isinstance(e, oci.exceptions.ServiceError):
        if is_throttle(e):
            return Outcome.THROTTLED
        msg = (e.message or "").lower()
        if "out of host capacity" in msg or "out of capacity" in msg:
            return Outcome.NO_CAPACITY
        if 400 <= e.status < 500 and e.status not in (408, 409):
            return Outcome.REJECTED
        return Outcome.UNCERTAIN              # 5xx without a capacity message, 408, 409 ...
    return Outcome.UNCERTAIN                  # timeouts, dropped connections, anything unknown


def build_details(settings: Settings, disc: dict, ad: str, intent_id: str):
    t, n = settings.target, settings.network
    key, err = planner.read_ssh_key(t.ssh_public_key_file)
    if err:
        raise ValueError(err)
    return M.LaunchInstanceDetails(
        availability_domain=ad, compartment_id=t.compartment_id, display_name=t.display_name, shape=t.shape,
        shape_config=M.LaunchInstanceShapeConfigDetails(ocpus=float(t.ocpus), memory_in_gbs=float(t.memory_gb)),
        source_details=M.InstanceSourceViaImageDetails(image_id=disc["image"]["id"], boot_volume_size_in_gbs=t.boot_volume_gb),
        create_vnic_details=M.CreateVnicDetails(subnet_id=n.subnet_id, assign_public_ip=n.assign_public_ip,
                                                nsg_ids=n.nsg_ids or None),
        metadata={"ssh_authorized_keys": key},
        freeform_tags={"created-by": "oci-a1-hunter", "intent-id": intent_id},
    )


class Launcher:
    def __init__(self, settings: Settings, clients, gate: ApiGate, store: Store, log=print):
        self.s, self.c, self.gate, self.store, self.log = settings, clients, gate, store, log

    # ---- guards -----------------------------------------------------------------------------
    def can_attempt(self) -> tuple[bool, str]:
        st = self.store.s
        if st["pause"]:
            return False, "paused"
        if not st["armed"]:
            return False, "launch not armed (watch-only)"
        if st["launch"]["state"] not in ("none", "failed_definite"):
            return False, f"launch state is '{st['launch']['state']}' (must be resolved first)"
        if self.store.launches_last_24h() >= self.s.watch.max_launch_attempts_per_day:
            return False, "daily launch-attempt cap reached"
        att = st["launch"]["attempts"]
        if att and self.store.clock.wall() - att[-1] < self.s.watch.launch_min_gap_seconds:
            return False, "minimum gap since last launch attempt not reached"
        return True, ""

    # ---- the one launch ---------------------------------------------------------------------
    def attempt(self, ad: str) -> Outcome | None:
        """Called only after a valid AVAILABLE report for `ad`. Returns None if no request was sent."""
        ok, why = self.can_attempt()
        if not ok:
            self.log(f"launch skipped: {why}")
            return None
        if self.store.cooldown_remaining() > 0:
            return None
        # ---- limited final revalidation (re-reads inventory, image, network) -------------------
        disc = planner.discover(self.s, self.c, self.gate)   # Throttled/CooldownActive propagate to the watcher
        plan = planner.make_plan(self.s, disc)
        approved = self.store.s["armed"]["plan_hash"]
        if plan.blocked or plan.plan_hash != approved:
            reasons = [f"{i[1]}: {i[2]}" for i in plan.issues if i[0] == "BLOCK"] or \
                      [f"plan changed since approval ({approved} -> {plan.plan_hash})"]
            self.store.pause("final revalidation failed; nothing was launched", reasons + ["Run 'plan', review, then re-arm."])
            self.log("PAUSED: final revalidation failed")
            return None
        if ad not in disc["ads"]:
            return None
        # ---- persist intent BEFORE sending ----------------------------------------------------
        intent = {"id": uuid.uuid4().hex, "token": uuid.uuid4().hex, "ad": ad, "plan_hash": plan.plan_hash,
                  "created_at": self.store.clock.wall(),
                  "config": {"shape": self.s.target.shape, "ocpus": self.s.target.ocpus,
                             "memory_gb": self.s.target.memory_gb, "boot_gb": self.s.target.boot_volume_gb,
                             "image_id": disc["image"]["id"], "subnet_id": self.s.network.subnet_id,
                             "compartment_id": self.s.target.compartment_id, "name": self.s.target.display_name}}
        L = self.store.s["launch"]
        L.update(state="intent", intent=intent, request_ids=[], instance_id=None, work_request_id=None)
        L["attempts"] = L["attempts"] + [self.store.clock.wall()]
        self.store.save()
        details = build_details(self.s, disc, ad, intent["id"])
        try:
            resp = self.gate.call("compute.launch_instance", self.c.compute.launch_instance, details,
                                  opc_retry_token=intent["token"])
        except CooldownActive:                     # nothing was sent
            L.update(state="none")
            self.store.save()
            return None
        except BaseException as e:
            return self._after_error(e)
        L.update(state="submitted", instance_id=resp.data.id,
                 request_ids=[resp.headers.get("opc-request-id")], work_request_id=resp.headers.get("opc-work-request-id"))
        self.store.save()
        self.log(f"launch accepted: instance {resp.data.id} is {resp.data.lifecycle_state}")
        self.track()
        return Outcome.SUCCESS

    def _after_error(self, e: BaseException) -> Outcome:
        out = classify_launch_error(e)
        L = self.store.s["launch"]
        rid = getattr(e, "request_id", None)
        L["request_ids"] = [rid] if rid else []
        L["last_error"] = f"{type(e).__name__}: {getattr(e, 'message', e)}"[:300]
        if out is Outcome.NO_CAPACITY:
            L["state"] = "failed_definite"
            self.log("launch failed: out of host capacity (nothing created). Waiting for a new AVAILABLE report.")
        elif out is Outcome.THROTTLED:
            L["state"] = "needs_verify"
            self.log("launch got 429; cooldown applied. Will verify no instance exists before continuing.")
        elif out is Outcome.REJECTED:
            L["state"] = "failed_definite"
            self.store.save()
            self.store.pause(f"LaunchInstance rejected: {L['last_error']}",
                             ["Fix the cause (permissions, limits, quota, bad parameter), run 'plan', then re-arm."])
            return out
        else:
            self.pause_uncertain(f"launch outcome UNCERTAIN ({L['last_error']})")
            return out
        self.store.save()
        return out

    def pause_uncertain(self, why: str) -> None:
        L = self.store.s["launch"]
        L["state"] = "uncertain"
        self.store.save()
        iid = (L.get("intent") or {}).get("id", "?")
        self.store.pause(
            f"{why}. An instance MAY have been created.",
            [f"Open Console > Compute > Instances (compartment {self.s.target.compartment_id}) and look for an instance named "
             f"'{self.s.target.display_name}' with freeform tag intent-id={iid}.",
             "If it exists:      a1hunter resolve --found <instance OCID>",
             "If it does NOT:    a1hunter resolve --not-created   (you will be asked to type a confirmation)",
             "The retry token (see state.json) expires after ~24h and may be invalidated sooner; the tool will NOT reuse it."])

    # ---- verification & tracking ------------------------------------------------------------
    def find_tagged(self, intent_id: str):
        items = self.gate.paged("compute.list_instances", self.c.compute.list_instances,
                                self.s.target.compartment_id, display_name=self.s.target.display_name)
        return next((i for i in items if (i.freeform_tags or {}).get("intent-id") == intent_id), None)

    def verify_after_throttle(self) -> bool:
        """True if monitoring may continue. Read-only."""
        L = self.store.s["launch"]
        found = self.find_tagged(L["intent"]["id"])
        if found is None:
            L["state"] = "failed_definite"
            self.store.save()
            return True
        L.update(state="submitted", instance_id=found.id)
        self.store.save()
        self.log(f"verification found instance {found.id} ({found.lifecycle_state}); tracking it")
        self.track()
        return False

    def track(self) -> None:
        L = self.store.s["launch"]
        iid, clock = L["instance_id"], self.store.clock
        for _ in range(TRACK_POLLS):
            inst = self.gate.call("compute.get_instance", self.c.compute.get_instance, iid).data
            state = inst.lifecycle_state
            if state == "RUNNING":
                return self._succeed(inst)
            if state in ("TERMINATING", "TERMINATED", "STOPPING", "STOPPED"):
                self.store.pause(f"instance {iid} is {state} right after launch", ["Inspect it in the Console. The tool will not relaunch."])
                return
            clock.sleep(TRACK_INTERVAL)
        self.store.pause(f"instance {iid} still not RUNNING after {TRACK_POLLS} checks", ["Check the Console / work request. The tool will not relaunch."])

    def _succeed(self, inst) -> None:
        att = self.gate.paged("compute.list_vnic_attachments", self.c.compute.list_vnic_attachments,
                              self.s.target.compartment_id, instance_id=inst.id)
        priv = pub = None
        if att:
            v = self.gate.call("network.get_vnic", self.c.net.get_vnic, att[0].vnic_id).data
            priv, pub = v.private_ip, v.public_ip
        info = {"instance_id": inst.id, "name": inst.display_name, "ad": inst.availability_domain, "state": inst.lifecycle_state,
                "shape": inst.shape, "ocpus": inst.shape_config.ocpus, "memory_gb": inst.shape_config.memory_in_gbs,
                "private_ip": priv, "public_ip": pub, "time": self.store.clock.wall()}
        L = self.store.s["launch"]
        L["state"] = "succeeded"
        self.store.s["success"] = info
        self.store.s["armed"] = None
        self.store.save()
        p = Path(self.store.dir) / "success.json"
        p.write_text(json.dumps(info, indent=2))
        p.chmod(0o600)
        self.log(f"SUCCESS: {inst.id} RUNNING  private={priv} public={pub}. Monitoring stopped and launch disarmed.")
