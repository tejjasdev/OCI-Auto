"""New in this branch: generated SSH key (kept on the server), instance-principal tenancy auto-detect, exact-request guard."""
import base64
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace as NS

import oci
import pytest

from a1hunter import cli, launcher, ocisetup, planner
from a1hunter.config import load, validate
from a1hunter.gate import ApiGate
from a1hunter.state import Store
from a1hunter.watcher import EXIT_PAUSED
from tests.fakes import COMP, FAKE_PUB, SUBNET, TEN, FakeOCI, make_settings
from tests.test_flow import Env
from tests.test_review_fixes import toml_cfg


# ------------------------------------------------------------------ 1. generated SSH key --------------------------------
def keygen_cfg(tmp_path):
    return toml_cfg(tmp_path, target={"ssh_public_key_file": ""})        # empty = the key made by 'keygen'


def test_keygen_creates_a_private_key_only_the_owner_can_read(tmp_path, capsys):
    cfg = keygen_cfg(tmp_path)
    assert cli.main(["-c", str(cfg), "keygen"]) == 0
    priv, pub = tmp_path / "state" / "ssh" / "oci-a1", tmp_path / "state" / "ssh" / "oci-a1.pub"
    assert stat.S_IMODE(priv.stat().st_mode) == 0o600 and stat.S_IMODE(priv.parent.stat().st_mode) == 0o700
    assert priv.read_text().startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert pub.read_text().startswith("ssh-ed25519 ") and pub.read_text().count("\n") <= 1


def test_keygen_never_prints_the_private_key_it_could_end_up_in_an_agent_transcript(tmp_path, capsys):
    cli.main(["-c", str(keygen_cfg(tmp_path)), "keygen"])
    out = capsys.readouterr().out
    body = (tmp_path / "state" / "ssh" / "oci-a1").read_text().splitlines()[1]
    assert "PRIVATE KEY" not in out and body not in out
    assert str(tmp_path / "state" / "ssh" / "oci-a1") in out and "SHA256:" in out and "scp" in out


def test_keygen_never_overwrites_an_existing_key(tmp_path):
    cfg = keygen_cfg(tmp_path)
    cli.main(["-c", str(cfg), "keygen"])
    before = (tmp_path / "state" / "ssh" / "oci-a1").read_bytes()
    assert cli.main(["-c", str(cfg), "keygen"]) == 1
    assert (tmp_path / "state" / "ssh" / "oci-a1").read_bytes() == before


def test_generated_public_key_matches_the_private_key():
    from cryptography.hazmat.primitives import serialization as s
    from a1hunter import sshkeys
    import tempfile
    d = Path(tempfile.mkdtemp())
    priv, pub = sshkeys.generate(d, "k")
    key = s.load_ssh_private_key(Path(priv).read_bytes(), password=None)
    expect = key.public_key().public_bytes(s.Encoding.OpenSSH, s.PublicFormat.OpenSSH).decode()
    assert Path(pub).read_text().split()[:2] == expect.split()[:2]
    blob = base64.b64decode(expect.split()[1])
    assert sshkeys.fingerprint(Path(pub).read_text()) == "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def test_empty_ssh_path_means_the_generated_key(tmp_path):
    s = load(keygen_cfg(tmp_path))
    assert s.ssh_pub_path == tmp_path / "state" / "ssh" / "oci-a1.pub"
    s2 = load(toml_cfg(tmp_path))
    assert s2.ssh_pub_path == tmp_path / "id.pub"


def test_plan_blocks_if_the_generated_public_key_has_no_private_key_next_to_it(tmp_path, store, clock):
    s = make_settings(tmp_path, target__ssh_public_key_file="")
    sshdir = s.state_dir / "ssh"
    sshdir.mkdir(parents=True)
    (sshdir / "oci-a1.pub").write_text(FAKE_PUB)                              # public only: a VM nobody could log in to
    p = planner.make_plan(s, planner.discover(s, FakeOCI(clock), ApiGate(store, 1800)))
    assert "ssh_private_missing" in {i[1] for i in p.issues if i[0] == "BLOCK"}


def test_plan_shows_fingerprint_and_backup_reminder_for_the_generated_key(tmp_path, store, clock):
    cli.main(["-c", str(keygen_cfg(tmp_path)), "keygen"])
    s = load(keygen_cfg(tmp_path))
    p = planner.make_plan(s, planner.discover(s, FakeOCI(clock), ApiGate(store, 1800)))
    info = [i for i in p.issues if i[1] == "ssh_key_backup"]
    assert info and "SHA256:" in info[0][2] and "cannot recover" in info[0][2].lower()
    assert "ssh_private_missing" not in {i[1] for i in p.issues}


def test_success_hint_points_at_the_generated_private_key(tmp_path, store, clock):
    cli.main(["-c", str(keygen_cfg(tmp_path)), "keygen"])
    e = Env(tmp_path, clock, store, statuses=["AVAILABLE"])
    e.s.target.ssh_public_key_file = ""                                   # use the generated key
    e.disc = planner.discover(e.s, e.fake, e.gate)
    store.arm(planner.make_plan(e.s, e.disc).plan_hash, e.disc["image"]["id"])
    e.fake.net.get_vnic = lambda v, **k: __import__("tests.fakes", fromlist=["R"]).R(NS(private_ip="10.0.0.5", public_ip="203.0.113.9"))
    e.watcher().run(max_requests=2)
    hint = store.s["success"]["ssh_hint"]
    assert f"-i {tmp_path / 'state' / 'ssh' / 'oci-a1'}" in hint and hint.endswith("ubuntu@203.0.113.9")


# ------------------------------------------------------------------ 2. instance principal: tenancy auto-detect ----------
@pytest.fixture
def ip_signer(tmp_path, monkeypatch):
    """A REAL signer class (the SDK does isinstance checks on it) standing in for the instance-principal signer."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = tmp_path / "k.pem"
    key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    class FakeInstanceSigner(oci.signer.Signer):
        def __init__(self, **kw):
            super().__init__(TEN, "ocid1.user.oc1..u", "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99", str(key))
            self.region, self.tenancy_id = "ap-mumbai-1", TEN
    monkeypatch.setattr(oci.auth.signers, "InstancePrincipalsSecurityTokenSigner", FakeInstanceSigner)
    return FakeInstanceSigner


def test_instance_principal_needs_no_tenancy_in_the_config(tmp_path, ip_signer):
    s = make_settings(tmp_path, oci__auth="instance_principal", oci__tenancy_ocid="")
    assert not [e for e in validate(s) if "tenancy" in e]
    c = ocisetup.make_clients(s)
    assert (c.tenancy, c.region) == (TEN, "ap-mumbai-1")


def test_instance_principal_rejects_a_tenancy_that_differs_from_the_instance(tmp_path, ip_signer):
    s = make_settings(tmp_path, oci__auth="instance_principal", oci__tenancy_ocid="ocid1.tenancy.oc1..someoneelse")
    with pytest.raises(ValueError):
        ocisetup.make_clients(s)


# ------------------------------------------------------------------ 3. exact-request guard ('not more, not less') -------
def good(tmp_path):
    s = make_settings(tmp_path)
    disc = {"image": {"id": "ocid1.image.oc1..img", "os": "Canonical Ubuntu"}}
    return s, disc, launcher.build_details(s, disc, "AD-1", "i1")


@pytest.mark.parametrize("mutate", [
    lambda d: setattr(d.shape_config, "ocpus", 1.0), lambda d: setattr(d.shape_config, "memory_in_gbs", 6.0),
    lambda d: setattr(d.source_details, "boot_volume_size_in_gbs", 50), lambda d: setattr(d, "shape", "VM.Standard.E4.Flex"),
    lambda d: setattr(d.source_details, "image_id", "ocid1.image.oc1..other"), lambda d: setattr(d.create_vnic_details, "subnet_id", "ocid1.subnet.oc1..x"),
    lambda d: setattr(d, "compartment_id", "ocid1.compartment.oc1..x"), lambda d: setattr(d.create_vnic_details, "assign_public_ip", True)])
def test_any_deviation_from_the_approved_config_is_refused(tmp_path, mutate):
    s, disc, d = good(tmp_path)
    launcher.assert_exact_request(d, s, disc)               # the untouched request passes
    mutate(d)
    with pytest.raises(launcher.RequestMismatch):
        launcher.assert_exact_request(d, s, disc)


def test_a_request_that_differs_from_the_config_is_never_sent(tmp_path, store, clock, monkeypatch):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    real = launcher.build_details

    def smaller(*a, **k):
        d = real(*a, **k)
        d.shape_config.ocpus, d.shape_config.memory_in_gbs = 1.0, 6.0          # 'helpfully' smaller
        return d
    monkeypatch.setattr(launcher, "build_details", smaller)
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert e.fake.launch_calls == [] and store.s["launch"]["state"] == "none"


# ------------------------------------------------------------------ 4. a broken public key is caught at 'plan', not at launch ---
@pytest.mark.parametrize("line", ["", "ssh-ed25519", "ssh-ed25519 AAAAC3Nza", "ssh-ed25519 !!!notbase64!!! x", "ssh-rsa AAAAC3NzaC1lZDI1NTE5AAAAIA== x",
                                  "ssh-ed25519 AAAA x"])
def test_malformed_public_keys_are_rejected(line):
    from a1hunter import sshkeys
    assert sshkeys.validate_public_line(line)


def test_a_valid_public_key_is_accepted():
    from a1hunter import sshkeys
    from tests.fakes import FAKE_PUB
    assert sshkeys.validate_public_line(FAKE_PUB) is None


def test_plan_blocks_a_truncated_public_key(tmp_path, store, clock):
    s = make_settings(tmp_path)
    Path(s.target.ssh_public_key_file).write_text("ssh-ed25519 AAAAC3Nza truncated")
    p = planner.make_plan(s, planner.discover(s, FakeOCI(clock), ApiGate(store, 1800)))
    assert "ssh_key" in {i[1] for i in p.issues if i[0] == "BLOCK"}


# ------------------------------------------------------------------ 5. the whole daemon flow through the real CLI ----------
@pytest.fixture
def cli_world(tmp_path, monkeypatch):
    """Real CLI + real Store/Watcher/Launcher/Gate; only OCI itself (and time) is faked."""
    import signal
    from tests.conftest import FakeClock
    clock = FakeClock()
    monkeypatch.setattr(cli, "Clock", lambda: clock)
    monkeypatch.setattr(planner, "detect_host", lambda: None)
    fake = FakeOCI(clock, statuses=["OUT_OF_HOST_CAPACITY", "OUT_OF_HOST_CAPACITY", "AVAILABLE"])
    monkeypatch.setattr(cli.Ctx, "clients", lambda self: fake)
    old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    yield NS(cfg=keygen_cfg(tmp_path), fake=fake, clock=clock, state=tmp_path / "state")
    for s, h in old.items():
        signal.signal(s, h)


def approved_hash(world):
    import json
    return json.loads((world.state / "discovery.json").read_text())["plan_hash"]


def test_end_to_end_keygen_plan_arm_launch_success(cli_world, capsys):
    w = cli_world
    assert cli.main(["-c", str(w.cfg), "keygen"]) == 0
    assert cli.main(["-c", str(w.cfg), "plan"]) == 0                                  # READY (no [BLOCK])
    assert "READY" in capsys.readouterr().out
    h = approved_hash(w)
    assert cli.main(["-c", str(w.cfg), "watch", "--arm-launch", "--approve-plan-hash", h]) == 0
    # exactly the configured VM, with the generated public key, after two 'no capacity' reports
    (d, tok), = w.fake.launch_calls
    assert (d.shape, d.shape_config.ocpus, d.shape_config.memory_in_gbs, d.source_details.boot_volume_size_in_gbs) == ("VM.Standard.A1.Flex", 2.0, 12.0, 140)
    assert d.metadata["ssh_authorized_keys"] == (w.state / "ssh" / "oci-a1.pub").read_text().strip() and tok
    assert w.fake.calls.count("capacity_report") == 3
    gaps = [b - a for a, b in zip(w.fake.request_times, w.fake.request_times[1:])]
    assert all(g >= 300 for g in gaps)
    import json
    ok = json.loads((w.state / "success.json").read_text())
    assert ok["matches_request"] is True and ok["instance_id"]
    # the daemon is finished: a second start never launches again
    assert cli.main(["-c", str(w.cfg), "watch"]) == 0 and len(w.fake.launch_calls) == 1


def test_end_to_end_wrong_hash_launches_nothing(cli_world):
    w = cli_world
    cli.main(["-c", str(w.cfg), "keygen"]); cli.main(["-c", str(w.cfg), "plan"])
    assert cli.main(["-c", str(w.cfg), "watch", "--arm-launch", "--approve-plan-hash", "0000000000000000"]) == 1
    assert w.fake.launch_calls == [] and w.fake.request_times == []


def test_end_to_end_watch_only_never_launches_even_when_available(cli_world, monkeypatch):
    w = cli_world
    cli.main(["-c", str(w.cfg), "keygen"]); cli.main(["-c", str(w.cfg), "plan"])
    monkeypatch.setattr(cli.Watcher, "run", lambda self, **k: self.__class__._run(self, max_requests=4))
    assert cli.main(["-c", str(w.cfg), "watch"]) == 0
    assert w.fake.launch_calls == [] and w.fake.calls.count("capacity_report") == 4


def test_end_to_end_plan_is_blocked_without_the_private_key(cli_world):
    w = cli_world
    cli.main(["-c", str(w.cfg), "keygen"])
    (w.state / "ssh" / "oci-a1").unlink()                                              # someone deleted the private key
    assert cli.main(["-c", str(w.cfg), "plan"]) == 1


# ------------------------------------------------------------------ 6. found in the PR review -----------------------------
def test_plan_sees_a_repaired_ssh_key_immediately_instead_of_a_stale_discovery(cli_world):
    """plan -> BLOCK (private key gone) -> restore key -> plan must be READY at once, not after the 10-minute reuse window."""
    w = cli_world
    cli.main(["-c", str(w.cfg), "keygen"])
    priv = w.state / "ssh" / "oci-a1"
    data = priv.read_bytes()
    priv.unlink()
    assert cli.main(["-c", str(w.cfg), "plan"]) == 1
    fd = os.open(priv, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    assert cli.main(["-c", str(w.cfg), "plan"]) == 0          # READY right away (a changed key state forces a fresh look)


def test_every_key_in_a_multi_key_file_is_validated(tmp_path):
    from a1hunter import sshkeys
    sshkeys.generate(tmp_path, "a"); sshkeys.generate(tmp_path, "b")
    a, b = (tmp_path / "a.pub").read_text().strip(), (tmp_path / "b.pub").read_text().strip()
    both = tmp_path / "both.pub"
    both.write_text(a + "\n" + b + "\n")
    assert planner.read_ssh_key(str(both))[1] is None                                  # two good keys: fine
    both.write_text(a + "\nssh-ed25519 AAAAC3Nza truncated\n")
    err = planner.read_ssh_key(str(both))[1]
    assert err and "line 2" in err                                                      # the broken one is named
