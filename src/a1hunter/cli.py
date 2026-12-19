"""Command line interface. The default behaviour of every command is NON-provisioning."""
from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path

import oci

from . import __version__, capacity, planner, sshkeys
from .capacity import Expected
from .clock import Clock
from .config import ConfigError, load
from .gate import LAST_LABEL, ApiGate, CooldownActive, Throttled
from .hostcheck import detect_host
from .ocisetup import key_permission_problem, make_clients
from .state import LockHeld, Store, StateCorrupt, default_state
from .util import append_line
from .watcher import EXIT_PAUSED, Watcher

PINNED_SDK = "2.195.0"
DISCOVERY_MAX_REUSE_SECONDS = 600
RESOLVE_PHRASE = "I VERIFIED NO INSTANCE WAS CREATED"


def out(msg=""):
    print(msg, flush=True)


def make_logger(state_dir: Path):
    path = state_dir / "watch.log"

    def log(msg: str):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        append_line(path, line)
    return log


def load_discovery(store: Store) -> dict | None:
    p = store.dir / "discovery.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def save_discovery(store: Store, d: dict, plan_hash: str, inputs_hash: str | None = None) -> None:
    p = store.dir / "discovery.json"
    p.write_text(json.dumps({"plan_hash": plan_hash, "inputs_hash": inputs_hash, "disc": d}, indent=2))
    p.chmod(0o600)


def need_discovery(store: Store, settings) -> tuple[dict, str]:
    raw = load_discovery(store)
    if not raw:
        raise SystemExit("No discovery data yet. Run:  a1hunter plan   (read-only) and review it first.")
    d = raw["disc"]
    h = planner.plan_hash(settings, d)
    if h != raw["plan_hash"]:
        raise SystemExit("Your config changed since the last 'plan' (plan hash differs). Run 'plan' again and review it.")
    return d, h


def wait_out_cooldown(store: Store, log) -> None:
    while store.cooldown_remaining() > 0:
        store.observe()
        log(f"cooldown active: waiting {int(store.cooldown_remaining())}s before touching OCI at all")
        time.sleep(min(store.cooldown_remaining(), 60))


_OPEN_STORES: list[Store] = []   # released in main()'s finally so locks never leak


class Ctx:
    def __init__(self, args, need_lock: bool, readonly: bool = False):
        try:
            self.settings = load(args.config)
        except ConfigError as e:
            raise SystemExit(f"Config problems (nothing was contacted):\n{e}") from None
        self.store = Store(self.settings.state_dir, Clock(), readonly=readonly)
        try:
            self.store.load()
        except StateCorrupt as e:
            raise SystemExit(str(e)) from None
        if need_lock:
            try:
                self.store.acquire_lock()
            except LockHeld as e:
                raise SystemExit(f"{e}. Never run two watchers against the same tenancy.") from None
        _OPEN_STORES.append(self.store)
        self.store.observe()
        self.log = make_logger(self.store.dir)
        self.gate = ApiGate(self.store, self.settings.watch.throttle_cooldown_seconds, self.store.dir / "api-audit.log")

    def clients(self):
        if self.settings.oci.auth == "instance_principal":
            wait_out_cooldown(self.store, self.log)    # the signer itself talks to OCI auth endpoints
        try:
            return make_clients(self.settings)
        except Exception as e:
            raise SystemExit(f"Could not set up OCI authentication: {e}") from None


def guard(fn):
    """Uniform mapping of fatal API conditions to a safe stop with an explanation."""
    def wrapper(args):
        try:
            return fn(args)
        except CooldownActive as e:
            out(f"COOLDOWN: {e}. Nothing was sent to OCI.")
            return 5
        except Throttled as e:
            out(f"THROTTLED: {e}. A persisted cooldown is now active; no OCI call will happen until it ends (see 'status').")
            return 5
        except oci.exceptions.ServiceError as e:
            out(f"STOPPED: OCI returned HTTP {e.status} {e.code}: {e.message}")
            out(f"  failing call: {LAST_LABEL['v']}   (opc-request-id: {getattr(e, 'request_id', None)})")
            out("  401 = authentication, 403/404 = authorization (see IAM_POLICY_GUIDE.md). Nothing was retried.")
            return 2
        except oci.exceptions.ConfigFileNotFound as e:
            out(f"STOPPED: {e}")
            return 2
        except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
            out(f"NETWORK: could not complete a request to OCI ({type(e).__name__}). Nothing was changed and your state is intact.")
            out("  Check connectivity/proxy and try again later. Nothing was retried automatically.")
            return 2
        except KeyboardInterrupt:
            out("Interrupted. This command changed nothing in OCI.")
            return 130
    wrapper.__name__ = fn.__name__
    return wrapper


# ------------------------------------------------------------------------------------------------
@guard
def cmd_doctor(a) -> int:
    ok = True

    def row(level, msg):
        nonlocal ok
        ok &= level != "FAIL"
        out(f"[{level:4}] {msg}")

    row("ok" if sys.version_info >= (3, 11) else "FAIL", f"Python {platform.python_version()} (need >= 3.11)")
    row("ok" if oci.__version__ == PINNED_SDK else "WARN", f"OCI SDK {oci.__version__} (tool verified against {PINNED_SDK})")
    for var in ("OCI_SDK_DEFAULT_RETRY_ENABLED", "OCI_SDK_DEFAULT_CIRCUIT_BREAKER_ENABLED"):
        if os.environ.get(var):
            row("info", f"{var}={os.environ[var]} is set; this tool overrides SDK retries at every layer")
    ctx = Ctx(a, need_lock=not a.offline, readonly=a.offline)
    row("ok", f"config valid: {a.config}")
    if ctx.store.dir.exists():
        row("ok", f"state dir {ctx.store.dir} (mode {oct(ctx.store.dir.stat().st_mode & 0o777)})")
    else:
        row("info", f"state dir {ctx.store.dir} does not exist yet (created on first non-read-only command)")
    s = ctx.store.s
    if s["pause"]:
        row("WARN", f"tool is PAUSED: {s['pause']['reason']}")
    if ctx.store.cooldown_remaining() > 0:
        row("WARN", f"cooldown active for another {int(ctx.store.cooldown_remaining())}s")
    ntp = None
    if platform.system() == "Linux":
        try:
            ntp = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True, timeout=3).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    row("ok" if ntp == "yes" else "WARN", f"system clock NTP-synchronised: {ntp or 'could not determine'} (cooldowns assume a sane clock)")
    host = detect_host()
    row("info", f"running on an OCI instance: {host}" if host else "not running on an OCI instance (or metadata service unreachable)")
    if ctx.settings.oci.auth == "config_file":
        try:
            cfg = oci.config.from_file(os.path.expanduser(ctx.settings.oci.config_file), ctx.settings.oci.profile)
            oci.config.validate_config(cfg)
            prob = key_permission_problem(cfg.get("key_file"))
            row("FAIL" if prob else "ok", prob or "API signing key permissions are private")
        except Exception as e:
            row("FAIL", f"OCI config/profile problem: {e}")
            return 1
    if a.offline:
        out("offline mode: no OCI call was made.")
        return 0 if ok else 1
    clients = ctx.clients()
    for name in ("identity", "compute", "block", "net", "limits"):
        c = getattr(clients, name)
        if not isinstance(c.retry_strategy, oci.retry.NoneRetryStrategy):
            row("FAIL", f"{name} client has retries enabled!")
    row("ok", "SDK retries disabled at client, global and per-call layers")
    out("Making ONE read-only call (identity.get_tenancy) to verify authentication...")
    resp = ctx.gate.call("identity.get_tenancy", clients.identity.get_tenancy, clients.tenancy)
    row("ok", f"authenticated; tenancy '{resp.data.name}', profile region {clients.region}")
    ref = capacity.reference_time(resp.headers, ctx.store.clock.wall())
    skew = ctx.store.clock.wall() - ref
    row("ok" if abs(skew) < 30 else "FAIL", f"local clock differs from Oracle's server clock by {skew:+.1f}s")
    return 0 if ok else 1


@guard
def cmd_discover(a) -> int:
    ctx = Ctx(a, need_lock=True)
    clients = ctx.clients()
    d = planner.discover(ctx.settings, clients, ctx.gate)
    h = planner.plan_hash(ctx.settings, d)
    save_discovery(ctx.store, d, h, planner.inputs_hash(ctx.settings))
    inv = d["inventory"]
    out(f"Region {d['region']} (home: {d['home_region']}); ADs: {d['ads']}")
    out(f"Compartments inspected: {len(inv['compartments'])}; NOT inspectable: {[c['name'] for c in inv['uninspectable']] or 'none'}")
    out(f"A1 in use: {inv['a1_ocpus']:g} OCPU / {inv['a1_memory_gb']:g} GB across {len(inv['a1_instances'])} instance(s)")
    for i in inv["a1_instances"]:
        out(f"   - {i['name']} [{i['state']}] {i['ocpus']:g} OCPU / {i['memory_gb']:g} GB  {i['id']}")
    out(f"Storage in use: boot {inv['boot_gb']} GB + block {inv['block_gb']} GB")
    out(f"Image: {(d['image'] or {}).get('name')}")
    out("Saved discovery. Next: 'plan'.")
    return 0


@guard
def cmd_plan(a) -> int:
    ctx = Ctx(a, need_lock=True)
    raw = load_discovery(ctx.store)
    fresh = raw and time.time() - raw["disc"]["created_at"] < DISCOVERY_MAX_REUSE_SECONDS and \
        raw.get("inputs_hash") == planner.inputs_hash(ctx.settings) and not a.refresh
    if fresh:
        d = raw["disc"]
        out("(reusing discovery from the last few minutes; use --refresh to re-read OCI)")
    else:
        d = planner.discover(ctx.settings, ctx.clients(), ctx.gate)
    plan = planner.make_plan(ctx.settings, d)
    save_discovery(ctx.store, d, plan.plan_hash, planner.inputs_hash(ctx.settings))
    text = planner.render_plan(ctx.settings, d, plan)
    out(text)
    (ctx.store.dir / "plan.txt").write_text(text)
    (ctx.store.dir / "plan.txt").chmod(0o600)
    return 1 if plan.blocked else 0


@guard
def cmd_check(a) -> int:
    ctx = Ctx(a, need_lock=True)
    d, _ = need_discovery(ctx.store, ctx.settings)
    rem = ctx.store.cooldown_remaining()
    if rem > 0:
        out(f"Refusing: cooldown active for {int(rem)}s more. Nothing sent.")
        return 5
    wait = ctx.store.capacity_wait_remaining()
    if wait > 0:
        out(f"Refusing: the 5-minute request spacing is global and persisted. Next permitted request in {int(wait)}s.")
        return 5
    ads = d["ads"]
    if not ads:
        out("No usable availability domain in the plan. Run 'plan' and fix the [BLOCK] items.")
        return 1
    clients = ctx.clients()                       # may fail (auth setup): must not use up the request slot
    ad = ads[ctx.store.s["capacity"]["ad_index"] % len(ads)]
    w = ctx.settings.watch
    ctx.store.mark_capacity_request(w.capacity_poll_interval_seconds, 0)
    ctx.store.s["capacity"]["ad_index"] = (ctx.store.s["capacity"]["ad_index"] + 1) % len(ads)
    ctx.store.save()
    exp = Expected(clients.tenancy, ad, ctx.settings.target.shape, ctx.settings.target.ocpus, ctx.settings.target.memory_gb)
    v = capacity.request_capacity(ctx.gate, clients, exp, w.max_report_age_seconds, w.strict_config_echo)
    ctx.store.s["capacity"]["last"] = {"ad": ad, "kind": v.kind.value, "status": v.status_raw, "reason": v.reason,
                                       "time_created": v.time_created, "at": ctx.store.clock.wall()}
    ctx.store.save()
    out(f"AD: {ad}\nVerdict: {v.kind.value} - {v.reason}\nraw availability_status: {v.status_raw!r}\n"
        f"available_count: {v.available_count!r} (informational only)\nreport time_created: {v.time_created}  age: {v.age_seconds}")
    out("This was a point-in-time report, not a reservation. 'check' never creates anything.")
    return 0


@guard
def cmd_watch(a) -> int:
    ctx = Ctx(a, need_lock=True)
    d, h = need_discovery(ctx.store, ctx.settings)
    s = ctx.store.s
    if s["pause"]:
        out(f"PAUSED: {s['pause']['reason']}")
        for x in s["pause"]["actions"]:
            out(f"   -> {x}")
        out("Complete the action, then:  a1hunter resume --ack-manual-action   and re-run plan / watch.")
        return EXIT_PAUSED
    ctx.store.consume_flag("disarm")              # a leftover 'disarm' request from an earlier session must not cancel a NEW approval
    if a.arm_launch:
        plan = planner.make_plan(ctx.settings, d)
        if plan.blocked:
            out(planner.render_plan(ctx.settings, d, plan))
            out("\nRefusing to arm: the plan has [BLOCK] items.")
            return 1
        if s["launch"]["state"] not in ("none", "failed_definite"):
            out(f"Refusing to arm: launch state is '{s['launch']['state']}'.")
            return 1
        if a.approve_plan_hash:
            ok = a.approve_plan_hash == plan.plan_hash
        elif sys.stdin.isatty():
            out(planner.render_plan(ctx.settings, d, plan))
            ok = input(f"\nType  ARM {plan.plan_hash}  to allow ONE logical launch of exactly this configuration: ").strip() == f"ARM {plan.plan_hash}"
        else:
            out("Non-interactive arming needs --approve-plan-hash <hash from 'plan'>.")
            return 1
        if not ok:
            out("Approval does not match the current plan hash. Not armed.")
            return 1
        ctx.store.arm(plan.plan_hash, (d.get("image") or {}).get("id"))
        ctx.log(f"launch ARMED for plan {plan.plan_hash}")
    else:
        ctx.store.disarm()                      # approval is never inherited from an earlier run
        ctx.log("watch-only mode: launch is NOT armed")
        blockers = [i for i in planner.make_plan(ctx.settings, d).issues if i[0] == "BLOCK"]
        if blockers:
            ctx.log(f"note: arming would currently be REFUSED ({len(blockers)} [BLOCK] item(s)): " + "; ".join(b[1] for b in blockers) + "  -> run 'plan'")
    clients = ctx.clients()
    w = Watcher(ctx.settings, clients, ctx.gate, ctx.store, d, log=ctx.log)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: setattr(w, "stop", True))
    try:
        return w.run()
    finally:
        ctx.log("watcher stopped")


def cmd_status(a) -> int:
    ctx = Ctx(a, need_lock=False, readonly=True)      # read-only: a status call must never overwrite a running watcher's state
    s, st = ctx.store.s, ctx.store
    alive = st.lock_is_held()
    pid = st.locked_pid() if alive else None
    nxt = max(st.capacity_wait_remaining(), st.cooldown_remaining())
    info = {"watcher_running": alive, "pid": pid if alive else None,
            "armed": bool(s["armed"]), "launch_state": s["launch"]["state"],
            "last_capacity": s["capacity"]["last"], "next_ad_index": s["capacity"]["ad_index"],
            "next_permitted_request_in_seconds": int(nxt),
            "cooldown_remaining_seconds": int(st.cooldown_remaining()),
            "cooldown_reason": (s["cooldown"] or {}).get("reason"),
            "pause": s["pause"], "success": s["success"],
            "launch_attempts_last_24h": st.launches_last_24h()}
    if a.json:
        out(json.dumps(info, indent=2))
        return 0
    out(f"watcher running      : {alive}" + (f" (pid {pid})" if alive else ""))
    out(f"launch armed         : {info['armed']}")
    out(f"launch state         : {info['launch_state']}  (attempts in last 24h: {info['launch_attempts_last_24h']})")
    lc = info["last_capacity"]
    out(f"last capacity result : {lc['kind'] + ' in ' + lc['ad'] if lc else 'none yet'}")
    out(f"next permitted call  : in {info['next_permitted_request_in_seconds']}s")
    out(f"cooldown             : {info['cooldown_remaining_seconds']}s remaining" + (f" ({info['cooldown_reason']})" if info["cooldown_reason"] else ""))
    if s["pause"]:
        out(f"PAUSED               : {s['pause']['reason']}")
        for x in s["pause"]["actions"]:
            out(f"   -> {x}")
    if s["success"]:
        out(f"SUCCESS              : {json.dumps(s['success'])}")
    return 0


def cmd_stop(a) -> int:
    ctx = Ctx(a, need_lock=False, readonly=True)
    if platform.system() == "Windows":
        out("'stop' is not supported on Windows (os.kill would terminate the process hard). Press Ctrl+C in the watcher window.")
        return 1
    if not ctx.store.lock_is_held():              # a stale pid in the lock file could belong to an unrelated process
        out("No running watcher found for this state directory.")
        return 0
    pid = ctx.store.locked_pid()
    try:
        os.kill(pid, signal.SIGTERM)
        out(f"Sent SIGTERM to watcher pid {pid}. State, cooldown and pause are preserved.")
    except (OSError, TypeError):
        out("Could not signal the watcher.")
    return 0


def cmd_keygen(a) -> int:
    """Make the SSH key pair for the new VM. The PRIVATE key is never printed (agent/terminal logs must not contain it)."""
    ctx = Ctx(a, need_lock=False, readonly=True)
    ctx.store.dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ctx.store.dir, 0o700)
    try:
        priv, pub = sshkeys.generate(ctx.settings.state_dir / "ssh", "oci-a1")
    except FileExistsError as e:
        out(f"Refusing to overwrite an existing key: {e}. Nothing changed. (Keep using it, or move it away yourself first.)")
        return 1
    out(f"SSH key pair created (type ed25519, supported by Oracle platform images).\n"
        f"  public key : {pub}\n  private key: {priv}   (mode 0600, never printed)\n"
        f"  fingerprint: {sshkeys.fingerprint(pub.read_text())}\n\n"
        "NOW copy the private key to a safe place, from YOUR OWN computer (never through a chat/agent):\n"
        f"  same user as the tool : scp <user>@<this-server>:{priv} ~/.ssh/oci-a1 && chmod 600 ~/.ssh/oci-a1\n"
        f"  tool runs as a service user: ssh <user>@<this-server> 'sudo cat {priv}' > ~/.ssh/oci-a1 && chmod 600 ~/.ssh/oci-a1\n"
        "Oracle cannot recover a lost private key (the only remedy would be a new VM). Never paste it into a chat or an agent.")
    if ctx.settings.target.ssh_public_key_file.strip():
        out(f"Note: [target] ssh_public_key_file points to {ctx.settings.target.ssh_public_key_file}, so the new key is NOT used until you set it to \"\" .")
    return 0


def cmd_disarm(a) -> int:
    """Emergency brake for a RUNNING watcher: it checks for this flag every loop and right before sending a launch."""
    ctx = Ctx(a, need_lock=False, readonly=True)
    ctx.store.dir.mkdir(parents=True, exist_ok=True)
    p = ctx.store.flag_path("disarm")
    p.write_text("disarm requested\n")
    p.chmod(0o600)
    out("Disarm requested. A running watcher will drop launch approval within seconds and keep watching (no launches). "
        "If no watcher is running the request is cleared at the next 'watch' start.")
    return 0


def cmd_resume(a) -> int:
    ctx = Ctx(a, need_lock=True)
    s = ctx.store.s
    if not a.ack_manual_action:
        out("Pass --ack-manual-action to confirm you completed the manual action(s) listed by 'status'.")
        return 1
    if s["launch"]["state"] in ("uncertain", "intent"):
        out("An uncertain launch must be settled with 'resolve --found ...' or 'resolve --not-created'.")
        return 1
    ctx.store.clear_pause()
    out("Pause cleared. Launch remains DISARMED. Now run 'plan' again, then 'watch' (add --arm-launch to allow provisioning).")
    return 0


@guard
def cmd_resolve(a) -> int:
    ctx = Ctx(a, need_lock=True)
    s = ctx.store.s
    if s["launch"]["state"] not in ("uncertain", "intent"):
        out("No uncertain launch to resolve.")
        return 1
    if a.found:
        clients = ctx.clients()
        inst = ctx.gate.call("compute.get_instance", clients.compute.get_instance, a.found).data
        want = (s["launch"].get("intent") or {}).get("id")
        if (inst.freeform_tags or {}).get("intent-id") != want:
            out("That instance does not carry this launch's intent-id tag. Refusing to adopt it.")
            return 1
        s["launch"].update(state="submitted", instance_id=inst.id)
        ctx.store.save()
        ctx.store.clear_pause()
        out(f"Adopted {inst.id} ({inst.lifecycle_state}). Run 'watch' to finish tracking; nothing new will be launched.")
        return 0
    typed = a.confirm or input(f"Type exactly: {RESOLVE_PHRASE}\n> ").strip()
    if typed != RESOLVE_PHRASE:
        out("Confirmation phrase mismatch. Nothing changed.")
        return 1
    s["launch"]["state"] = "failed_definite"
    ctx.store.save()
    ctx.store.clear_pause()
    out("Recorded as 'not created'. Launch stays DISARMED; re-run plan and re-arm deliberately.")
    return 0


def cmd_state_reset(a) -> int:
    settings = load(a.config)
    st = Store(settings.state_dir, Clock())
    st.acquire_lock()
    _OPEN_STORES.append(st)
    typed = input("This archives state.json, disarms, and starts a FRESH 30-minute cooldown. Type RESET STATE: ").strip()
    if typed != "RESET STATE":
        out("Cancelled.")
        return 1
    if st.path.exists():
        bak = st.path.with_name(f"state.json.bak-{int(time.time())}")
        st.path.rename(bak)
        out(f"old state kept as {bak}")
    st.s = default_state()
    st.start_cooldown(settings.watch.throttle_cooldown_seconds, "state reset: conservative cooldown")
    st.pause("state was reset", ["Check the Console for any instance this tool may have launched (tag created-by=oci-a1-hunter).",
                                 "Then: resume --ack-manual-action, plan, watch."])
    out("State reset. Tool is paused until you run 'resume --ack-manual-action'.")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="a1hunter", description="Safety-first OCI A1 capacity watcher. Default: never provisions.")
    p.add_argument("-c", "--config", default=os.environ.get("A1HUNTER_CONFIG", "config.toml"))
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="local environment + auth check (one read-only API call)")
    d.add_argument("--offline", action="store_true", help="no OCI call at all")
    d.set_defaults(fn=cmd_doctor)
    sub.add_parser("discover", help="read-only inventory of compartments, A1, storage, image, network").set_defaults(fn=cmd_discover)
    pl = sub.add_parser("plan", help="read-only plan + approval hash")
    pl.add_argument("--refresh", action="store_true")
    pl.set_defaults(fn=cmd_plan)
    sub.add_parser("check", help="exactly one capacity report (if the spacing allows); never launches").set_defaults(fn=cmd_check)
    w = sub.add_parser("watch", help="monitor capacity every 5 min; watch-only unless --arm-launch")
    w.add_argument("--arm-launch", action="store_true")
    w.add_argument("--approve-plan-hash", default=None)
    w.set_defaults(fn=cmd_watch)
    s = sub.add_parser("status", help="local state only; no OCI call")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    sub.add_parser("stop", help="gracefully stop a running watcher").set_defaults(fn=cmd_stop)
    sub.add_parser("keygen", help="generate the SSH key pair for the new VM (private key stays on this server, never printed)").set_defaults(fn=cmd_keygen)
    sub.add_parser("disarm", help="emergency brake: withdraw launch approval of a running watcher (it keeps watching)").set_defaults(fn=cmd_disarm)
    r = sub.add_parser("resume", help="clear a pause after YOU completed the manual action (does not arm)")
    r.add_argument("--ack-manual-action", action="store_true")
    r.set_defaults(fn=cmd_resume)
    rs = sub.add_parser("resolve", help="settle an UNCERTAIN launch after checking the Console")
    g = rs.add_mutually_exclusive_group(required=True)
    g.add_argument("--found", metavar="INSTANCE_OCID")
    g.add_argument("--not-created", action="store_true")
    rs.add_argument("--confirm", default=None)
    rs.set_defaults(fn=cmd_resolve)
    sub.add_parser("state-reset", help="archive a corrupt/unwanted state file (safe defaults)").set_defaults(fn=cmd_state_reset)
    a = p.parse_args(argv)
    try:
        return a.fn(a) or 0
    finally:
        for st in _OPEN_STORES:
            st.release_lock()
        _OPEN_STORES.clear()


if __name__ == "__main__":
    sys.exit(main())
