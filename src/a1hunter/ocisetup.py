"""OCI client construction with retries disabled at EVERY layer.

Layers (verified in SDK 2.195.0 source, see RESEARCH.md):
  1. per-call  retry_strategy kwarg  -> injected by ApiGate.call
  2. per-client retry_strategy       -> set here
  3. global     oci.retry.GLOBAL_RETRY_STRATEGY (can be switched ON by env OCI_SDK_DEFAULT_RETRY_ENABLED=true)
                                     -> forced to NoneRetryStrategy here
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import oci

from .config import Settings

NO_RETRY = oci.retry.NoneRetryStrategy()


@dataclass
class Clients:
    identity: object
    compute: object
    block: object
    net: object
    limits: object
    tenancy: str
    region: str
    key_file: str | None = None


def make_clients(settings: Settings) -> Clients:
    oci.retry.GLOBAL_RETRY_STRATEGY = NO_RETRY
    kw = {"retry_strategy": NO_RETRY, "timeout": (10, 60)}
    key_file = None
    if settings.oci.auth == "config_file":
        cfg = oci.config.from_file(os.path.expanduser(settings.oci.config_file), settings.oci.profile)
        oci.config.validate_config(cfg)
        tenancy, region, key_file = cfg["tenancy"], cfg["region"], cfg.get("key_file")
        if settings.oci.tenancy_ocid and settings.oci.tenancy_ocid != tenancy:
            raise ValueError("[oci] tenancy_ocid does not match the tenancy in your OCI config profile")
    else:
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        cfg = {"region": signer.region}
        tenancy, region = getattr(signer, "tenancy_id", None) or settings.oci.tenancy_ocid, signer.region
        if not tenancy:
            raise ValueError("could not determine the tenancy of this instance; set [oci] tenancy_ocid")
        if settings.oci.tenancy_ocid and settings.oci.tenancy_ocid != tenancy:
            raise ValueError("[oci] tenancy_ocid does not match the tenancy this instance belongs to")
        kw["signer"] = signer
    return Clients(
        identity=oci.identity.IdentityClient(cfg, **kw),
        compute=oci.core.ComputeClient(cfg, **kw),
        block=oci.core.BlockstorageClient(cfg, **kw),
        net=oci.core.VirtualNetworkClient(cfg, **kw),
        limits=oci.limits.LimitsClient(cfg, **kw),
        tenancy=tenancy, region=region, key_file=key_file,
    )


def key_permission_problem(key_file: str | None) -> str | None:
    """Private key must not be readable by group/others. Returns a message or None."""
    if not key_file:
        return None
    p = Path(os.path.expanduser(key_file))
    try:
        mode = stat.S_IMODE(p.stat().st_mode)
    except OSError:
        return f"API signing key not found: {p}"
    if mode & 0o077:
        return f"API signing key {p} is accessible by others (mode {oct(mode)}); run: chmod 600 {p}"
    return None
