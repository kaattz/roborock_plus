"""Confirm the controlled-exit tests catch the defects that shipped.

Two rounds of real failures are pinned here:

* 2026-11-08, first live run: the arrival check read a field the observation does
  not define, so every exit died on its deadline and left the door open with no
  alarm. Nothing failed, because nothing tested the trip.
* 2026-11-08, same day: the exit was reworked so the waypoint is a direction plus
  a distance instead of two raw coordinates. The obvious direction rule -- head
  for the nearest edge -- is wrong for this house, by 900mm.

Each mutation puts one piece of the old (or tempting) behaviour back and requires
the suite to go red.

The baseline and mutations run in a disposable copy. Production checkout files
are only read, including when a subprocess fails, times out or is interrupted.
"""

from mutation_check_door_sweep import Mutation, main

RUNTIME = "garage_runtime.py"
DOOR = "garage_door.py"
CONFIG = "garage_config.py"
TRIP = "tests/test_controlled_exit_runtime.py::test_"
GEOMETRY = "tests/test_exit_geometry.py::test_"
OWNER = "tests/test_garage_ownership_release.py::test_"

MUTATIONS = (
    Mutation(
        'read_the_missing_attribute_again', 'garage_exit.py',
        '        if after_dispatch and self.controller.controlled_exit_arrived(target):\n',
        "        position = getattr(self.controller.robot, 'position', None)\n"
        "        x = getattr(position, 'x', None)\n"
        "        y = getattr(position, 'y', None)\n"
        '        if x is not None and y is not None and math.hypot(\n'
        '                x - target[0], y - target[1]) <= 200:\n',
        (TRIP + 'controlled_exit_sequence_preserves_command_order',),
    ),
    Mutation(
        'drop_the_position_from_the_observation', RUNTIME,
        "            x=position_x, y=position_y,\n",
        "",
        (TRIP + 'the_robot_observation_carries_a_usable_position',),
    ),
    Mutation(
        'trust_the_distance_alone', DOOR,
        "        if not self.robot_outside():\n"
        "            return False\n"
        "        return self.trip_finished()\n",
        "        return self.trip_finished()\n",
        (TRIP + 'a_robot_idle_but_still_inside_is_never_an_arrival',),
    ),
    Mutation(
        'forget_the_settle', RUNTIME,
        "    CONTROLLED_EXIT_SETTLE_SAMPLES = 2\n",
        "    CONTROLLED_EXIT_SETTLE_SAMPLES = 1\n",
        (TRIP + 'a_single_sample_of_trip_end_is_not_enough_to_close_the_door',),
    ),
    Mutation(
        'close_on_failed_goto', 'garage_exit.py',
        '        if epoch == self.controller.command_epoch:\n'
        '            self._record_controlled_exit_failure(err)\n',
        '        if epoch == self.controller.command_epoch:\n'
        '            if self.controller.robot_outside():\n'
        '                await self.controller.close_door()\n'
        '            self._record_controlled_exit_failure(err)\n',
        (TRIP + 'failed_goto_releases_before_publishing_and_never_requests_close',),
    ),
    Mutation(
        'let_a_failed_exit_vanish', 'garage_exit.py',
        '        if epoch == self.controller.command_epoch:\n'
        '            self._record_controlled_exit_failure(err)\n',
        '        if epoch == self.controller.command_epoch:\n'
        '            pass\n',
        (TRIP + 'the_exit_failure_is_reported_with_its_own_reason_not_a_door_fault',),
    ),
    Mutation(
        'sync_while_still_owned', 'garage_exit.py',
        '    self.controller.task_in_progress = False\n'
        '    self.controller.last_error = reason\n',
        '    self.controller.last_error = reason\n',
        (TRIP + 'failed_goto_releases_before_publishing_and_never_requests_close',),
    ),
    Mutation(
        'leave_the_sequence_flag_set', RUNTIME,
        "            controller.task_in_progress = previous_owner\n",
        "            controller.task_in_progress = True\n",
        (TRIP + 'a_failed_exit_leaves_the_door_open_when_the_robot_is_not_confirmed_outside',),
    ),
    Mutation(
        'swallow_the_failure_event', 'garage_exit.py',
        '        self._dock_issue = reason\n'
        '    self.notify(reason)\n',
        '        self._dock_issue = reason\n',
        (TRIP + 'a_goto_response_error_after_one_outside_idle_report_leaves_the_door_open',),
    ),
    Mutation(
        'skip_controlled_exit', RUNTIME,
        "            elif name in _CONTROLLED_EXIT_COMMANDS and self._should_controlled_exit(name):\n",
        "            elif False:\n",
        (TRIP + 'controlled_exit_sequence_preserves_command_order',),
    ),
    Mutation(
        'close_door_immediately_after_controlled_exit', 'garage_exit.py',
        '    self._require_command_epoch(epoch)\n'
        "    self.controller.phase = 'outside'\n",
        '    self._require_command_epoch(epoch)\n'
        '    await self.controller.close_door()\n'
        "    self.controller.phase = 'closed_outside'\n",
        (TRIP + 'controlled_exit_sequence_preserves_command_order',),
    ),
    Mutation(
        'head_for_the_nearest_edge', CONFIG,
        "    dock_x, dock_y = dock\n"
        "    vy = (zone_min[1] + zone_max[1]) / 2 - dock_y\n",
        "    dock_x, dock_y = dock\n"
        "    candidates = {\n"
        "        'west': dock_x - zone_min[0], 'east': zone_max[0] - dock_x,\n"
        "        'north': dock_y - zone_min[1], 'south': zone_max[1] - dock_y,\n"
        "    }\n"
        "    return min(candidates, key=candidates.get)\n"
        "    vy = (zone_min[1] + zone_max[1]) / 2 - dock_y\n",
        (GEOMETRY + 'auto_picks_the_measured_exit_direction',),
    ),
    Mutation(
        'ignore_the_manual_override', CONFIG,
        "    if requested in EXIT_AXES:\n"
        "        return requested\n",
        "    if requested in EXIT_AXES:\n"
        "        requested = 'auto'\n",
        (GEOMETRY + 'a_manual_direction_wins_over_auto',),
    ),
    Mutation(
        'manual_open_while_docked_marks_outside', RUNTIME,
        "            if self.controller.robot_docked() and not self.controller.task_running():\n"
        "                self.controller.phase = 'idle'\n",
        "            if False:\n"
        "                self.controller.phase = 'idle'\n",
        (TRIP + 'manual_open_while_docked_and_idle_keeps_phase_idle',),
    ),
    Mutation(
        'keep_the_old_tolerance', CONFIG,
        "CONTROLLED_EXIT_TOLERANCE_MM = 200",
        "CONTROLLED_EXIT_TOLERANCE_MM = 400",
        (GEOMETRY + 'the_tolerance_keeps_the_robot_well_clear_of_the_edge',),
    ),
    Mutation(
        'build_the_target_from_coordinates', 'garage_exit.py',
        '    geometry = self._exit_geometry()\n'
        '    if distance is None or geometry is None:\n'
        "        raise GarageControlError('exit_target_unavailable')\n",
        "    return {'x': int(self.binding['controlled_exit_x']),\n"
        "            'y': int(self.binding['controlled_exit_y']),\n"
        "            'direction': 'north',\n"
        "            'distance_mm': 0,\n"
        "            'timeout': float(self.binding['controlled_exit_timeout_seconds'])}\n"
        '    geometry = self._exit_geometry()\n'
        '    if distance is None or geometry is None:\n'
        "        raise GarageControlError('exit_target_unavailable')\n",
        (TRIP + 'retired_coordinates_cannot_redirect_the_current_exit',),
    ),
    Mutation(
        'keep_ownership_after_shutdown', RUNTIME,
        "        owners = getattr(self.hass, 'data', {}).get(REGISTRY_KEY)\n"
        "        if isinstance(owners, dict):\n"
        "            cover = self.binding.get('cover_entity_id')\n"
        "            if cover is not None and owners.get(cover) is self:\n"
        "                del owners[cover]\n",
        "",
        (OWNER + 'shutdown_releases_the_door_for_the_next_runtime',),
    ),
    Mutation(
        'let_the_tolerance_decide_arrival', DOOR,
        "        if not self.robot_outside():\n"
        "            return False\n"
        "        return self.trip_finished()\n",
        "        if not self.robot_outside():\n"
        "            return False\n"
        "        position = self.contained_position()\n"
        "        if position is not None:\n"
        "            from .garage_config import CONTROLLED_EXIT_TOLERANCE_MM\n"
        "            if math.hypot(position[0] - target[0], position[1] - target[1]) <= CONTROLLED_EXIT_TOLERANCE_MM:\n"
        "                return True\n"
        "        return self.trip_finished()\n",
        (GEOMETRY + 'arrival_is_decided_by_the_trip_not_by_the_tolerance',),
    ),
)


if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS))
