"""The ONLY door to the OCI API.

Every OCI call in this tool goes through ApiGate.call / ApiGate.paged, which guarantees:
  * no call while a persisted cooldown is active (and no 'health check' either);
  * retries are disabled at the per-call layer (client-level and global layers are disabled in ocisetup);
  * the first 429 / TooManyRequests becomes a persisted cooldown of >= throttle_cooldown_seconds
    (or Retry-After if longer), applied to every API this tool uses;
  * every call is written to an audit log (label, status, opc-request-id) — no credentials.
"""
from __future__ import annotations

import email.utils
import json
import time
from pathlib import Path

import oci

from .state import Store

NO_RETRY = oci.retry.NoneRetryStrategy()
LAST_LABEL = {"v": None}      # label of the most recent call; shown in error messages to find missing IAM permissions


class CooldownActive(Exception):
    def __init__(self, remaining: float):
        super().__init__(f"OCI API cooldown active for another {int(remaining)}s; no calls are made")
        self.remaining = remaining


class Throttled(Exception):
    def __init__(self, label: str, deadline: float):
        super().__init__(f"throttled (429) on '{label}'; all OCI calls paused until cooldown ends")
        self.label, self.deadline = label, deadline


def is_throttle(e: BaseException) -> bool:
    return isinstance(e, oci.exceptions.ServiceError) and (
        e.status == 429 or str(e.code).lower() == "toomanyrequests")


def retry_after_seconds(e: oci.exceptions.ServiceError, now: float) -> float | None:
    hdrs = {str(k).lower(): v for k, v in (e.headers or {}).items()}
    raw = hdrs.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        dt = email.utils.parsedate_to_datetime(str(raw))
        return max(0.0, dt.timestamp() - now)
    except (TypeError, ValueError):
        return None


class ApiGate:
    def __init__(self, store: Store, throttle_cooldown: int, audit_path: Path | None = None):
        self.store = store
        self.throttle_cooldown = throttle_cooldown
        self.audit_path = audit_path
        self.labels: list[str] = []          # in-memory call log, used by tests

    def _audit(self, label: str, status, request_id) -> None:
        self.labels.append(label)
        if self.audit_path:
            try:
                with open(self.audit_path, "a") as f:
                    f.write(json.dumps({"ts": round(time.time(), 1), "call": label,
                                        "status": status, "opc_request_id": request_id}) + "\n")
                self.audit_path.chmod(0o600)
            except OSError:
                pass

    def call(self, label: str, fn, *args, **kwargs):
        self.store.observe()
        LAST_LABEL["v"] = label
        remaining = self.store.cooldown_remaining()
        if remaining > 0:
            raise CooldownActive(remaining)
        kwargs["retry_strategy"] = NO_RETRY            # per-call layer; always wins over client/global
        try:
            resp = fn(*args, **kwargs)
        except oci.exceptions.ServiceError as e:
            self._audit(label, e.status, getattr(e, "request_id", None))
            if is_throttle(e):
                ra = retry_after_seconds(e, self.store.clock.wall()) or 0.0
                deadline = self.store.start_cooldown(
                    max(self.throttle_cooldown, ra), f"429/TooManyRequests on {label}")
                raise Throttled(label, deadline) from e
            raise
        except BaseException:
            self._audit(label, "transport-error", None)
            raise
        hdrs = getattr(resp, "headers", None) or {}
        self._audit(label, getattr(resp, "status", 200), hdrs.get("opc-request-id"))
        return resp

    def paged(self, label: str, fn, *args, **kwargs) -> list:
        """List helper: every page is its own gated request."""
        out, page = [], None
        while True:
            kw = dict(kwargs)
            if page:
                kw["page"] = page
            resp = self.call(label, fn, *args, **kw)
            out.extend(resp.data or [])
            page = getattr(resp, "next_page", None)
            if not page:
                return out
