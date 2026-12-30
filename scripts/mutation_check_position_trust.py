"""Position trust wiring, tested only in a disposable copy."""
from mutation_check_door_sweep import Mutation, main

CASES = [
    (
        "revert to the raw map position in the sensors",
        "binary_sensor.py",
        "    resolved = coordinator.resolve_vacuum_position()\n"
        "    if not resolved.trusted or resolved.x is None or resolved.y is None:\n"
        "        return None\n"
        "    return resolved.x, resolved.y\n",
        "    map_data = coordinator.properties_api.map_content.map_data\n"
        "    if map_data is None or map_data.vacuum_position is None:\n"
        "        return None\n"
        "    return map_data.vacuum_position.x, map_data.vacuum_position.y\n",
    ),
    (
        "let an untrusted sample through anyway",
        "binary_sensor.py",
        "    if not resolved.trusted or resolved.x is None or resolved.y is None:\n"
        "        return None\n",
        "    if resolved.x is None or resolved.y is None:\n"
        "        return None\n",
    ),
    (
        "stop passing the charger marker",
        "coordinator.py",
        "            charger=None if map_data is None else map_data.charger,\n",
        "            charger=None,\n",
    ),
    (
        "stop passing the state (docked check never fires)",
        "coordinator.py",
        "            state=self.properties_api.status.state,\n",
        "            state='cleaning',\n",
    ),
    (
        "report stale from read success again",
        "vacuum.py",
        '            "stale": (not refreshed) or resolved.from_dock,\n',
        '            "stale": not refreshed,\n',
    ),
    (
        "ignore the dock substitution when flagging stale",
        "vacuum.py",
        '            "stale": (not refreshed) or resolved.from_dock,\n',
        '            "stale": resolved.from_dock,\n',
    ),
    (
        "drop the freshness gate in the resolver",
        "coordinator.py",
        '            return ResolvedPosition(None, None, False, "sample_too_old")\n',
        "            pass\n",
    ),
    (
        "stop recording the service's own fresh read",
        "vacuum.py",
        "        if refreshed:\n            self.coordinator.note_map_position_sample()\n",
        "        if False:\n            self.coordinator.note_map_position_sample()\n",
    ),
    (
        "stop recording the editor's own fresh read",
        "vacuum.py",
        "        if map_read_succeeded:\n"
        "            self.coordinator.note_map_position_sample()\n",
        "        if False:\n            self.coordinator.note_map_position_sample()\n",
    ),
]

MUTATIONS = tuple(
    Mutation(name, module, old, new, ('tests/test_position_trust_wiring.py',))
    for name, module, old, new in CASES
)


if __name__ == '__main__':
    raise SystemExit(main(MUTATIONS))
