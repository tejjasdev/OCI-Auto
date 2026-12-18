"""Regression tests for the findings of the code review (each one failed before its fix)."""
import json
import subprocess
import time

import oci
import pytest

from a1hunter import cli, inventory, planner
from a1hunter.clock import Clock
from a1hunter.config import ConfigError, load, validate
from a1hunter.gate import ApiGate
from a1hunter.state import Store
from a1hunter.watcher import EXIT_OK, EXIT_PAUSED, Watcher
from tests.fakes import COMP, SUBNET, FakeOCI, make_settings, svc
from tests.test_flow import Env


def toml_cfg(tmp_path, **over):
    base = {"target": {"compartment_id": COMP, "ssh_public_key_file": str(tmp_path / "id.pub")},
            "network": {"subnet_id": SUBNET},
            "entitlement": {"account_type": "always_free", "acknowledged": True},
            "paths": {"state_dir": str(tmp_path / "state")}}
    (tmp_path / "id.pub").write_text("ssh-ed25519 AAAA x")
    for sec, kv in over.items():
        base.setdefault(sec, {}).update(kv)
    text = "".join(f"[{s}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in kv.items()) for s, kv in base.items())
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


# ---- 1. wrong value types must be rejected (a string "false" is truthy in Python) -------------------------------
@pytest.mark.parametrize("sec,key,val", [
    ("entitlement", "acknowledged", "false"), ("network", "assign_public_ip", "no"),
    ("watch", "strict_config_echo", "false"), ("target", "ocpus", "2"), ("entitlement", "a1_ocpu_limit", "2"),
    ("target", "display_name", 5), ("network", "nsg_ids", "x"), ("target", "availability_domains", [1]),
    ("target", "boot_volume_gb", 140.5), ("watch", "capacity_poll_interval_seconds", "300")])
def test_wrong_types_are_config_errors(tmp_path, sec, key, val):
    with pytest.raises(ConfigError) as e:
        load(toml_cfg(tmp_path, **{sec: {key: val}}))
    assert key in str(e.value) and "type" in str(e.value).lower()


def test_int_is_accepted_where_float_is_expected(tmp_path):
    assert load(toml_cfg(tmp_path, target={"ocpus": 2, "memory_gb": 12})).target.ocpus == 2


# ---- 2. read-only commands must never write the state file (lost-update race with a running watcher) ------------
def test_status_never_writes_state(tmp_path):
    cfg = toml_cfg(tmp_path)
    st = Store(tmp_path / "state", Clock()); st.load(); st.start_cooldown(1800, "429 test")
    before = (tmp_path / "state" / "state.json").read_bytes()
    time.sleep(0.05)
    assert cli.main(["-c", str(cfg), "status"]) == 0
    assert (tmp_path / "state" / "state.json").read_bytes() == before


def test_status_on_fresh_install_creates_nothing(tmp_path):
    cfg = toml_cfg(tmp_path)
    assert cli.main(["-c", str(cfg), "status"]) == 0
    assert not (tmp_path / "state").exists()


# ---- 3. stop must not signal a pid unless the lock is really held ------------------------------------------------
def test_stop_does_not_kill_unrelated_process_with_a_stale_pid(tmp_path, capsys):
    cfg = toml_cfg(tmp_path)
    (tmp_path / "state").mkdir()
    victim = subprocess.Popen(["sleep", "30"])
    try:
        (tmp_path / "state" / "watcher.lock").write_text(str(victim.pid))     # stale lock file, nobody holds the lock
        cli.main(["-c", str(cfg), "stop"])
        time.sleep(0.2)
        assert victim.poll() is None, "stop killed an unrelated process"
        assert "No running watcher" in capsys.readouterr().out
    finally:
        victim.kill()


def test_status_does_not_report_a_stale_pid_as_running(tmp_path, capsys):
    cfg = toml_cfg(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "watcher.lock").write_text("1")                      # pid 1 always exists
    cli.main(["-c", str(cfg), "status", "--json"])
    assert json.loads(capsys.readouterr().out)["watcher_running"] is False


# ---- 4. a newer platform image must not invalidate the approval at the worst moment ------------------------------
def test_newer_image_published_while_waiting_does_not_block_the_approved_launch(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.images = ["ocid1.image.oc1..newerxx", "ocid1.image.oc1..img"]        # Oracle published a newer image
    assert e.watcher().run(max_requests=3) == EXIT_OK
    (d, _), = e.fake.launch_calls
    assert d.source_details.image_id == "ocid1.image.oc1..img"                 # the APPROVED image, not the newest


# ---- 5. launch accepted but not RUNNING is not a success; tracking tolerates transient errors ---------------------
def test_accepted_but_never_running_is_not_reported_as_success(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.instance_state = "PROVISIONING"
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert store.s["launch"]["state"] == "submitted" and store.s["success"] is None
    assert len(e.fake.launch_calls) == 1


@pytest.mark.parametrize("err", [svc(404, "NotAuthorizedOrNotFound"), svc(503, "ServiceUnavailable"), oci.exceptions.RequestException("net")])
def test_transient_error_right_after_launch_does_not_lose_the_instance(tmp_path, store, clock, err):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.get_instance_errors = [err]
    assert e.watcher().run(max_requests=3) == EXIT_OK
    assert store.s["launch"]["state"] == "succeeded" and len(e.fake.launch_calls) == 1


def test_unexpected_exception_pauses_instead_of_crashing(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.list_instances_error = RuntimeError("boom")
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert e.fake.launch_calls == [] and "boom" in store.s["pause"]["reason"]


# ---- 6. 401 is an authentication problem, not an 'uninspectable compartment' ------------------------------------
def test_401_during_inventory_is_raised_not_swallowed(store, clock):
    f = FakeOCI(clock)
    f.list_instances_error = svc(401, "NotAuthenticated")
    with pytest.raises(oci.exceptions.ServiceError):
        inventory.collect(ApiGate(store, 1800), f, "ocid1.tenancy.oc1..tenant", ["AD-1"], pace=0)


# ---- 7. empty AD list ---------------------------------------------------------------------------------------------
def test_no_availability_domains_pauses_cleanly(tmp_path, store, clock):
    e = Env(tmp_path, clock, store)
    e.disc["ads"] = []
    assert e.watcher().run(max_requests=2) == EXIT_PAUSED
    assert e.fake.calls == []


# ---- 8. suspend/resume must not stretch cooldowns on Linux ---------------------------------------------------------
def test_clock_uses_boottime_so_suspend_counts_as_elapsed(monkeypatch):
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime", lambda c: 123.0 if c == 7 else 0.0)
    assert Clock().mono() == 123.0


# ---- 9. resolve works for a crash-left 'intent' ------------------------------------------------------------------
def test_resolve_accepts_intent_left_by_a_crash(tmp_path):
    cfg = toml_cfg(tmp_path)
    st = Store(tmp_path / "state", Clock()); st.load()
    st.s["launch"].update(state="intent", intent={"id": "x", "token": "t"}); st.save()
    assert cli.main(["-c", str(cfg), "resolve", "--not-created", "--confirm", cli.RESOLVE_PHRASE]) == 0
    assert json.loads((tmp_path / "state" / "state.json").read_text())["launch"]["state"] == "failed_definite"


# ---- 10. approval must cover the entitlement numbers too ----------------------------------------------------------
def test_plan_hash_covers_entitlement(tmp_path, store, clock):
    s = make_settings(tmp_path)
    d = planner.discover(s, FakeOCI(clock), ApiGate(store, 1800))
    h = planner.plan_hash(s, d)
    s.entitlement.a1_ocpu_limit = 4
    assert planner.plan_hash(s, d) != h


# ---- 11. emergency disarm of a RUNNING watcher (another process cannot edit its memory) ---------------------------
def test_disarm_flag_stops_a_pending_launch(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    store.flag_path("disarm").write_text("x")
    assert e.watcher().run(max_requests=3) == EXIT_OK
    assert e.fake.launch_calls == [] and store.s["armed"] is None and not store.flag_path("disarm").exists()


def test_disarm_command_creates_the_flag(tmp_path):
    cfg = toml_cfg(tmp_path)
    assert cli.main(["-c", str(cfg), "disarm"]) == 0
    assert (tmp_path / "state" / "disarm.flag").exists()


# ---- 12. logs must not grow forever ------------------------------------------------------------------------------
def test_append_line_rotates(tmp_path):
    from a1hunter.util import append_line
    p = tmp_path / "x.log"
    for _ in range(300):
        append_line(p, "x" * 100, max_bytes=10_000)
    assert p.stat().st_size <= 10_100 and (tmp_path / "x.log.1").exists()


def test_launch_attempt_history_is_trimmed(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    store.s["launch"]["attempts"] = [clock.wall() - 90_000] * 50           # old attempts
    e.watcher().run(max_requests=2)
    assert len(store.s["launch"]["attempts"]) <= 2


# ---- 13. transport errors in plan/discover/check give a friendly stop, not a traceback ----------------------------
def test_network_error_during_plan_is_a_clean_stop(tmp_path, monkeypatch, capsys):
    cfg = toml_cfg(tmp_path)
    monkeypatch.setattr(cli.Ctx, "clients", lambda self: object())
    monkeypatch.setattr(planner, "discover", lambda *a, **k: (_ for _ in ()).throw(oci.exceptions.RequestException("conn refused")))
    assert cli.main(["-c", str(cfg), "plan"]) == 2
    assert "network" in capsys.readouterr().out.lower()


def test_check_does_not_use_up_the_slot_if_auth_setup_fails(tmp_path, monkeypatch):
    cfg = toml_cfg(tmp_path)
    s = load(cfg)
    st = Store(s.state_dir, Clock()); st.load()
    cli.save_discovery(st, {"ads": ["AD-1"], "region": "r", "tenancy": "t", "image": {"id": "ocid1.image.oc1..img"}, "ssh_key_sha256": "x"},
                       planner.plan_hash(s, {"ads": ["AD-1"], "region": "r", "tenancy": "t", "image": {"id": "ocid1.image.oc1..img"}, "ssh_key_sha256": "x"}))
    monkeypatch.setattr(cli.Ctx, "clients", lambda self: (_ for _ in ()).throw(SystemExit("auth setup failed")))
    with pytest.raises(SystemExit):
        cli.main(["-c", str(cfg), "check"])
    st2 = Store(s.state_dir, Clock()); st2.load()
    assert st2.capacity_wait_remaining() == 0


# ---- 14. configurable discovery pacing ---------------------------------------------------------------------------
def test_discovery_pace_is_validated():
    s = make_settings(__import__("pathlib").Path("/tmp"))
    s.watch.discovery_pace_seconds = -1
    assert any("discovery_pace_seconds" in e for e in validate(s))


# ---- 15. editing [entitlement] must not trigger a full re-discovery (hash covers it, discovery inputs do not) --------
def test_plan_reuses_discovery_when_only_entitlement_changes(tmp_path, monkeypatch):
    cfg = toml_cfg(tmp_path)
    s = load(cfg)
    clock = Clock()
    st = Store(s.state_dir, clock); st.load()
    monkeypatch.setattr(planner, "detect_host", lambda: None)
    fake = FakeOCI(clock)
    d = planner.discover(s, fake, ApiGate(st, 1800))
    cli.save_discovery(st, d, planner.plan_hash(s, d), planner.inputs_hash(s))
    monkeypatch.setattr(cli.Ctx, "clients", lambda self: pytest.fail("must not re-discover"))
    assert cli.main(["-c", str(cfg), "plan"]) in (0, 1)                 # reuses the fresh discovery: clients() never called
    s2 = load(cfg)
    assert planner.inputs_hash(s2) == planner.inputs_hash(s)
    s2.entitlement.a1_ocpu_limit = 4
    assert planner.inputs_hash(s2) == planner.inputs_hash(s) and planner.plan_hash(s2, d) != planner.plan_hash(s, d)
    s2.target.boot_volume_gb = 100
    assert planner.inputs_hash(s2) != planner.inputs_hash(s)


# ---- 16. success output tells you how to connect ------------------------------------------------------------------
def test_success_record_has_ssh_hint_and_request_match(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.net.get_vnic = lambda v, **k: __import__("tests.fakes", fromlist=["R"]).R(
        type("V", (), {"private_ip": "10.0.0.5", "public_ip": "203.0.113.9"})())
    e.watcher().run(max_requests=2)
    info = store.s["success"]
    assert info["matches_request"] is True
    assert info["ssh_hint"] == "ssh -i <your-private-key> ubuntu@203.0.113.9"
