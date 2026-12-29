"""Compare local, uncompressed V1 map files against the pinned SDK without HA."""
from __future__ import annotations

import sys
from argparse import ArgumentParser
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter

from roborock.map.map_parser import MapParser, MapParserConfig


def main() -> None:
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("maps", type=Path, nargs="+", help="Decoded V1 .bin files in replay order")
    args = cli.parse_args()
    for package, required in (("python-roborock", "7.12.0"), ("vacuum-map-parser-roborock", "0.1.5")):
        if version(package) != required:
            cli.error(f"Replay requires {package}=={required}")

    # Import only the two standalone readers, avoiding HA startup and device I/O.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "roborock_plus"))
    from door_sweep_map_reference import read_departure_positions
    from v1_map_coordinates import parse_map_coordinates

    full = MapParser(MapParserConfig())
    inputs, outputs = sha256(), sha256()
    fast_ms, full_ms = [], []
    seen = set()
    for index, path in enumerate(args.maps, 1):
        raw = path.read_bytes()
        inputs.update(raw)
        start = perf_counter()
        parsed = parse_map_coordinates(raw)
        native = read_departure_positions(raw)
        content = sha256(memoryview(raw)[20:]).digest()
        fast_ms.append(1000 * (perf_counter() - start))
        start = perf_counter()
        reference = full.parse(raw).map_data
        full_ms.append(1000 * (perf_counter() - start))
        for name, xy in zip(("vacuum_position", "charger"), native, strict=True):
            actual, expected = getattr(parsed, name), getattr(reference, name)
            if actual != (expected.x, expected.y, expected.a) or (actual.x, actual.y) != xy:
                raise ValueError(f"frame {index} {name} mismatch")
        if parsed.vacuum_room != reference.vacuum_room:
            raise ValueError(f"frame {index} room mismatch")
        seen.add(content)
        outputs.update(repr(parsed).encode("ascii"))

    print(f"{len(args.maps)} matching frames, {len(seen)} unique payloads")
    print(f"Input SHA256 {inputs.hexdigest()}\nOutput SHA256 {outputs.hexdigest()}")
    for label, values in (("Dual coordinate check + digest", fast_ms), ("SDK with rendering", full_ms)):
        print(f"{label} (ms) median {median(values):.3f}, range {min(values):.3f} to {max(values):.3f}")


if __name__ == "__main__":
    main()
