import pytest

from a1hunter import planner
from a1hunter.gate import ApiGate
from tests.fakes import FakeOCI, make_settings


@pytest.fixture(autouse=True)
def no_imds(monkeypatch):
    monkeypatch.setattr(planner, "detect_host", lambda: None)


def plan_for(tmp_path, store, clock, **kw):
    over = kw.pop("settings", {})
    s = make_settings(tmp_path, **over)
    fake = FakeOCI(clock, **kw)
    d = planner.discover(s, fake, ApiGate(store, 1800))
    return s, d, planner.make_plan(s, d)


def codes(p, level="BLOCK"):
    return {i[1] for i in p.issues if i[0] == level}


def test_clean_account_is_ready(tmp_path, store, clock):
    s, d, p = plan_for(tmp_path, store, clock)
    assert not p.blocked, p.issues
    assert "READY" in planner.render_plan(s, d, p) and p.plan_hash in planner.render_plan(s, d, p)


def test_existing_a1_counted_and_blocks_with_exact_shortfall(tmp_path, store, clock):
    _, _, p = plan_for(tmp_path, store, clock, a1=[(1, 6)])
    msg = next(i[2] for i in p.issues if i[1] == "a1_over_allowance")
    assert "shortfall 1 OCPU, 6 GB" in msg


def test_storage_140_rejected_when_not_enough_and_never_reduced(tmp_path, store, clock):
    s, d, p = plan_for(tmp_path, store, clock, boot=[50, 50])           # 100 used + 140 > 200
    msg = next(i[2] for i in p.issues if i[1] == "storage_over_allowance")
    assert "shortfall 40 GB" in msg and s.target.boot_volume_gb == 140


def test_leftover_volumes_of_deleted_instances_count(tmp_path, store, clock):
    _, _, p = plan_for(tmp_path, store, clock, block=[100])             # orphan block volume
    assert "storage_over_allowance" in codes(p)


def test_unknown_billing_eligibility_blocks(tmp_path, store, clock):
    _, _, p = plan_for(tmp_path, store, clock, settings={"entitlement__account_type": "unknown"})
    assert "entitlement_unverified" in codes(p)
    _, _, p = plan_for(tmp_path, store, clock, settings={"entitlement__acknowledged": False})
    assert "entitlement_unverified" in codes(p)


def test_incomplete_compartment_inventory_blocks_never_assumes_empty(tmp_path, store, clock):
    s = make_settings(tmp_path)
    fake = FakeOCI(clock)
    fake.identity.list_compartments = lambda t, **k: __import__("tests.fakes", fromlist=["R"]).R(
        [type("C", (), {"id": "ocid1.compartment.oc1..hidden", "name": "hidden"})()])
    fake.deny_comp = {"ocid1.compartment.oc1..hidden"}
    d = planner.discover(s, fake, ApiGate(store, 1800))
    p = planner.make_plan(s, d)
    assert "uninspectable" in codes(p)
    s.entitlement.accepted_uninspectable = ["ocid1.compartment.oc1..hidden"]     # only explicit acknowledgement clears it
    assert "uninspectable" not in codes(planner.make_plan(s, d))


def test_region_must_be_home_region(tmp_path, store, clock):
    _, _, p = plan_for(tmp_path, store, clock, home="us-ashburn-1")
    assert "not_home_region" in codes(p)


def test_plan_hash_changes_when_any_launch_parameter_changes(tmp_path, store, clock):
    s, d, p = plan_for(tmp_path, store, clock)
    s.target.boot_volume_gb = 100
    assert planner.make_plan(s, d).plan_hash != p.plan_hash


def test_plan_hash_ignores_usage_numbers(tmp_path, store, clock):
    s, d, p = plan_for(tmp_path, store, clock)
    d["inventory"]["boot_gb"] = 10
    assert planner.make_plan(s, d).plan_hash == p.plan_hash


def test_discover_is_read_only_no_mutating_calls(tmp_path, store, clock):
    s = make_settings(tmp_path)
    fake = FakeOCI(clock)
    planner.discover(s, fake, ApiGate(store, 1800))
    assert "launch_instance" not in fake.calls and "capacity_report" not in fake.calls


def test_private_key_in_ssh_field_is_rejected(tmp_path):
    p = tmp_path / "k"
    p.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc")
    assert planner.read_ssh_key(str(p))[1]


def test_regional_limit_cross_check_blocks_and_degrades_gracefully(tmp_path, store, clock):
    s = make_settings(tmp_path)
    fake = FakeOCI(clock)
    base = fake.limits.get_resource_availability
    from tests.fakes import R, svc
    from types import SimpleNamespace as NS
    fake.limits.get_resource_availability = lambda srv, lim, c, **k: R(NS(available=1, used=3)) if "regional" in lim and "core" in lim else base(srv, lim, c, **k)
    d = planner.discover(s, fake, ApiGate(store, 1800))
    assert "limits_insufficient" in codes(planner.make_plan(s, d))
    def deny(srv, lim, c, **k):
        if "regional" in lim:
            raise svc(404, "NotAuthorizedOrNotFound")
        return base(srv, lim, c, **k)
    fake.limits.get_resource_availability = deny
    d = planner.discover(s, fake, ApiGate(store, 1800))
    p = planner.make_plan(s, d)
    assert "limits_regional_unverified" in codes(p, "WARN") and not p.blocked


def test_chuncheon_home_region_gets_a_warning(tmp_path, store, clock):
    _, _, p = plan_for(tmp_path, store, clock, home="ap-chuncheon-1")
    assert "chuncheon_a1" in codes(p, "WARN")
