import json

import pytest

from a1hunter import cli, planner
from a1hunter.config import ConfigError, load, validate, Settings
from tests.fakes import COMP, SUBNET, FakeOCI, make_settings


def write_cfg(tmp_path, extra=""):
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA x")
    p = tmp_path / "config.toml"
    p.write_text(f'''
[target]
compartment_id = "{COMP}"
ssh_public_key_file = "{key}"
[network]
subnet_id = "{SUBNET}"
[entitlement]
account_type = "always_free"
acknowledged = true
[paths]
state_dir = "{tmp_path / 'state'}"
{extra}''')
    return p


def test_valid_minimal_config_loads(tmp_path):
    s = load(write_cfg(tmp_path))
    assert (s.target.ocpus, s.target.memory_gb, s.target.boot_volume_gb) == (2, 12, 140)
    assert s.watch.capacity_poll_interval_seconds == 300 and s.network.assign_public_ip is False


@pytest.mark.parametrize("extra,needle", [
    ("[watch]\ncapacity_poll_interval_seconds = 60", "capacity_poll_interval_seconds"),
    ("[watch]\nthrottle_cooldown_seconds = 600", "throttle_cooldown_seconds"),
    ("[watch]\njitter_max_seconds = -5", "positive-only"),
    ("[bogus]\nx = 1", "unknown section"),
])
def test_unsafe_or_unknown_settings_rejected(tmp_path, extra, needle):
    with pytest.raises(ConfigError) as e:
        load(write_cfg(tmp_path, extra))
    assert needle in str(e.value)


def bad(**over):
    s = make_settings(__import__("pathlib").Path("/tmp"))
    for k, v in over.items():
        sec, attr = k.split("__"); setattr(getattr(s, sec), attr, v)
    return validate(s)


def test_validation_rules():
    assert not bad()
    assert any("shape" in e for e in bad(target__shape="VM.Standard.E4.Flex"))
    assert any("exceeds your declared entitlement" in e for e in bad(target__ocpus=4))
    assert any("memory per OCPU" in e for e in bad(target__memory_gb=200, entitlement__a1_memory_gb_limit=500, target__ocpus=2))
    assert any("boot_volume_gb" in e for e in bad(target__boot_volume_gb=49))
    assert any("exceeds declared storage" in e for e in bad(target__boot_volume_gb=250))
    assert any("0.0.0.0/0" in e for e in bad(network__ssh_source_cidr="0.0.0.0/0"))
    assert any("0.0.0.0/0" in e for e in bad(network__ssh_source_cidr="::/0"))
    assert any("not a valid CIDR" in e for e in bad(network__ssh_source_cidr="home"))
    assert any("public_ip_cost_ack" in e for e in bad(network__assign_public_ip=True, network__ssh_source_cidr="203.0.113.7/32"))
    assert any("ssh_source_cidr" in e for e in bad(network__assign_public_ip=True, network__public_ip_cost_ack=True))
    assert not bad(network__assign_public_ip=True, network__public_ip_cost_ack=True, network__ssh_source_cidr="203.0.113.7/32")
    assert any("home_region_only" in e for e in bad(target__home_region_only=False))
    assert any("valid OCID" in e for e in bad(target__compartment_id="not-an-ocid"))
    assert any("subnet_id" in e for e in bad(network__subnet_id=""))


def test_cli_status_and_doctor_offline_make_no_oci_calls(tmp_path, capsys, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = tmp_path / "throwaway.pem"                       # generated for this test only; never a real key
    key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key.chmod(0o600)
    ocicfg = tmp_path / "ociconfig"
    ocicfg.write_text(f"[DEFAULT]\nuser=ocid1.user.oc1..u\nfingerprint=aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99\n"
                      f"tenancy=ocid1.tenancy.oc1..t\nregion=ap-mumbai-1\nkey_file={key}\n")
    cfg = write_cfg(tmp_path, f'[oci]\nconfig_file = "{ocicfg}"')
    monkeypatch.setattr(cli, "make_clients", lambda s: pytest.fail("must not build OCI clients"))
    assert cli.main(["-c", str(cfg), "status"]) == 0
    assert "launch armed         : False" in capsys.readouterr().out
    assert cli.main(["-c", str(cfg), "doctor", "--offline"]) == 0
    assert "no OCI call was made" in capsys.readouterr().out
    key.chmod(0o644)                                        # a world-readable API key must fail the doctor
    assert cli.main(["-c", str(cfg), "doctor", "--offline"]) == 1


def test_watch_refuses_without_discovery(tmp_path):
    with pytest.raises(SystemExit) as e:
        cli.main(["-c", str(write_cfg(tmp_path)), "watch"])
    assert "plan" in str(e.value)


@pytest.fixture
def armed_env(tmp_path, monkeypatch, clock):
    cfg = write_cfg(tmp_path)
    s = load(cfg)
    monkeypatch.setattr(planner, "detect_host", lambda: None)
    fake = FakeOCI(clock)
    from a1hunter.gate import ApiGate
    from a1hunter.state import Store
    st = Store(s.state_dir, clock); st.load()
    d = planner.discover(s, fake, ApiGate(st, 1800))
    plan = planner.make_plan(s, d)
    cli.save_discovery(st, d, plan.plan_hash)
    monkeypatch.setattr(cli.Ctx, "clients", lambda self: fake)
    ran = {}
    monkeypatch.setattr(cli.Watcher, "run", lambda self, **k: ran.setdefault("armed", bool(self.store.s["armed"])) and 0 or 0)
    return cfg, plan, ran


def state(tmp_path):
    return json.loads((tmp_path / "state" / "state.json").read_text())


def test_watch_without_flag_is_never_armed_even_if_state_says_so(tmp_path, armed_env):
    cfg, plan, ran = armed_env
    import a1hunter.state as stmod
    st = stmod.Store(tmp_path / "state"); st.load(); st.arm(plan.plan_hash)          # stale approval from an earlier run
    cli.main(["-c", str(cfg), "watch"])
    assert ran["armed"] is False and state(tmp_path)["armed"] is None


def test_arm_requires_exact_plan_hash(tmp_path, armed_env, capsys):
    cfg, plan, ran = armed_env
    assert cli.main(["-c", str(cfg), "watch", "--arm-launch", "--approve-plan-hash", "deadbeef"]) == 1
    assert state(tmp_path)["armed"] is None and not ran
    assert cli.main(["-c", str(cfg), "watch", "--arm-launch", "--approve-plan-hash", plan.plan_hash]) == 0
    assert ran["armed"] is True


def test_arm_refused_non_interactively_without_hash(tmp_path, armed_env, monkeypatch):
    cfg, _, ran = armed_env
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: False})())
    assert cli.main(["-c", str(cfg), "watch", "--arm-launch"]) == 1 and not ran


def test_changed_config_invalidates_plan(tmp_path, armed_env):
    cfg, plan, _ = armed_env
    cfg.write_text(cfg.read_text().replace("[network]", "[network]\nnsg_ids = []\n") + "\n[target]\nocpus = 1\n" if False else cfg.read_text().replace('compartment_id = "', 'boot_volume_gb = 100\ncompartment_id = "'))
    with pytest.raises(SystemExit) as e:
        cli.main(["-c", str(cfg), "watch", "--arm-launch", "--approve-plan-hash", plan.plan_hash])
    assert "config changed" in str(e.value)


def test_resolve_not_created_needs_typed_phrase(tmp_path, armed_env, monkeypatch):
    cfg, _, _ = armed_env
    import a1hunter.state as stmod
    st = stmod.Store(tmp_path / "state"); st.load()
    st.s["launch"].update(state="uncertain", intent={"id": "x", "token": "t"}); st.save(); st.pause("u", ["a"])
    assert cli.main(["-c", str(cfg), "resolve", "--not-created", "--confirm", "yes"]) == 1
    assert state(tmp_path)["launch"]["state"] == "uncertain"
    assert cli.main(["-c", str(cfg), "resolve", "--not-created", "--confirm", cli.RESOLVE_PHRASE]) == 0
    s = state(tmp_path)
    assert s["launch"]["state"] == "failed_definite" and s["armed"] is None and s["pause"] is None


def test_resume_clears_pause_but_never_arms_and_refuses_uncertain(tmp_path, armed_env):
    cfg, plan, _ = armed_env
    import a1hunter.state as stmod
    st = stmod.Store(tmp_path / "state"); st.load(); st.pause("manual", ["do it"])
    assert cli.main(["-c", str(cfg), "resume"]) == 1                          # needs the explicit flag
    assert cli.main(["-c", str(cfg), "resume", "--ack-manual-action"]) == 0
    s = state(tmp_path)
    assert s["pause"] is None and s["armed"] is None
    st = stmod.Store(tmp_path / "state"); st.load(); st.s["launch"]["state"] = "uncertain"; st.pause("u", []); st.save()
    assert cli.main(["-c", str(cfg), "resume", "--ack-manual-action"]) == 1


def test_corrupt_state_stops_every_command(tmp_path):
    cfg = write_cfg(tmp_path)
    (tmp_path / "state").mkdir(); (tmp_path / "state" / "state.json").write_text("garbage")
    with pytest.raises(SystemExit) as e:
        cli.main(["-c", str(cfg), "status"])
    assert "will NOT guess or reset" in str(e.value)


@pytest.mark.parametrize("ocid", [
    "ocid1.tenancy.oc1..aaaaaaaabbbbccccddddeeeeffffgggghhhhiiiijjjjkkkkllllmmmmnnnn",          # root compartment == tenancy OCID
    "ocid1.compartment.oc1..aaaaaaaabbbbccccddddeeeeffffgggghhhhiiiijjjjkkkkllllmmmmnnnn",
    "ocid1.subnet.oc1.ap-mumbai-1.aaaaaaaabbbbccccddddeeeeffffgggghhhhiiiijjjjkkkkllllmmmm"])
def test_realistic_ocid_shapes_are_accepted(ocid):
    from a1hunter.config import _is_ocid
    assert _is_ocid(ocid)


@pytest.mark.parametrize("bad", ["", "ocid1.tenancy", "OCID1.tenancy.oc1..abc", "ocid1.tenancy.oc1..ab c", "ocid2.tenancy.oc1..abc", "https://x"])
def test_malformed_ocids_are_rejected(bad):
    from a1hunter.config import _is_ocid
    assert not _is_ocid(bad)
