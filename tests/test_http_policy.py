"""Real OCI SDK -> local fake HTTP server. Counts ACTUAL HTTP requests (no mocks of the SDK).
Proves: one logical call == one HTTP request, even if the environment tries to enable SDK retries,
and that the first 429 reaches us immediately."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import oci
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from a1hunter import capacity as cap
from a1hunter.gate import ApiGate, Throttled
from a1hunter.ocisetup import NO_RETRY

TEN = "ocid1.tenancy.oc1..aaaa"
AD = "Uocm:AP-MUMBAI-1-AD-1"


class Server:
    def __init__(self, status):
        self.hits, self.status = [], status
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                self.rfile.read(n)
                outer.hits.append(self.path)
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                if outer.status == 429:
                    self.send_header("Retry-After", "7")
                self.end_headers()
                self.wfile.write(json.dumps({"code": "TooManyRequests" if outer.status == 429 else "InternalError",
                                             "message": "x"}).encode())

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = tmp_path_factory.mktemp("k") / "throwaway.pem"      # generated per test run, never a real key
    p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    return {"user": "ocid1.user.oc1..u", "fingerprint": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
            "tenancy": TEN, "region": "ap-mumbai-1", "key_file": str(p)}


FAST_RETRY = oci.retry.RetryStrategyBuilder(
    max_attempts_check=True, max_attempts=4, retry_base_sleep_time_seconds=0.01,
    retry_max_wait_between_calls_seconds=0.02, service_error_check=True,
    service_error_retry_on_any_5xx=True, service_error_retry_config={429: []}).get_retry_strategy()

EXP = cap.Expected(TEN, AD, "VM.Standard.A1.Flex", 2, 12)


def client(cfg, url, **kw):
    return oci.core.ComputeClient(cfg, service_endpoint=url, timeout=(3, 5), **kw)


def test_harness_is_sensitive_control_sdk_with_retry_enabled_sends_many_requests(cfg):
    srv = Server(500)
    try:
        c = client(cfg, srv.url, retry_strategy=FAST_RETRY)
        with pytest.raises(oci.exceptions.ServiceError):
            c.create_compute_capacity_report(cap.build_request(EXP))
        assert len(srv.hits) > 1, "control failed: harness cannot see SDK retries"
    finally:
        srv.close()


@pytest.mark.parametrize("status", [500, 503, 429])
def test_gate_sends_exactly_one_request_even_if_client_and_global_retries_are_on(cfg, store, status):
    srv = Server(status)
    old_global = oci.retry.GLOBAL_RETRY_STRATEGY
    try:
        oci.retry.GLOBAL_RETRY_STRATEGY = FAST_RETRY          # simulate OCI_SDK_DEFAULT_RETRY_ENABLED=true
        c = client(cfg, srv.url, retry_strategy=FAST_RETRY)   # AND a client-level retry strategy
        gate = ApiGate(store, 1800)
        expected_exc = Throttled if status == 429 else oci.exceptions.ServiceError
        with pytest.raises(expected_exc):
            cap.request_capacity(gate, type("C", (), {"compute": c})(), EXP, 120, True)
        assert len(srv.hits) == 1                              # per-call NoneRetryStrategy overrides both
    finally:
        oci.retry.GLOBAL_RETRY_STRATEGY = old_global
        srv.close()


def test_first_429_surfaces_immediately_and_honours_retry_after_header(cfg, store):
    srv = Server(429)
    try:
        c = client(cfg, srv.url)
        gate = ApiGate(store, 1800)
        with pytest.raises(Throttled):
            cap.request_capacity(gate, type("C", (), {"compute": c})(), EXP, 120, True)
        assert len(srv.hits) == 1
        assert store.cooldown_remaining() >= 1799              # Retry-After 7s < 30min floor
        with pytest.raises(Exception):                          # cooldown: second call never hits the wire
            cap.request_capacity(gate, type("C", (), {"compute": c})(), EXP, 120, True)
        assert len(srv.hits) == 1
    finally:
        srv.close()


def test_ocisetup_forces_global_retry_off(monkeypatch, tmp_path, cfg):
    from a1hunter import ocisetup
    from a1hunter.config import Settings
    oci.retry.GLOBAL_RETRY_STRATEGY = oci.retry.DEFAULT_RETRY_STRATEGY
    conf = tmp_path / "config"
    conf.write_text("[DEFAULT]\n" + "\n".join(f"{k}={v}" for k, v in cfg.items()) + "\n")
    s = Settings(); s.oci.config_file = str(conf)
    cl = ocisetup.make_clients(s)
    assert isinstance(oci.retry.GLOBAL_RETRY_STRATEGY, oci.retry.NoneRetryStrategy)
    assert isinstance(cl.compute.retry_strategy, oci.retry.NoneRetryStrategy)
