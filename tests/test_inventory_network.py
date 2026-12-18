from types import SimpleNamespace as NS

import oci
import pytest

from a1hunter import inventory as inv
from a1hunter import network as net
from a1hunter.gate import ApiGate

A1 = "VM.Standard.A1.Flex"


def ins(id, state="RUNNING", shape=A1, o=1, m=6, cfg=True):
    return NS(id=id, display_name=id, lifecycle_state=state, shape=shape, compartment_id="c",
              shape_config=NS(ocpus=o, memory_in_gbs=m) if cfg else None)


def vol(id, gb, state="AVAILABLE"):
    return NS(id=id, display_name=id, lifecycle_state=state, size_in_gbs=gb, compartment_id="c")


def test_a1_counts_all_non_terminated_states_including_stopped():
    u = inv.a1_usage([ins("a", "RUNNING"), ins("b", "STOPPED"), ins("c", "PROVISIONING"),
                      ins("d", "TERMINATING"), ins("e", "TERMINATED"), ins("f", shape="VM.Standard.E2.1.Micro")])
    assert (u.ocpus, u.memory_gb) == (4, 24)
    assert {x["id"] for x in u.instances} == {"a", "b", "c", "d"}


def test_a1_without_readable_size_is_flagged_not_ignored():
    u = inv.a1_usage([ins("a", cfg=False)])
    assert u.unknown == ["a"] and u.ocpus == 0


def test_monitoring_host_on_a1_is_counted_like_any_other():
    host = ins("host-a1", "RUNNING", o=1, m=6)
    assert inv.a1_usage([host]).ocpus == 1


def test_storage_counts_leftover_volumes_but_not_terminated():
    gb, items = inv.storage_gb([vol("boot-of-deleted-vm", 50), vol("x", 47, "TERMINATED"), vol("y", 60, "TERMINATING")], "boot")
    assert gb == 110 and len(items) == 2


class FakeIdentity:
    def list_compartments(self, tenancy, **kw):
        return NS(data=[NS(id="ocid1.compartment.oc1..kid", name="kid")], next_page=None, headers={}, status=200)


class FakeCompute:
    def __init__(self, deny=()):
        self.deny = deny

    def list_instances(self, comp, **kw):
        if comp in self.deny:
            raise oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "nope")
        return NS(data=[ins("i-" + comp[-4:])], next_page=None, headers={}, status=200)


class FakeBlock:
    def list_volumes(self, comp, **kw):
        return NS(data=[vol("v", 10)], next_page=None, headers={}, status=200)

    def list_boot_volumes(self, ad, comp, **kw):
        return NS(data=[vol("b", 50)], next_page=None, headers={}, status=200)


def test_collect_walks_child_compartments_and_totals(store):
    c = NS(identity=FakeIdentity(), compute=FakeCompute(), block=FakeBlock())
    r = inv.collect(ApiGate(store, 1800), c, "ocid1.tenancy.oc1..root", ["AD-1"], pace=0)
    assert len(r.compartments) == 2 and not r.uninspectable
    assert r.a1.ocpus == 2 and r.storage_gb == 2 * (10 + 50)


def test_denied_compartment_is_reported_never_assumed_empty(store):
    kid = "ocid1.compartment.oc1..kid"
    c = NS(identity=FakeIdentity(), compute=FakeCompute(deny=(kid,)), block=FakeBlock())
    r = inv.collect(ApiGate(store, 1800), c, "ocid1.tenancy.oc1..root", ["AD-1"], pace=0)
    assert [x["id"] for x in r.uninspectable] == [kid] and "404" in r.uninspectable[0]["why"]


def test_non_permission_errors_are_not_swallowed(store):
    class Bad(FakeCompute):
        def list_instances(self, comp, **kw):
            raise oci.exceptions.ServiceError(500, "InternalError", {}, "boom")
    c = NS(identity=FakeIdentity(), compute=Bad(), block=FakeBlock())
    with pytest.raises(oci.exceptions.ServiceError):
        inv.collect(ApiGate(store, 1800), c, "ocid1.tenancy.oc1..root", ["AD-1"], pace=0)


def tcp(lo, hi):
    return NS(destination_port_range=NS(min=lo, max=hi))


def test_ssh_exposure_detection():
    world, ok = net.ssh_exposure([("6", tcp(22, 22), "0.0.0.0/0")], "203.0.113.7/32")
    assert world and ok
    world, ok = net.ssh_exposure([("6", tcp(443, 443), "0.0.0.0/0")], "203.0.113.7/32")
    assert not world and not ok
    world, ok = net.ssh_exposure([("6", tcp(22, 22), "198.51.100.0/24")], "203.0.113.7/32")
    assert not world and not ok
    world, ok = net.ssh_exposure([("all", None, "203.0.113.0/24")], "203.0.113.7/32")
    assert not world and ok
    assert net.ssh_exposure([("17", None, "0.0.0.0/0")], None) == (False, False)   # UDP only


class FakeNet:
    def __init__(self, igw=True, prohibit=False, ssh_src="203.0.113.7/32"):
        self.igw, self.prohibit, self.ssh_src = igw, prohibit, ssh_src
        self.calls = []

    def _r(self, d):
        return NS(data=d, next_page=None, headers={}, status=200)

    def get_subnet(self, id, **kw):
        return self._r(NS(id=id, display_name="s", vcn_id="vcn", lifecycle_state="AVAILABLE", availability_domain=None,
                          cidr_block="10.0.0.0/24", prohibit_public_ip_on_vnic=self.prohibit,
                          route_table_id="rt", security_list_ids=["sl"]))

    def get_route_table(self, id, **kw):
        rules = [NS(destination="0.0.0.0/0", network_entity_id="ocid1.internetgateway.oc1..g")] if self.igw else []
        return self._r(NS(route_rules=rules))

    def get_internet_gateway(self, id, **kw):
        return self._r(NS(is_enabled=True, lifecycle_state="AVAILABLE"))

    def get_security_list(self, id, **kw):
        rules = [NS(protocol="6", tcp_options=tcp(22, 22), source=self.ssh_src)] if self.ssh_src else []
        return self._r(NS(ingress_security_rules=rules))


def run(store, fake, pub=True, cidr="203.0.113.7/32"):
    return net.check(ApiGate(store, 1800), NS(net=fake), "ocid1.subnet.oc1..s", pub, cidr, [])


def test_suitable_existing_network_is_reused_with_no_blockers(store):
    facts, issues = run(store, FakeNet())
    assert not [i for i in issues if i[0] == "BLOCK"] and facts["ssh_cidr_allowed"]


def test_missing_route_blocks_and_asks_for_manual_change(store):
    _, issues = run(store, FakeNet(igw=False))
    b = [i for i in issues if i[0] == "BLOCK"]
    assert b and "never edits route tables" in b[0][3]


def test_missing_ssh_rule_blocks_does_not_modify(store):
    fake = FakeNet(ssh_src=None)
    _, issues = run(store, fake)
    assert any(i[1] == "ssh_not_allowed" for i in issues)
    assert not any(n.startswith(("create", "update", "delete", "add", "remove")) for n in dir(fake) if callable(getattr(fake, n)))


def test_private_only_is_info_not_error(store):
    _, issues = run(store, FakeNet(igw=False), pub=False, cidr="")
    assert [i[0] for i in issues] == ["INFO"]
