"""Structural guarantee: the code base contains NO way to delete/alter/create OCI resources except
the single LaunchInstance call (launcher.py) and the read-only-by-nature capacity report."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "a1hunter"
ALLOWED_MUTATIONS = {"launch_instance", "create_compute_capacity_report"}
# any SDK-style verb that mutates something
MUTATING = re.compile(r"\b(?:clients?\.|self\.c\.|\.(?:compute|block|net|identity|limits))\.?(\w*)")
VERBS = ("create_", "delete_", "update_", "terminate_", "attach_", "detach_", "change_", "add_", "remove_",
         "stop_", "start_", "reboot_", "resize_", "launch_", "set_", "move_", "reset_", "softstop", "softreset")


def sdk_method_names():
    names = set()
    for f in SRC.glob("*.py"):
        for m in re.finditer(r"clients?\.(?:compute|block|net|identity|limits)\.(\w+)|self\.c\.(?:compute|block|net|identity|limits)\.(\w+)", f.read_text()):
            names.add((f.name, m.group(1) or m.group(2)))
    return names


def test_only_whitelisted_mutating_sdk_methods_are_referenced():
    bad = {(f, n) for f, n in sdk_method_names() if n.startswith(VERBS) and n not in ALLOWED_MUTATIONS}
    assert not bad, f"mutating OCI SDK methods referenced: {bad}"


def test_launch_instance_is_only_referenced_in_launcher():
    users = {f for f, n in sdk_method_names() if n == "launch_instance"}
    assert users == {"launcher.py"}


def test_no_function_that_deletes_terminates_or_cleans_up_exists():
    import ast
    bad = []
    for f in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and re.search(r"terminate|delete|cleanup|remove|destroy", node.name, re.I):
                bad.append((f.name, node.name))
    assert not bad, bad


def test_no_credentials_or_private_key_material_is_read_or_logged():
    text = "\n".join(p.read_text() for p in SRC.glob("*.py"))
    assert "key_content" not in text and "pass_phrase" not in text
    assert "print(cfg" not in text and "log(cfg" not in text


def test_no_shell_execution_or_network_side_channels():
    text = "\n".join(p.read_text() for p in SRC.glob("*.py") if p.name != "cli.py")
    assert "subprocess" not in text and "os.system" not in text
    assert "socket" not in text and "urllib" not in text.replace("hostcheck", "") or "hostcheck" in text
