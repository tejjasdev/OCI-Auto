"""Compute Capacity Report: request building and STRICT response validation (pure, unit-tested)."""
from __future__ import annotations

import email.utils
import enum
from dataclasses import dataclass
from datetime import datetime

import oci

from .gate import ApiGate

M = oci.core.models


class Kind(str, enum.Enum):
    AVAILABLE = "AVAILABLE"
    OUT_OF_CAPACITY = "OUT_OF_HOST_CAPACITY"
    UNSUPPORTED = "HARDWARE_NOT_SUPPORTED"
    UNKNOWN_STATUS = "UNKNOWN_STATUS"
    INVALID = "INVALID"
    STALE = "STALE"


@dataclass(frozen=True)
class Expected:
    tenancy_id: str           # the report compartment MUST be the root compartment (== tenancy OCID)
    availability_domain: str
    shape: str
    ocpus: float
    memory_gb: float


@dataclass
class Verdict:
    kind: Kind
    reason: str
    status_raw: str | None = None
    available_count: object = None    # informational ONLY: never evidence for or against capacity
    time_created: str | None = None
    age_seconds: float | None = None

    @property
    def launchable(self) -> bool:
        return self.kind is Kind.AVAILABLE


def build_request(exp: Expected):
    return M.CreateComputeCapacityReportDetails(
        compartment_id=exp.tenancy_id,
        availability_domain=exp.availability_domain,
        shape_availabilities=[M.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=exp.shape,
            instance_shape_config=M.CapacityReportInstanceShapeConfig(
                ocpus=float(exp.ocpus), memory_in_gbs=float(exp.memory_gb)),
        )],
    )


def reference_time(headers, fallback: float) -> float:
    """Server time from the HTTP Date header (immune to a wrong local clock); else local time."""
    raw = {str(k).lower(): v for k, v in (headers or {}).items()}.get("date")
    if raw:
        try:
            return email.utils.parsedate_to_datetime(str(raw)).timestamp()
        except (TypeError, ValueError):
            pass
    return fallback


def _same(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return False


def evaluate(report, exp: Expected, ref_time: float, max_age: float, strict_echo: bool = True) -> Verdict:
    def v(kind, reason, **kw):
        return Verdict(kind, reason, **kw)

    if report is None:
        return v(Kind.INVALID, "empty response")
    tc = getattr(report, "time_created", None)
    if not isinstance(tc, datetime):
        return v(Kind.INVALID, "time_created missing or not a timestamp")
    if tc.tzinfo is None:
        return v(Kind.INVALID, "time_created has no timezone (ambiguous)")
    age = ref_time - tc.timestamp()
    tcs = tc.isoformat()
    if age > max_age:
        return v(Kind.STALE, f"report is {int(age)}s old (max {int(max_age)}s)", time_created=tcs, age_seconds=age)
    if age < -60:
        return v(Kind.INVALID, f"report timestamp is {int(-age)}s in the future (clock skew?)", time_created=tcs, age_seconds=age)

    if strict_echo and getattr(report, "compartment_id", None) != exp.tenancy_id:
        return v(Kind.INVALID, "report compartment_id does not echo the root compartment we sent")
    if getattr(report, "availability_domain", None) != exp.availability_domain:
        return v(Kind.INVALID, "report availability_domain differs from the one requested")
    avs = getattr(report, "shape_availabilities", None)
    if not isinstance(avs, list) or len(avs) != 1:
        return v(Kind.INVALID, "expected exactly one shape_availabilities entry")
    a = avs[0]
    if getattr(a, "instance_shape", None) != exp.shape:
        return v(Kind.INVALID, "report is for a different shape")
    cfg = getattr(a, "instance_shape_config", None)
    if cfg is None:
        if strict_echo:
            return v(Kind.INVALID, "report does not echo OCPU/memory; cannot prove it matches the exact request "
                                   "(set watch.strict_config_echo=false only after reading README 'Config echo')")
    else:
        if not _same(getattr(cfg, "ocpus", None), exp.ocpus) or not _same(getattr(cfg, "memory_in_gbs", None), exp.memory_gb):
            return v(Kind.INVALID, f"report is for a different OCPU/memory config "
                                   f"({getattr(cfg, 'ocpus', None)} OCPU / {getattr(cfg, 'memory_in_gbs', None)} GB)")
    status = getattr(a, "availability_status", None)
    common = dict(status_raw=status, available_count=getattr(a, "available_count", None),
                  time_created=tcs, age_seconds=age)
    if status == "AVAILABLE":
        return v(Kind.AVAILABLE, "capacity reported AVAILABLE for the exact configuration", **common)
    if status == "OUT_OF_HOST_CAPACITY":
        return v(Kind.OUT_OF_CAPACITY, "no host capacity right now", **common)
    if status == "HARDWARE_NOT_SUPPORTED":
        return v(Kind.UNSUPPORTED, "shape/hardware not supported in this availability domain", **common)
    return v(Kind.UNKNOWN_STATUS, f"unrecognised availability_status {status!r}", **common)


def request_capacity(gate: ApiGate, clients, exp: Expected, max_age: float, strict_echo: bool) -> Verdict:
    """Exactly ONE gated HTTP request. Returns a validated Verdict."""
    resp = gate.call("compute.create_compute_capacity_report",
                     clients.compute.create_compute_capacity_report, build_request(exp))
    ref = reference_time(getattr(resp, "headers", None), gate.store.clock.wall())
    return evaluate(resp.data, exp, ref, max_age, strict_echo)
