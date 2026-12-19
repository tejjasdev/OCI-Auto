"""Wire-level contract: capture the REAL HTTP requests the real SDK sends for the two calls that matter and compare them
with the OCI REST API field names (CreateComputeCapacityReport, LaunchInstance). Nothing here is mocked except the server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import oci
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from a1hunter import capacity as cap
from a1hunter.gate import ApiGate
from a1hunter.launcher import build_details
from tests.fakes import COMP, IMAGE, SUBNET, TEN, make_settings

AD = "Uocm:AP-MUMBAI-1-AD-1"


class Capture:
    def __init__(self):
        self.reqs = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.reqs.append({"method": "POST", "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                   "body": json.loads(body or b"{}")})
                if self.path.endswith("/computeCapacityReports"):
                    out = {"availabilityDomain": AD, "compartmentId": TEN, "timeCreated": "2026-12-18T10:00:00.000Z",
                           "shapeAvailabilities": [{"instanceShape": "VM.Standard.A1.Flex", "availabilityStatus": "AVAILABLE",
                                                    "instanceShapeConfig": {"ocpus": 2.0, "memoryInGBs": 12.0}}]}
                else:
                    out = {"id": "ocid1.instance.oc1..x", "lifecycleState": "PROVISIONING"}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("opc-request-id", "req-1")
                self.send_header("opc-work-request-id", "wr-1")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"


@pytest.fixture(scope="module")
def server():
    s = Capture()
    yield s
    s.httpd.shutdown()


@pytest.fixture(scope="module")
def compute(server, tmp_path_factory):
    key = tmp_path_factory.mktemp("k") / "throwaway.pem"
    key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cfg = {"user": "ocid1.user.oc1..u", "fingerprint": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
           "tenancy": TEN, "region": "ap-mumbai-1", "key_file": str(key)}
    return oci.core.ComputeClient(cfg, service_endpoint=server.url, retry_strategy=oci.retry.NoneRetryStrategy())


def test_capacity_report_request_matches_the_rest_api(server, compute, store):
    server.reqs.clear()
    v = cap.request_capacity(ApiGate(store, 1800), type("C", (), {"compute": compute})(),
                             cap.Expected(TEN, AD, "VM.Standard.A1.Flex", 2, 12), 10**9, True)
    (r,) = server.reqs                                              # exactly one HTTP request
    assert (r["method"], r["path"]) == ("POST", "/20160918/computeCapacityReports")
    assert r["body"] == {"availabilityDomain": AD, "compartmentId": TEN,                 # compartment == ROOT (tenancy OCID)
                         "shapeAvailabilities": [{"instanceShape": "VM.Standard.A1.Flex",
                                                  "instanceShapeConfig": {"ocpus": 2.0, "memoryInGBs": 12.0}}]}
    assert r["headers"]["authorization"].startswith("Signature ") and "opc-retry-token" not in r["headers"]
    assert v.launchable                                             # and our parser understands the real wire response


def test_launch_instance_request_matches_the_rest_api(server, compute, store, tmp_path):
    s = make_settings(tmp_path)
    disc = {"image": {"id": IMAGE, "os": "Canonical Ubuntu"}}
    details = build_details(s, disc, AD, "intent123")
    server.reqs.clear()
    ApiGate(store, 1800).call("compute.launch_instance", compute.launch_instance, details, opc_retry_token="tok-abc")
    (r,) = server.reqs
    assert (r["method"], r["path"]) == ("POST", "/20160918/instances")
    assert r["headers"]["opc-retry-token"] == "tok-abc"             # idempotency token travels as the documented header
    assert r["body"] == {
        "availabilityDomain": AD, "compartmentId": COMP, "displayName": "my-a1-server", "shape": "VM.Standard.A1.Flex",
        "shapeConfig": {"ocpus": 2.0, "memoryInGBs": 12.0},
        "sourceDetails": {"sourceType": "image", "imageId": IMAGE, "bootVolumeSizeInGBs": 140},
        "createVnicDetails": {"subnetId": SUBNET, "assignPublicIp": False},
        "metadata": {"ssh_authorized_keys": "ssh-ed25519 AAAAC3Nza fake@test"},
        "freeformTags": {"created-by": "oci-a1-hunter", "intent-id": "intent123"}}
