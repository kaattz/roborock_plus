"""Offline SSH configuration checks. Never load a script that talks to a host."""
import ast
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/ha_ssh.py"
CALLERS = ("garage_button_cycle/verify_deployed.py", "validate_map_block_against_library.py")
FIELD = re.compile(
    r"""(?im)\b(?:ROBOROCK_HA_PASSWORD|HA_PASSWORD|SSH_PASSWORD|SSH_PASS|HA_SSH_PASSWORD)"""
    r"""["']?\s*[:=]\s*(?:\(\s*)?["'][^"'\r\n]+["']"""
)
ASSIGNMENT = re.compile(
    r"""(?im)^(?:export\s+)?(?:ROBOROCK_HA_PASSWORD|HA_SSH_PASSWORD|SSH_PASSWORD)=[^\s$"']"""
)


def script_leaks(source):
    """Catch literals, including split strings and environment fallbacks."""
    def literal(node):
        return ((isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(node.value))
                or (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
                    and (literal(node.left) or literal(node.right))))

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword) and node.arg == "password" and literal(node.value):
            return True
        if isinstance(node, ast.Assign) and literal(node.value):
            if any(isinstance(t, ast.Name) and t.id.lower().endswith(("password", "passwd", "ssh_pass"))
                   for t in node.targets):
                return True
        if isinstance(node, ast.Call) and len(node.args) >= 2:
            if (isinstance(node.args[0], ast.Constant) and node.args[0].value == "ROBOROCK_HA_PASSWORD"
                    and literal(node.args[1])):
                return True
    return False


def test_no_embedded_ssh_credentials():
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT
    )
    offenders = []
    for raw in paths.split(b"\0"):
        path = ROOT / os.fsdecode(raw)
        if not path.is_file() or path.suffix.lower() in {".png", ".jpg", ".gif", ".zip", ".whl"}:
            continue
        try:
            source = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            continue
        if (FIELD.search(source) or ASSIGNMENT.search(source)
                or (path.suffix == ".py" and "scripts" in path.parts and script_leaks(source))):
            offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, "Remove literal credentials from " + ", ".join(offenders)


@pytest.mark.parametrize("relative", CALLERS)
def test_script_uses_shared_ssh_helper(relative):
    source = (ROOT / "scripts" / relative).read_text(encoding="utf8")
    tree = ast.parse(source)
    assert not script_leaks(source)
    assert any(isinstance(n, ast.ImportFrom) and n.module == "ha_ssh"
               and any(alias.name == "connect" for alias in n.names) for n in tree.body)
    assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "connect" and not n.args and not n.keywords for n in ast.walk(tree))


@pytest.mark.parametrize("value", [None, "", "   "])
def test_ssh_configuration_is_required(monkeypatch, value):
    monkeypatch.setitem(sys.modules, "paramiko", ModuleType("paramiko"))
    helper = runpy.run_path(str(HELPER))
    for name, accessor in [("ROBOROCK_HA_HOST", "host"), ("ROBOROCK_HA_PASSWORD", "password")]:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
        with pytest.raises(SystemExit, match=name):
            helper[accessor]()
        monkeypatch.setenv(name, "offline.invalid")
        assert helper[accessor]() == "offline.invalid"


def test_detector_rejects_synthetic_credentials():
    value = "offline.invalid"
    sample = repr(value)
    assert FIELD.search(f"SSH_PASSWORD = {sample}")
    assert ASSIGNMENT.search(f"export ROBOROCK_HA_PASSWORD={value}")
    assert script_leaks("client.connect(password=" + sample + ")")
    assert script_leaks("passwd = " + sample + " + " + sample)
    assert script_leaks('os.environ.get("ROBOROCK_HA_PASSWORD", ' + sample + ')')
    assert not script_leaks("client.connect(password=password())")
