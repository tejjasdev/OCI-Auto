import json

import oci
import pytest

from a1hunter.gate import ApiGate, CooldownActive, Throttled, retry_after_seconds
from a1hunter.state import LockHeld, Store, StateCorrupt


def svc_error(status, code="X", headers=None):
    return oci.exceptions.ServiceError(status, code, headers or {}, "msg")


class Boom:
    def __init__(self, exc=None):
        self.n, self.exc = 0, exc

    def __call__(self, **kw):
        self.n += 1
        assert kw["retry_strategy"] is not None   # gate injects NoneRetryStrategy
        if self.exc:
            raise self.exc
        return type("R", (), {"data": [], "headers": {}, "status": 200, "next_page": None})()


def test_429_starts_persistent_30min_cooldown_and_blocks_calls(store, clock):
    gate = ApiGate(store, 1800)
    f = Boom(svc_error(429, "TooManyRequests"))
    with pytest.raises(Throttled):
        gate.call("x", f)
    assert f.n == 1                              # first 429 reaches us immediately, no retry
    assert 1799 <= store.cooldown_remaining() <= 1800
    ok = Boom()
    with pytest.raises(CooldownActive):
        gate.call("health-check", ok)
    assert ok.n == 0                             # not even a health check during cooldown


def test_longer_retry_after_is_honoured(store, clock):
    gate = ApiGate(store, 1800)
    with pytest.raises(Throttled):
        gate.call("x", Boom(svc_error(429, "TooManyRequests", {"Retry-After": "5000"})))
    assert 4999 <= store.cooldown_remaining() <= 5000


def test_shorter_retry_after_cannot_shorten_floor(store):
    gate = ApiGate(store, 1800)
    with pytest.raises(Throttled):
        gate.call("x", Boom(svc_error(429, "TooManyRequests", {"retry-after": "10"})))
    assert store.cooldown_remaining() >= 1799


def test_non_429_errors_do_not_start_cooldown(store):
    gate = ApiGate(store, 1800)
    with pytest.raises(oci.exceptions.ServiceError):
        gate.call("x", Boom(svc_error(500, "InternalError")))
    assert store.cooldown_remaining() == 0


def test_retry_after_http_date():
    e = svc_error(429, "TooManyRequests", {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert retry_after_seconds(e, 1_792_567_680.0 - 100) == pytest.approx(100, abs=1)


def test_cooldown_survives_restart(tmp_path, clock):
    s1 = Store(tmp_path / "st", clock); s1.load()
    s1.start_cooldown(1800, "429")
    clock.advance(600)
    s2 = Store(tmp_path / "st", clock); s2.load(); s2.observe()     # "process restart"
    assert 1199 <= s2.cooldown_remaining() <= 1200


def test_backward_clock_change_across_restart_does_not_shorten(tmp_path, clock):
    s1 = Store(tmp_path / "st", clock); s1.load(); s1.observe()
    s1.start_cooldown(1800, "429")
    clock.advance(100)
    s1.observe()                                  # heartbeat: remaining 1700
    clock.jump_wall(-7200)                        # user/NTP sets clock back 2h, then restart
    s2 = Store(tmp_path / "st", clock); s2.load(); s2.observe()
    assert 1690 <= s2.cooldown_remaining() <= 1710   # NOT 1700+7200 and NOT negative


def test_forward_clock_jump_in_process_does_not_shorten(store, clock):
    store.observe()
    store.start_cooldown(1800, "429")
    clock.jump_wall(+3600)                        # wall clock leaps 1h forward, monotonic doesn't
    store.observe()
    assert store.cooldown_remaining() >= 1790


def test_backward_clock_jump_in_process_keeps_remaining(store, clock):
    store.observe()
    store.start_cooldown(1800, "429")
    clock.jump_wall(-3600)
    store.observe()
    assert 1790 <= store.cooldown_remaining() <= 1810


def test_new_cooldown_never_shortens_existing(store):
    store.start_cooldown(5000, "a")
    store.start_cooldown(1800, "b")
    assert store.cooldown_remaining() > 4900


def test_corrupt_state_is_refused_not_reset(tmp_path, clock):
    d = tmp_path / "st"; d.mkdir()
    (d / "state.json").write_text("{not json")
    with pytest.raises(StateCorrupt):
        Store(d, clock).load()
    assert (d / "state.json").read_text() == "{not json"      # untouched


def test_unknown_schema_refused(tmp_path, clock):
    d = tmp_path / "st"; d.mkdir()
    (d / "state.json").write_text(json.dumps({"version": 99}))
    with pytest.raises(StateCorrupt):
        Store(d, clock).load()


def test_state_file_is_0600_and_atomic(store):
    store.save()
    assert oct(store.path.stat().st_mode & 0o777) == "0o600"
    assert not list(store.dir.glob(".state.*"))


def test_second_process_cannot_take_lock(tmp_path, clock):
    a = Store(tmp_path / "st", clock); a.acquire_lock()
    with pytest.raises(LockHeld):
        Store(tmp_path / "st", clock).acquire_lock()
    a.release_lock()
    Store(tmp_path / "st", clock).acquire_lock()


def test_pause_disarms(store):
    store.arm("abc"); store.pause("why", ["do x"])
    assert store.s["armed"] is None and store.s["pause"]["actions"] == ["do x"]


def test_capacity_spacing_is_persisted_and_jitter_is_positive_only(store, clock):
    store.mark_capacity_request(300, -50)         # negative jitter must be ignored
    assert 299 <= store.capacity_wait_remaining() <= 300
    clock.advance(301)
    assert store.capacity_wait_remaining() == 0


def test_paginated_calls_each_go_through_gate(store):
    gate = ApiGate(store, 1800)
    pages = iter([("a", "p2"), ("b", None)])

    def fn(**kw):
        d, nxt = next(pages)
        return type("R", (), {"data": [d], "headers": {}, "status": 200, "next_page": nxt})()
    assert gate.paged("list", fn) == ["a", "b"]
    assert gate.labels == ["list", "list"]
