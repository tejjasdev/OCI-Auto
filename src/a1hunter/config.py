"""Central configuration: ONE TOML file, validated hard. No secrets live here."""
from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

A1_SHAPE = "VM.Standard.A1.Flex"
MIN_POLL_INTERVAL = 300      # floor: config can raise these, never lower them
MIN_THROTTLE_COOLDOWN = 1800
OCID_RE = re.compile(r"^ocid1\.[a-z0-9_]+\.[a-z0-9_-]*\.[a-z0-9_-]*\.[a-z0-9]+$")


class ConfigError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(f"  - {e}" for e in errors))
        self.errors = errors


@dataclass
class OciAuth:
    auth: str = "config_file"            # config_file | instance_principal
    config_file: str = "~/.oci/config"
    profile: str = "DEFAULT"
    tenancy_ocid: str = ""               # required for instance_principal


@dataclass
class Target:
    display_name: str = "my-a1-server"
    compartment_id: str = ""             # REQUIRED: where the instance is created
    shape: str = A1_SHAPE
    ocpus: float = 2
    memory_gb: float = 12
    boot_volume_gb: int = 140
    home_region_only: bool = True
    image_id: str = ""                   # optional explicit platform image OCID
    image_os: str = "Canonical Ubuntu"
    image_os_version: str = "24.04"
    ssh_public_key_file: str = ""        # empty = the key made by `a1hunter keygen` (kept in the state dir)
    availability_domains: list[str] = field(default_factory=list)  # empty = all


@dataclass
class Network:
    subnet_id: str = ""                  # REQUIRED: tool never picks a subnet for you
    assign_public_ip: bool = False
    public_ip_cost_ack: bool = False
    ssh_source_cidr: str = ""
    nsg_ids: list[str] = field(default_factory=list)


@dataclass
class Entitlement:
    """What YOU verified in the Console. The tool never assumes your allowance."""
    account_type: str = "unknown"        # always_free | payg | trial | unknown
    a1_ocpu_limit: float = 2
    a1_memory_gb_limit: float = 12
    storage_gb_limit: int = 200
    acknowledged: bool = False
    accepted_uninspectable: list[str] = field(default_factory=list)


@dataclass
class Watch:
    capacity_poll_interval_seconds: int = MIN_POLL_INTERVAL
    throttle_cooldown_seconds: int = MIN_THROTTLE_COOLDOWN
    jitter_max_seconds: int = 30         # positive-only jitter
    max_report_age_seconds: int = 120
    strict_config_echo: bool = True
    launch_min_gap_seconds: int = 900
    discovery_pace_seconds: float = 0.5   # pause between read-only discovery calls
    max_launch_attempts_per_day: int = 3


@dataclass
class Paths:
    state_dir: str = "~/.local/state/oci-a1-hunter"


@dataclass
class Settings:
    oci: OciAuth = field(default_factory=OciAuth)
    target: Target = field(default_factory=Target)
    network: Network = field(default_factory=Network)
    entitlement: Entitlement = field(default_factory=Entitlement)
    watch: Watch = field(default_factory=Watch)
    paths: Paths = field(default_factory=Paths)

    @property
    def state_dir(self) -> Path:
        return Path(self.paths.state_dir).expanduser()

    @property
    def ssh_pub_path(self) -> Path:
        f = self.target.ssh_public_key_file.strip()
        return Path(f).expanduser() if f else self.state_dir / "ssh" / "oci-a1.pub"


NUMBER_FIELDS = {"ocpus", "memory_gb", "a1_ocpu_limit", "a1_memory_gb_limit", "discovery_pace_seconds"}


def _type_problem(key: str, default, v) -> str | None:
    """A TOML string "false" is truthy in Python, so wrong types must be rejected, never coerced."""
    if key in NUMBER_FIELDS:
        ok, want = isinstance(v, (int, float)) and not isinstance(v, bool), "number"
    elif isinstance(default, bool):
        ok, want = isinstance(v, bool), "true/false"
    elif isinstance(default, int):
        ok, want = isinstance(v, int) and not isinstance(v, bool), "whole number"
    elif isinstance(default, str):
        ok, want = isinstance(v, str), "text"
    elif isinstance(default, list):
        ok, want = isinstance(v, list) and all(isinstance(x, str) for x in v), "list of text"
    else:
        return None
    return None if ok else f"expected {want}, got {type(v).__name__} {v!r}"


def _fill(cls, data: dict, section: str, errors: list[str]):
    obj, known = cls(), set(cls.__dataclass_fields__)
    defaults = cls()
    for k, v in data.items():
        if k not in known:
            errors.append(f"[{section}] unknown key '{k}' (typo? unknown keys are rejected on purpose)")
            continue
        prob = _type_problem(k, getattr(defaults, k), v)
        if prob:
            errors.append(f"[{section}] {k} has the wrong type: {prob}")
        else:
            setattr(obj, k, v)
    return obj


def load(path: str | Path) -> Settings:
    p = Path(path).expanduser()
    errors: list[str] = []
    try:
        raw = tomllib.loads(p.read_text())
    except FileNotFoundError:
        raise ConfigError([f"config file not found: {p} (copy config.example.toml to config.toml)"]) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError([f"config is not valid TOML: {e}"]) from None
    sections = {"oci": OciAuth, "target": Target, "network": Network,
                "entitlement": Entitlement, "watch": Watch, "paths": Paths}
    for k in raw:
        if k not in sections:
            errors.append(f"unknown section [{k}]")
    s = Settings(**{n: _fill(c, raw.get(n, {}), n, errors) for n, c in sections.items()})
    if not errors:                       # value checks assume correct types, so only run them after type checks pass
        errors += validate(s)
    if errors:
        raise ConfigError(errors)
    return s


def _is_ocid(v: str) -> bool:
    return bool(OCID_RE.match(v or ""))


def validate(s: Settings) -> list[str]:
    e: list[str] = []
    t, n, ent, w, o = s.target, s.network, s.entitlement, s.watch, s.oci
    if o.auth not in ("config_file", "instance_principal"):
        e.append("[oci] auth must be 'config_file' or 'instance_principal'")
    if o.tenancy_ocid and not _is_ocid(o.tenancy_ocid):
        e.append("[oci] tenancy_ocid is not a valid OCID")
    if t.shape != A1_SHAPE:
        e.append(f"[target] shape must be {A1_SHAPE} (other shapes are not supported by this tool)")
    if not _is_ocid(t.compartment_id):
        e.append("[target] compartment_id is required and must be a valid OCID")
    if not t.display_name.strip():
        e.append("[target] display_name must not be empty")
    if t.image_id and not _is_ocid(t.image_id):
        e.append("[target] image_id is not a valid OCID")
    if not isinstance(t.ocpus, (int, float)) or isinstance(t.ocpus, bool) or t.ocpus < 1:
        e.append("[target] ocpus must be a number >= 1")
    if not isinstance(t.memory_gb, (int, float)) or isinstance(t.memory_gb, bool) or t.memory_gb < 1:
        e.append("[target] memory_gb must be a number >= 1")
    else:
        if isinstance(t.ocpus, (int, float)) and t.ocpus >= 1 and not (1 <= t.memory_gb / t.ocpus <= 64):
            e.append("[target] A1.Flex needs 1-64 GB of memory per OCPU")
    if ent.a1_ocpu_limit <= 0 or ent.a1_memory_gb_limit <= 0 or ent.storage_gb_limit <= 0:
        e.append("[entitlement] limits must be positive")
    if isinstance(t.ocpus, (int, float)) and t.ocpus > ent.a1_ocpu_limit:
        e.append(f"[target] ocpus {t.ocpus} exceeds your declared entitlement {ent.a1_ocpu_limit}")
    if isinstance(t.memory_gb, (int, float)) and t.memory_gb > ent.a1_memory_gb_limit:
        e.append(f"[target] memory_gb {t.memory_gb} exceeds your declared entitlement {ent.a1_memory_gb_limit}")
    if not isinstance(t.boot_volume_gb, int) or isinstance(t.boot_volume_gb, bool) or t.boot_volume_gb < 50:
        e.append("[target] boot_volume_gb must be an integer >= 50 (OCI minimum)")
    elif t.boot_volume_gb > ent.storage_gb_limit:
        e.append(f"[target] boot_volume_gb {t.boot_volume_gb} exceeds declared storage entitlement {ent.storage_gb_limit}")
    if ent.account_type not in ("always_free", "payg", "trial", "unknown"):
        e.append("[entitlement] account_type must be always_free | payg | trial | unknown")
    if not t.home_region_only:
        e.append("[target] home_region_only=false is not allowed: Always Free A1/volumes exist only in the home region")
    if not _is_ocid(n.subnet_id):
        e.append("[network] subnet_id is required (this tool never picks or creates a subnet for you)")
    for nsg in n.nsg_ids:
        if not _is_ocid(nsg):
            e.append(f"[network] invalid NSG OCID: {nsg}")
    if n.ssh_source_cidr:
        try:
            net = ipaddress.ip_network(n.ssh_source_cidr, strict=False)
            if net.prefixlen == 0:
                e.append("[network] ssh_source_cidr must not be 0.0.0.0/0 or ::/0 (SSH open to the world)")
        except ValueError:
            e.append(f"[network] ssh_source_cidr is not a valid CIDR: {n.ssh_source_cidr!r}")
    if n.assign_public_ip:
        if not n.public_ip_cost_ack:
            e.append("[network] assign_public_ip=true requires public_ip_cost_ack=true (you confirm you checked Oracle's current public IP pricing/eligibility)")
        if not n.ssh_source_cidr:
            e.append("[network] assign_public_ip=true requires ssh_source_cidr (a trusted CIDR, never guessed)")
    if w.capacity_poll_interval_seconds < MIN_POLL_INTERVAL:
        e.append(f"[watch] capacity_poll_interval_seconds must be >= {MIN_POLL_INTERVAL}")
    if w.throttle_cooldown_seconds < MIN_THROTTLE_COOLDOWN:
        e.append(f"[watch] throttle_cooldown_seconds must be >= {MIN_THROTTLE_COOLDOWN}")
    if w.jitter_max_seconds < 0:
        e.append("[watch] jitter_max_seconds must be >= 0 (jitter is positive-only)")
    if w.max_report_age_seconds < 30:
        e.append("[watch] max_report_age_seconds must be >= 30")
    if not 0 <= w.discovery_pace_seconds <= 10:
        e.append("[watch] discovery_pace_seconds must be between 0 and 10")
    if w.max_launch_attempts_per_day < 1 or w.launch_min_gap_seconds < 300:
        e.append("[watch] max_launch_attempts_per_day >= 1 and launch_min_gap_seconds >= 300 required")
    return e
