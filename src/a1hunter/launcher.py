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
TRANSIENT_HTTP = {404, 408, 500, 502, 503, 504}  # 404 can appear briefly right after a launch (eventual consistency)


class Outcome(str, enum.Enum):
    SUCCESS = "success"
    SUBMITTED = "submitted"          # accepted by OCI but not confirmed RUNNING (tracking paused or interrupted)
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
    key, err = planner.read_ssh_key(str(settings.ssh_pub_path))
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


class RequestMismatch(ValueError):
    pass


def assert_exact_request(details, settings: Settings, disc: dict) -> None:
    """Last line of defence for 'exactly what I configured, not more, not less'. Raises RequestMismatch on ANY deviation."""
    t, n = settings.target, settings.network
    want = {
        "shape": (details.shape, t.shape),
        "ocpus": (float(details.shape_config.ocpus), float(t.ocpus)),
        "memory_gb": (float(details.shape_config.memory_in_gbs), float(t.memory_gb)),
        "boot_volume_gb": (details.source_details.boot_volume_size_in_gbs, t.boot_volume_gb),
        "image_id": (details.source_details.image_id, disc["image"]["id"]),
        "subnet_id": (details.create_vnic_details.subnet_id, n.subnet_id),
        "compartment_id": (details.compartment_id, t.compartment_id),
        "assign_public_ip": (bool(details.create_vnic_details.assign_public_ip), n.assign_public_ip),
        "display_name": (details.display_name, t.display_name),
        "nsg_ids": (sorted(details.create_vnic_details.nsg_ids or []), sorted(n.nsg_ids)),
    }
    diffs = [f"{k}: request has {a!r}, config says {b!r}" for k, (a, b) in want.items() if a != b]
    if not (details.metadata or {}).get("ssh_authorized_keys"):
        diffs.append("ssh_authorized_keys is empty")
    if diffs:
        raise RequestMismatch("; ".join(diffs))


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
        # ---- final revalidation: re-reads inventory, the APPROVED image, network (Throttled/CooldownActive propagate) ----
        approved = self.store.s["armed"]
        disc = planner.discover(self.s, self.c, self.gate, image_id=approved.get("image_id"))
        plan = planner.make_plan(self.s, disc)
        if plan.blocked or plan.plan_hash != approved["plan_hash"]:
            reasons = [f"{i[1]}: {i[2]}" for i in plan.issues if i[0] == "BLOCK"] or \
                      [f"plan changed since approval ({approved['plan_hash']} -> {plan.plan_hash})"]
            self.store.pause("final revalidation failed; nothing was launched", reasons + ["Run 'plan', review, then re-arm."])
            self.log("PAUSED: final revalidation failed")
            return None
        if ad not in disc["ads"]:
            return None
        if self.store.consume_flag("disarm"):           # 'a1hunter disarm' from another terminal
            self.store.disarm()
            self.log("disarm requested: launch cancelled before anything was sent")
            return None
        # ---- build the request BEFORE persisting intent (a bug here must not leave a phantom 'uncertain' launch) ----
        intent_id, token = uuid.uuid4().hex, uuid.uuid4().hex
        details = build_details(self.s, disc, ad, intent_id)
        try:
            assert_exact_request(details, self.s, disc)
        except RequestMismatch as e:
            self.store.pause("refusing to send: the launch request would differ from your approved configuration",
                             [str(e), "Nothing was launched. This should never happen; please report it."])
            self.log("PAUSED: request/config mismatch")
            return None
        now = self.store.clock.wall()
        intent = {"id": intent_id, "token": token, "ad": ad, "plan_hash": plan.plan_hash, "created_at": now,
                  "config": {"shape": self.s.target.shape, "ocpus": self.s.target.ocpus,
                             "memory_gb": self.s.target.memory_gb, "boot_gb": self.s.target.boot_volume_gb,
                             "image_id": disc["image"]["id"], "image_os": disc["image"]["os"], "subnet_id": self.s.network.subnet_id,
                             "compartment_id": self.s.target.compartment_id, "name": self.s.target.display_name}}
        L = self.store.s["launch"]
        L.update(state="intent", intent=intent, request_ids=[], instance_id=None, work_request_id=None, last_error=None)
        L["attempts"] = [t for t in L["attempts"] if t >= now - 86400] + [now]       # trimmed: never grows without bound
        self.store.save()                                                              # <- intent + token are on disk BEFORE the call
        try:
            resp = self.gate.call("compute.launch_instance", self.c.compute.launch_instance, details,
                                  opc_retry_token=token)
        except CooldownActive:                     # nothing was sent
            L.update(state="none")
            L["attempts"].pop()
            self.store.save()
            return None
        except BaseException as e:
            return self._after_error(e)
        L.update(state="submitted", instance_id=resp.data.id,
                 request_ids=[resp.headers.get("opc-request-id")], work_request_id=resp.headers.get("opc-work-request-id"))
        self.store.save()
        self.log(f"launch accepted: instance {resp.data.id} is {resp.data.lifecycle_state}")
        self.track()
        return Outcome.SUCCESS if L["state"] == "succeeded" else Outcome.SUBMITTED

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

    def _ssh_hint(self, public_ip: str | None) -> str | None:
        if not public_ip:
            return None
        os_name = ((self.store.s["launch"].get("intent") or {}).get("config") or {}).get("image_os", "").lower()
        user = "ubuntu" if "ubuntu" in os_name else "opc" if "oracle" in os_name else "<user>"
        pub = self.s.ssh_pub_path
        priv = pub.with_suffix("") if pub.suffix == ".pub" else None
        key = str(priv) if priv and priv.exists() else "<your-private-key>"
        return f"ssh -i {key} {user}@{public_ip}"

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
        """Poll get_instance until RUNNING. Transient errors (404 right after launch, 5xx, network) just cost one poll."""
        L = self.store.s["launch"]
        iid, clock = L["instance_id"], self.store.clock
        last = None
        for _ in range(TRACK_POLLS):
            try:
                inst = self.gate.call("compute.get_instance", self.c.compute.get_instance, iid).data
            except (Throttled, CooldownActive):
                raise                                   # state stays 'submitted'; the watcher resumes tracking after the cooldown
            except oci.exceptions.ServiceError as e:
                if e.status not in TRANSIENT_HTTP:
                    self.store.pause(f"instance {iid} WAS launched but tracking failed: HTTP {e.status} {e.code}",
                                     ["Check the Console. The tool will NOT launch again."])
                    return
                last = f"HTTP {e.status} {e.code}"
                clock.sleep(TRACK_INTERVAL)
                continue
            except OSError as e:                        # includes the SDK's RequestException / ConnectTimeout
                last = type(e).__name__
                clock.sleep(TRACK_INTERVAL)
                continue
            last = inst.lifecycle_state
            if last == "RUNNING":
                return self._succeed(inst)
            if last in ("TERMINATING", "TERMINATED", "STOPPING", "STOPPED"):
                self.store.pause(f"instance {iid} is {last} right after launch", ["Inspect it in the Console. The tool will not relaunch."])
                return
            clock.sleep(TRACK_INTERVAL)
        self.store.pause(f"instance {iid} was launched but is not confirmed RUNNING after {TRACK_POLLS} checks (last: {last})",
                         ["Check the Console / work request. The tool will NOT launch again."])

    def _succeed(self, inst) -> None:
        att = self.gate.paged("compute.list_vnic_attachments", self.c.compute.list_vnic_attachments,
                              self.s.target.compartment_id, instance_id=inst.id)
        priv = pub = None
        if att:
            v = self.gate.call("network.get_vnic", self.c.net.get_vnic, att[0].vnic_id).data
            priv, pub = v.private_ip, v.public_ip
        info = {"instance_id": inst.id, "name": inst.display_name, "ad": inst.availability_domain, "state": inst.lifecycle_state,
                "shape": inst.shape, "ocpus": inst.shape_config.ocpus, "memory_gb": inst.shape_config.memory_in_gbs,
                "private_ip": priv, "public_ip": pub, "time": self.store.clock.wall(),
                "ssh_hint": self._ssh_hint(pub),
                "matches_request": float(inst.shape_config.ocpus) == float(self.s.target.ocpus)
                and float(inst.shape_config.memory_in_gbs) == float(self.s.target.memory_gb)}
        L = self.store.s["launch"]
        L["state"] = "succeeded"
        self.store.s["success"] = info
        self.store.s["armed"] = None
        self.store.save()
        p = Path(self.store.dir) / "success.json"
        p.write_text(json.dumps(info, indent=2))
        p.chmod(0o600)
        self.log(f"SUCCESS: {inst.id} RUNNING  private={priv} public={pub}. Monitoring stopped and launch disarmed.")
