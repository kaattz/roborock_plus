"""Import every component module inside a real Home Assistant install.

Static audits prove the library *symbols* exist. They cannot prove the modules
still import, that Home Assistant's own API is used correctly, or that the
platform files build their entity descriptions. This runs the real thing::

    .analysis/venvha314/Scripts/python.exe scripts/smoke_import_component.py

This offline check uses installed HA and python-roborock packages.
It does not start Home Assistant or connect to any device.
"""

from __future__ import annotations

import importlib
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = ROOT / "custom_components"

# Include every shipping module and load the package initializer only once.
MODULES = sorted(
    path.stem for path in (PACKAGE_PARENT / "roborock_plus").glob("*.py")
    if path.name != "__init__.py"
)


def main() -> int:
    sys.path.insert(0, str(PACKAGE_PARENT))

    for name in ("homeassistant", "roborock", "vacuum_map_parser_base"):
        try:
            mod = importlib.import_module(name)
            version = getattr(mod, "__version__", None)
            if version is None:
                from importlib.metadata import version as dist_version

                try:
                    version = dist_version("python-roborock" if name == "roborock" else name.replace("_", "-"))
                except Exception:  # noqa: BLE001
                    version = "unknown"
            print(f"{name}: {version}")
        except Exception as exc:  # noqa: BLE001 - report any import failure as fatal
            print(f"FATAL: cannot import {name}: {type(exc).__name__}: {exc}")
            return 2

    failures: list[tuple[str, str]] = []
    ok = 0
    for name in ["", *MODULES]:
        target = f"roborock_plus.{name}" if name else "roborock_plus"
        try:
            importlib.import_module(target)
            ok += 1
        except Exception:  # noqa: BLE001
            failures.append((target, traceback.format_exc()))

    print(f"\nmodules imported: {ok}/{len(MODULES) + 1}")
    for target, tb in failures:
        print(f"\n=== FAILED: {target} ===")
        print(tb)

    # Discovery tracks added and retired modules automatically. Also check that
    # the four flows are actually wired to their original owners.
    try:
        from roborock_plus import garage_close_flow, garage_exit, garage_geometry, garage_return_flow
        from roborock_plus.garage_door import GarageController
        from roborock_plus.garage_runtime import GarageRuntime

        for method, implementation in (
            (GarageController.close_door, garage_close_flow.close_door),
            (GarageController.brake_robot, garage_return_flow.brake_robot),
            (GarageRuntime.cabinet_frame, garage_geometry.cabinet_frame),
            (GarageRuntime.diagnostic_exit_clearance, garage_exit.diagnostic_exit_clearance),
        ):
            if method is not implementation:
                raise RuntimeError(f"Unexpected garage flow binding: {method}")
        print("garage flows: 4/4")
    except Exception:  # noqa: BLE001
        failures.append(("garage flows", traceback.format_exc()))
        print(traceback.format_exc())

    # The entity descriptions are built at import time; surface their size.
    try:
        sensor = importlib.import_module("roborock_plus.sensor")
        for attr in (
            "SENSOR_DESCRIPTIONS",
            "DYAD_SENSOR_DESCRIPTIONS",
            "ZEO_SENSOR_DESCRIPTIONS",
            "Q7_B01_SENSOR_DESCRIPTIONS",
            "Q10_B01_SENSOR_DESCRIPTIONS",
        ):
            descriptions = getattr(sensor, attr, None)
            if descriptions is not None:
                print(f"sensor.{attr}: {len(descriptions)}")
        # The function that broke on 7.12.0 -- exercise both branches.
        from types import SimpleNamespace

        from roborock.data import RoborockDockErrorCode, RoborockDockTypeCode

        docked = SimpleNamespace(
            status=SimpleNamespace(
                dock_error_status=RoborockDockErrorCode(0),
                dock_type=RoborockDockTypeCode.o0_dock,
            )
        )
        undocked = SimpleNamespace(
            status=SimpleNamespace(
                dock_error_status=RoborockDockErrorCode(0),
                dock_type=RoborockDockTypeCode.o1_dock,
            )
        )
        print(f"_dock_error_value_fn(no dock):   {sensor._dock_error_value_fn(docked)!r}")
        print(f"_dock_error_value_fn(with dock): {sensor._dock_error_value_fn(undocked)!r}")
    except Exception:  # noqa: BLE001
        failures.append(("roborock_plus.sensor behaviour", traceback.format_exc()))
        print("\n=== FAILED: sensor behaviour ===")
        print(traceback.format_exc())

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
