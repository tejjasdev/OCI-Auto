"""In-memory fake OCI used by flow tests. Never touches the network or real credentials."""
from datetime import datetime, timezone
from email.utils import formatdate
from types import SimpleNamespace as NS

import oci

from a1hunter.config import Settings
from tests.test_inventory_network import FakeNet

def _fake_pub() -> str:
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ed25519
    k = ed25519.Ed25519PrivateKey.generate().public_key()
    return k.public_bytes(s.Encoding.OpenSSH, s.PublicFormat.OpenSSH).decode() + " fake@test"


FAKE_PUB = _fake_pub()                    # a structurally valid (throwaway) public key
TEN = "ocid1.tenancy.oc1..tenant"
COMP = "ocid1.compartment.oc1..target"
SUBNET = "ocid1.subnet.oc1..sub"
IMAGE = "ocid1.image.oc1..img"
A1 = "VM.Standard.A1.Flex"


def R(data, headers=None):
    return NS(data=data, next_page=None, headers=headers or {}, status=200)


def svc(status, code="X", msg="m", headers=None):
    return oci.exceptions.ServiceError(status, code, headers or {}, msg)


def make_settings(tmp_path, **over):
    key = tmp_path / "id.pub"
    key.write_text(FAKE_PUB)
    s = Settings()
    s.oci.tenancy_ocid = TEN
    s.target.compartment_id = COMP
    s.target.ssh_public_key_file = str(key)
    s.network.subnet_id = SUBNET
    s.entitlement.account_type = "always_free"
    s.entitlement.acknowledged = True
    s.paths.state_dir = str(tmp_path / "state")
    s.watch.jitter_max_seconds = 0
    for k, v in over.items():
        sec, attr = k.split("__")
        setattr(getattr(s, sec), attr, v)
    return s


class TimedList(list):
    """List of call names that also records the (fake) wall time of each call."""
    def __init__(self, clock):
        super().__init__()
        self.clock, self.times = clock, []

    def append(self, x):
        super().append(x)
        self.times.append(self.clock.wall())

    def clear(self):
        super().clear()
        self.times.clear()


class FakeOCI:
    def __init__(self, clock, ads=("AD-1",), a1=(), boot=(), block=(), statuses=("OUT_OF_HOST_CAPACITY",),
                 report_ocpus=2.0, report_mem=12.0, home="ap-mumbai-1", net=None):
        self.clock, self.ads, self.a1, self.boot_gbs, self.block_gbs = clock, list(ads), list(a1), list(boot), list(block)
        self.statuses, self.report_ocpus, self.report_mem = list(statuses), report_ocpus, report_mem
        self.calls, self.request_times, self.launch_script, self.launch_calls = TimedList(clock), [], [], []
        self.request_monos = []
        self.deny_comp, self.instances_extra, self.images = set(), [], [IMAGE]
        self.instance_state, self.get_instance_errors = 'RUNNING', []
        self.list_instances_error = None
        self.on_launch = None
        self.tenancy, self.region = TEN, "ap-mumbai-1"
        n, me = self, self
        self.identity = NS(
            get_tenancy=lambda t, **k: me._c("get_tenancy", R(NS(name="tn"))),
            list_region_subscriptions=lambda t, **k: me._c("list_region_subscriptions", R([NS(region_name=home, is_home_region=True)])),
            list_availability_domains=lambda t, **k: me._c("list_ads", R([NS(name=a) for a in me.ads])),
            list_compartments=lambda t, **k: me._c("list_compartments", R([])))
        self.compute = NS(
            create_compute_capacity_report=self._report, launch_instance=self._launch, list_instances=self._list_instances,
            list_images=self._list_images, get_image=self._get_image,
            get_instance=self._get_instance,
            list_vnic_attachments=lambda c, **k: me._c("list_vnics", R([NS(vnic_id="vnic1")])))
        self.block = NS(list_volumes=lambda c, **k: me._c("list_volumes", R([me._vol(i, g) for i, g in enumerate(me.block_gbs)])),
                        list_boot_volumes=lambda ad, c, **k: me._c("list_boot_volumes", R([me._vol(i, g) for i, g in enumerate(me.boot_gbs)])))
        self.limits = NS(get_resource_availability=lambda s, l, c, **k: me._c("limits", R(NS(available=4 if 'core' in l else 24, used=0))))
        self.net = net or FakeNet()
        self.net.get_vnic = lambda v, **k: me._c("get_vnic", R(NS(private_ip="10.0.0.5", public_ip=None)))
        self.net = self.net

    def _c(self, name, resp):
        self.calls.append(name)
        return resp

    def _vol(self, i, gb):
        return NS(id=f"v{i}", display_name=f"v{i}", lifecycle_state="AVAILABLE", size_in_gbs=gb, compartment_id=COMP)

    def _get_image(self, i, **k):
        self.calls.append("get_image")
        if i not in self.images:
            raise svc(404, "NotAuthorizedOrNotFound")
        return R(self._image(i))

    def _image(self, iid):
        return NS(id=iid, display_name=f"Canonical-Ubuntu-24.04-aarch64-{iid[-6:]}", lifecycle_state="AVAILABLE",
                  size_in_mbs=2048, compartment_id=None, operating_system="Canonical Ubuntu", operating_system_version="24.04")

    def _list_images(self, c, **k):
        return self._c("list_images", R([self._image(i) for i in self.images]))

    def _report(self, details, **k):
        self.calls.append("capacity_report")
        self.request_times.append(self.clock.wall())
        self.request_monos.append(self.clock.mono())
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, Exception):
            raise status
        av = oci.core.models.CapacityReportShapeAvailability(
            instance_shape=A1, availability_status=status,
            instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(ocpus=self.report_ocpus, memory_in_gbs=self.report_mem))
        rep = oci.core.models.ComputeCapacityReport(
            compartment_id=details.compartment_id, availability_domain=details.availability_domain,
            shape_availabilities=[av], time_created=datetime.fromtimestamp(self.clock.wall() - 5, tz=timezone.utc))
        return R(rep, {"Date": formatdate(self.clock.wall(), usegmt=True)})

    def _list_instances(self, comp, **k):
        self.calls.append("list_instances")
        if self.list_instances_error:
            raise self.list_instances_error
        if comp in self.deny_comp:
            raise svc(404, "NotAuthorizedOrNotFound")
        items = [NS(id=f"a1-{i}", display_name=f"a1-{i}", lifecycle_state="RUNNING", shape=A1, compartment_id=comp,
                    shape_config=NS(ocpus=o, memory_in_gbs=m), freeform_tags={}) for i, (o, m) in enumerate(self.a1)]
        return R(items + self.instances_extra)

    def _launch(self, details, **k):
        self.calls.append("launch_instance")
        self.launch_calls.append((details, k.get("opc_retry_token")))
        if self.on_launch:
            self.on_launch(details, k)
        step = self.launch_script.pop(0) if self.launch_script else "ok"
        if isinstance(step, Exception):
            raise step
        inst = NS(id="ocid1.instance.oc1..new", lifecycle_state="PROVISIONING")
        return R(inst, {"opc-request-id": "req1", "opc-work-request-id": "wr1"})

    def _get_instance(self, iid, **k):
        self.calls.append("get_instance")
        if self.get_instance_errors:
            raise self.get_instance_errors.pop(0)
        return R(NS(id=iid, lifecycle_state=self.instance_state, display_name="my-a1-server", availability_domain="AD-1", shape=A1,
                    shape_config=NS(ocpus=2, memory_in_gbs=12)))
