"""End-to-end safety flows: watcher + launcher + gate + persistent state against an in-memory fake OCI."""
import oci
import pytest

from a1hunter import planner
from a1hunter.gate import ApiGate
from a1hunter.launcher import Launcher, Outcome, classify_launch_error
from a1hunter.state import Store
from a1hunter.watcher import EXIT_OK, EXIT_PAUSED, Watcher
from tests.fakes import FakeOCI, make_settings, svc


@pytest.fixture(autouse=True)
def no_imds(monkeypatch):
    monkeypatch.setattr(planner, "detect_host", lambda: None)


class Env:
    def __init__(self, tmp_path, clock, store, armed=False, ads=("AD-1",), **fake_kw):
        self.clock, self.store = clock, store
        self.s = make_settings(tmp_path)
        self.fake = FakeOCI(clock, ads=ads, **fake_kw)
        self.gate = ApiGate(store, 1800)
        self.disc = planner.discover(self.s, self.fake, self.gate)
        self.plan = planner.make_plan(self.s, self.disc)
        assert not self.plan.blocked, self.plan.issues
        self.fake.calls.clear(); self.gate.labels.clear()
        if armed:
            store.arm(self.plan.plan_hash, self.disc["image"]["id"])   # same as the CLI: the approved image is pinned
        self.logs = []

    def watcher(self, rerun=False):
        st = Store(self.store.dir, self.clock) if rerun else self.store
        if rerun:
            st.load(); self.store = st; self.gate = ApiGate(st, 1800)
        w = Watcher(self.s, self.fake, self.gate, st, self.disc, log=self.logs.append)
        return w


def test_watch_only_never_launches_even_when_available(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, statuses=["AVAILABLE"])
    code = e.watcher().run(max_requests=3)
    assert e.fake.launch_calls == [] and "launch_instance" not in e.fake.calls
    assert any("NOT armed" in l for l in e.logs)


def test_request_policy_five_minute_spacing_only_capacity_calls_round_robin(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, ads=("AD-1", "AD-2", "AD-3"), statuses=["OUT_OF_HOST_CAPACITY"])
    e.watcher().run(max_requests=7)
    gaps = [b - a for a, b in zip(e.fake.request_times, e.fake.request_times[1:])]
    assert len(e.fake.request_times) == 7 and all(g >= 300 for g in gaps)
    assert set(e.fake.calls) == {"capacity_report"}                 # NOTHING else during normal polling
    seq = [l.split("]")[0][1:] for l in e.logs if l.startswith("[AD")]
    assert seq == ["AD-1", "AD-2", "AD-3", "AD-1", "AD-2", "AD-3", "AD-1"]


def test_jitter_is_positive_only(tmp_path, store, clock):
    e = Env(tmp_path, clock, store)
    e.s.watch.jitter_max_seconds = 30
    e.watcher().run(max_requests=5)
    assert all(g >= 300 for g in [b - a for a, b in zip(e.fake.request_times, e.fake.request_times[1:])])


def test_restart_does_not_allow_a_faster_request(tmp_path, store, clock):
    e = Env(tmp_path, clock, store)
    e.watcher().run(max_requests=1)
    t0 = e.fake.request_times[0]
    clock.advance(10)                                               # crash + restart 10s later
    e.watcher(rerun=True).run(max_requests=1)
    assert e.fake.request_times[1] - t0 >= 300


def test_429_on_capacity_report_cools_down_30min_and_makes_no_calls(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, statuses=[svc(429, "TooManyRequests"), "OUT_OF_HOST_CAPACITY"])
    e.watcher().run(max_requests=2)
    t = e.fake.request_times
    assert len(t) == 2 and t[1] - t[0] >= 1800
    assert e.fake.calls == ["capacity_report", "capacity_report"]


def test_cooldown_survives_process_restart_and_clock_rollback(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, statuses=[svc(429, "TooManyRequests"), "OUT_OF_HOST_CAPACITY"])
    e.watcher().run(max_requests=1)
    clock.advance(60)
    clock.jump_wall(-5 * 3600)                                      # clock set back 5h, then "docker restart"
    e.watcher(rerun=True).run(max_requests=1)
    m = e.fake.request_monos
    assert len(m) == 2
    assert m[1] - m[0] >= 1800          # REAL elapsed time (monotonic) between the 429 and the next request


def test_other_report_for_different_ocpu_cannot_launch(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"], report_ocpus=4.0, report_mem=24.0)
    e.watcher().run(max_requests=2)
    assert e.fake.launch_calls == [] and e.watcher().bad_streak == 0


def test_armed_available_makes_exactly_one_launch_with_token_persisted_first(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    seen = {}

    def on_launch(details, kw):          # runs INSIDE the launch call: state must already be on disk
        import json
        disk = json.loads(store.path.read_text())["launch"]
        seen.update(state=disk["state"], token=disk["intent"]["token"], sent=kw["opc_retry_token"])
    e.fake.on_launch = on_launch
    code = e.watcher().run(max_requests=5)
    assert code == EXIT_OK and len(e.fake.launch_calls) == 1
    assert seen["state"] == "intent" and seen["token"] == seen["sent"]
    d, _ = e.fake.launch_calls[0]
    assert (d.shape_config.ocpus, d.shape_config.memory_in_gbs, d.source_details.boot_volume_size_in_gbs) == (2.0, 12.0, 140)
    assert d.freeform_tags["created-by"] == "oci-a1-hunter"
    # success disarms and stops monitoring
    assert store.s["launch"]["state"] == "succeeded" and store.s["armed"] is None
    assert (store.dir / "success.json").exists()


def test_after_success_nothing_launches_again(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.watcher().run(max_requests=2)
    e.watcher(rerun=True).run(max_requests=5)
    assert len(e.fake.launch_calls) == 1


@pytest.mark.parametrize("exc", [
    oci.exceptions.ConnectTimeout("t"), TimeoutError("t"), ConnectionResetError("x"),
    svc(500, "InternalError", "Internal error"), svc(502, "BadGateway"), svc(409, "Conflict"), svc(408, "RequestTimeout")])
def test_ambiguous_launch_outcomes_stop_everything_and_never_duplicate(tmp_path, store, clock, exc):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.launch_script = [exc]
    assert e.watcher().run(max_requests=5) == EXIT_PAUSED
    assert store.s["launch"]["state"] == "uncertain" and store.s["armed"] is None
    assert any("intent-id=" in a for a in store.s["pause"]["actions"])
    n_calls = len(e.fake.calls)
    clock.advance(10_000)
    assert e.watcher(rerun=True).run(max_requests=5) == EXIT_PAUSED     # restart stays paused
    assert len(e.fake.launch_calls) == 1 and len(e.fake.calls) == n_calls   # no new API traffic at all


def test_crash_during_launch_is_treated_as_uncertain_on_restart(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True)
    store.s["launch"].update(state="intent", intent={"id": "abc", "token": "t"})
    store.save()
    assert e.watcher(rerun=True).run(max_requests=2) == EXIT_PAUSED
    assert e.fake.calls == [] and e.store.s["launch"]["state"] == "uncertain"


def test_out_of_host_capacity_is_definite_and_waits_for_new_report_and_gap(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.launch_script = [svc(500, "InternalError", "Out of host capacity.")]
    e.watcher().run(max_requests=2)                                  # 2nd AVAILABLE only ~5 min later
    assert len(e.fake.launch_calls) == 1                             # min gap (15 min) not reached
    assert store.s["launch"]["state"] == "failed_definite" and store.s["pause"] is None
    assert any("minimum gap" in l for l in e.logs)
    e.watcher().run(max_requests=3)                                  # keeps monitoring; gap (15 min) passes
    assert len(e.fake.launch_calls) >= 2


def test_daily_cap_limits_launch_attempts(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.s.watch.max_launch_attempts_per_day = 2
    e.fake.launch_script = [svc(500, "InternalError", "Out of host capacity.")] * 20
    e.watcher().run(max_requests=40)
    assert len(e.fake.launch_calls) == 2


@pytest.mark.parametrize("status,code", [(401, "NotAuthenticated"), (403, "NotAuthorized"), (400, "LimitExceeded"), (404, "NotAuthorizedOrNotFound")])
def test_quota_permission_auth_errors_on_launch_stop_the_process(tmp_path, store, clock, status, code):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.launch_script = [svc(status, code)]
    assert e.watcher().run(max_requests=5) == EXIT_PAUSED
    assert len(e.fake.launch_calls) == 1 and store.s["pause"]


def test_429_on_launch_verifies_nothing_exists_before_continuing(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE", "OUT_OF_HOST_CAPACITY"])
    e.fake.launch_script = [svc(429, "TooManyRequests")]
    e.watcher().run(max_requests=2)
    assert store.s["launch"]["state"] == "failed_definite"          # verified: no tagged instance exists
    assert len(e.fake.launch_calls) == 1
    verify_idx = e.fake.calls.index("list_instances", e.fake.calls.index("launch_instance"))
    assert verify_idx > e.fake.calls.index("launch_instance")


def test_429_during_final_revalidation_blocks_launch_and_every_call_for_30_minutes(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE", "OUT_OF_HOST_CAPACITY"])
    e.fake.list_instances_error = svc(429, "TooManyRequests")
    e.watcher().run(max_requests=2)
    assert e.fake.launch_calls == []
    i429 = e.fake.calls.index("list_instances")
    t429 = e.fake.calls.times[i429]
    after = e.fake.calls.times[i429 + 1:]
    assert after and min(after) - t429 >= 1800          # NOT ONE call (not even a health check) inside the window
    assert store.s["cooldown"]["reason"].startswith("429")


def test_approved_image_vanishing_before_launch_pauses_without_launching(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.images = ["ocid1.image.oc1..different"]                  # the approved image is gone
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert e.fake.launch_calls == [] and "image" in store.s["pause"]["actions"][0].lower()


def test_budget_exhausted_between_plan_and_launch_pauses(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    e.fake.a1 = [(2, 12)]                                           # someone created an A1 meanwhile
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert e.fake.launch_calls == [] and "a1_over_allowance" in store.s["pause"]["actions"][0]


def test_pending_manual_action_stops_provisioning_and_survives_restart(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, armed=True, statuses=["AVAILABLE"])
    store.pause("route table needs a rule", ["add it in the Console"])
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED
    assert e.watcher(rerun=True).run(max_requests=3) == EXIT_PAUSED
    assert e.fake.calls == []


@pytest.mark.parametrize("status", ["HARDWARE_NOT_SUPPORTED", "SOMETHING_NEW"])
def test_unsupported_or_unknown_status_pauses(tmp_path, store, clock, status):
    e = Env(tmp_path, clock, store, armed=True, statuses=[status])
    assert e.watcher().run(max_requests=3) == EXIT_PAUSED and e.fake.launch_calls == []


@pytest.mark.parametrize("status", [401, 403, 404, 400])
def test_auth_and_config_errors_on_capacity_report_stop_without_retry(tmp_path, store, clock, status):
    e = Env(tmp_path, clock, store, statuses=[svc(status, "X")])
    assert e.watcher().run(max_requests=5) == EXIT_PAUSED
    assert e.fake.calls == ["capacity_report"]


def test_repeated_server_errors_pause_instead_of_looping(tmp_path, store, clock):
    e = Env(tmp_path, clock, store, statuses=[svc(503, "ServiceUnavailable")])
    assert e.watcher().run(max_requests=10) == EXIT_PAUSED
    assert e.fake.calls == ["capacity_report"] * 3
    assert all(b - a >= 300 for a, b in zip(e.fake.request_times, e.fake.request_times[1:]))


def test_classify_launch_error_table():
    c = classify_launch_error
    assert c(svc(500, "InternalError", "Out of host capacity")) is Outcome.NO_CAPACITY
    assert c(svc(429, "TooManyRequests")) is Outcome.THROTTLED
    assert c(svc(400, "LimitExceeded")) is Outcome.REJECTED
    assert c(svc(500, "InternalError", "boom")) is Outcome.UNCERTAIN
    assert c(RuntimeError("?")) is Outcome.UNCERTAIN


@pytest.mark.parametrize("msg", [
    "Out of host capacity.",
    "Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-1.",     # wording seen in the wild
    "out of host capacity for shape VM.Standard.A1.Flex"])
def test_both_known_out_of_capacity_wordings_are_definite_and_not_uncertain(msg):
    assert classify_launch_error(svc(500, "InternalError", msg)) is Outcome.NO_CAPACITY


def test_unrelated_500_is_never_mistaken_for_no_capacity():
    assert classify_launch_error(svc(500, "InternalError", "Internal error occurred.")) is Outcome.UNCERTAIN
    assert classify_launch_error(svc(500, "InternalError", "capacity planning service restarted")) is Outcome.UNCERTAIN
