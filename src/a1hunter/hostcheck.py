"""Detect whether THIS machine is an OCI instance (link-local metadata service; not an OCI API call)."""
from __future__ import annotations

import json
import urllib.request


def detect_host(timeout: float = 1.0) -> dict | None:
    req = urllib.request.Request("http://169.254.169.254/opc/v2/instance/",
                                 headers={"Authorization": "Bearer Oracle"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310  # nosec B310 - constant link-local http URL
            d = json.load(r)
        return {"instance_id": d.get("id"), "shape": d.get("shape"), "region": d.get("canonicalRegionName")}
    except Exception:
        return None
