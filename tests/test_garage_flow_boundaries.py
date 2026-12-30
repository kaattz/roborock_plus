"""Keep the four flow implementations independent of their lifecycle owners."""

import ast
from pathlib import Path


ROOT = Path(__file__).parents[1] / "custom_components" / "roborock_plus"
FLOWS = ("garage_close_flow", "garage_return_flow", "garage_geometry", "garage_exit")


def test_flows_do_not_import_owners_or_shadow_shared_functions():
    for module in FLOWS:
        tree = ast.parse((ROOT / f"{module}.py").read_text(encoding="utf8"))
        imports = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {"garage_door", "garage_runtime"}, module
                imports.update(item.asname or item.name for item in node.names)
        functions = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert not functions.intersection(imports), module


def test_garage_consumers_use_public_owner_interfaces():
    for module in (*FLOWS, "garage_binding_guard", "garage_safety", "garage_guard_position",
                   "vacuum", "button", "diagnostics", "coordinator", "safe_zone_editor", "garage_runtime"):
        tree = ast.parse((ROOT / f"{module}.py").read_text(encoding="utf8"))
        owners = {"controller", "self.controller", "rt", "garage"}
        if module != "garage_runtime":  # Entry setup and its runtime live in the same module.
            owners.add("runtime")
        if module in {"garage_geometry", "garage_exit", "garage_safety", "garage_guard_position"}:
            owners.add("c")
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                assert ast.unparse(node.value) not in owners, (module, node.lineno, node.attr)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr" and isinstance(node.args[1], ast.Constant)
                    and ast.unparse(node.args[0]) in owners):
                assert not node.args[1].value.startswith("_"), (module, node.lineno)
