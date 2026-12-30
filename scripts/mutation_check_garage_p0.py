"""Mutate garage setup and safety interlocks only in the offline test copy."""

from mutation_check_door_sweep import Mutation, main

OWNER = "tests/test_garage_ownership_release.py::test_"
SETUP = OWNER + "atomic_setup"
ROUTINE = OWNER + "only_unbound_routine_can_go_direct"
RUNTIME = "garage_runtime.py"
BINDING = "tests/test_garage_binding_guard.py::test_"
BINDING_GUARD = "garage_binding_guard.py"
RETIRING = 'if retiring and (cover is None or cover.state in ("unknown", "unavailable")):'
SAFETY = "garage_safety.py"
DOOR = "garage_door.py"
EXTERNAL = "tests/test_garage_unmanaged.py::test_"
STARTUP = EXTERNAL + "startup_window_is_single_and_preemptible"
BRAKE = EXTERNAL + "brake_requires_fresh_same_floor_pause"
CONCURRENCY = "tests/test_garage_brake_concurrency.py::test_"
VISIT = "tests/test_garage_dock_service_guard.py::test_"
LOSS = VISIT + "live_visit_never_grants_close_or_reopens"
DEPART = VISIT + "departure_after_unconfirmed_stop_brakes_only_once_more"

MUTATIONS = (
    Mutation(
        "startup_position_accepts_changed_floor_generation", "garage_guard_position.py",
        'confirmation, getattr(runtime.coordinator, "position_saved_at", None)',
        'confirmation, None',
        ("tests/test_garage_guard_position.py::test_no_cabinet_exemption_from_unverified_position[generation]",),
    ),
    Mutation(
        "startup_position_reverts_to_unshifted_edge", "garage_guard_position.py",
        "return relative_clearance(frame, confirmation, sweep, generation)[0]",
        "return sweep.past_exit(frame.x, frame.y)",
        ("tests/test_garage_guard_position.py::test_startup_uses_both_edges_without_strict_walls",),
    ),
    Mutation(
        "publish_runtime_before_listener_registration", RUNTIME,
        "            await runtime.async_start()",
        "            coordinator.garage_runtime = runtime\n"
        "            await runtime.async_start()",
        (SETUP + "[listen]",),
    ),
    Mutation(
        "cancelled_setup_keeps_listeners", RUNTIME,
        "if runtime is not None and not committed:",
        "if False:",
        (SETUP + "[cancel]",),
    ),
    Mutation(
        "missing_runtime_reports_invalid_phase", "garage_entities.py",
        'return snapshot["phase"] if snapshot is not None else "blocked"',
        'return snapshot["phase"] if snapshot is not None else "recovering"',
        (ROUTINE,),
    ),
    Mutation(
        "disabled_binding_during_reload_runs_routine", "button.py",
        "            if error:\n                raise GarageControlError(error)",
        "            if error and is_garage_configured(self._coordinator):\n"
        "                raise GarageControlError(error)",
        (ROUTINE,),
    ),
    Mutation(
        "ignore_sibling_protective_pause", BINDING_GUARD,
        "for device in robots.values():", "for device in list(robots.values())[:1]:",
        (BINDING + "busy_sibling_rejects_before_write[protection]",),
    ),
    Mutation(
        "static_hold_permanently_blocks_disable", RUNTIME,
        "self._closed or self._passage_lock.locked()",
        "self._closed or controller.held_at_door or self._passage_lock.locked()",
        (BINDING + "static_fault_allows_repair_or_disable_without_contacts[True-held_at_door]",),
    ),
    Mutation(
        "external_disable_drops_reload_guard", "__init__.py",
        "            coordinator.garage_setup_error = 'garage_reload_blocked'",
        "            coordinator.garage_setup_error = None",
        (BINDING + "external_disable_revokes_before_reload[false]",),
    ),
    Mutation(
        "reload_hides_blocked_state_before_shutdown", "__init__.py",
        "                    runtime.publish()", "                    pass",
        (BINDING + "external_disable_revokes_before_reload[false]",),
    ),
    Mutation(
        "disabled_draft_interrupts_sibling", BINDING_GUARD,
        'if not old.get("enabled") and not new.get("enabled") and not was_locked:', "if False:",
        (BINDING + "disabled_draft_does_not_interrupt_busy_sibling",),
    ),
    Mutation(
        "require_unbound_sibling_docked", BINDING_GUARD,
        "if device.duid in affected and not _parked(device):", "if not _parked(device):",
        (BINDING + "unbound_sibling_need_not_be_docked",),
    ),
    Mutation(
        "offline_old_door_blocks_repair", BINDING_GUARD,
        RETIRING, "if False:",
        (BINDING + "offline_cover_repair",),
    ),
    Mutation(
        "adopt_offline_replacement", BINDING_GUARD,
        "retiring = entity_id not in new_doors", "retiring = True",
        (BINDING + "offline_cover_cannot_be_kept_or_adopted[unavailable-cover.new]",
         BINDING + "offline_cover_cannot_be_kept_or_adopted[restored-cover.new]"),
    ),
    Mutation(
        "restored_old_door_blocks_retirement", BINDING_GUARD,
        'not retiring and cover.attributes.get("restored")', 'cover.attributes.get("restored")',
        (BINDING + "offline_cover_repair",),
    ),
    Mutation(
        "moving_door_treated_as_offline", BINDING_GUARD,
        RETIRING, "if retiring:",
        (BINDING + "offline_cover_rejects_moving_old_door",),
    ),
    Mutation(
        "binding_write_does_not_block_commands", "config_flow.py",
        '            coordinator.garage_setup_error = "garage_reload_blocked"',
        "            coordinator.garage_setup_error = None",
        (BINDING + "failure_restores_prior_error_and_blocks_interleaved_start[false]",),
    ),
    Mutation(
        "restart_treats_unknown_position_as_safe", SAFETY,
        "if clear is True:", "if clear is not False:",
        (STARTUP + "[timeout]",),
    ),
    Mutation(
        "danger_zone_waits_for_map", SAFETY,
        "elif clear is False:", "elif False:",
        (STARTUP + "[inside]",),
    ),
    Mutation(
        "return_ignored_during_map_window", SAFETY,
        "if (state not in ACTIVE_CLEANING_STATES or opened or rt.managing_motion()",
        "if self._window is not None and state in RETURNING_STATES:\n"
        "            return\n        if (state not in ACTIVE_CLEANING_STATES or opened or rt.managing_motion()",
        (STARTUP + "[return]",),
    ),
    Mutation(
        "second_poll_extends_map_window", SAFETY,
        "elif first:", "elif first or self._window is not None:",
        (STARTUP + "[outside]",),
    ),
    Mutation(
        "late_map_callback_overrides_timeout", SAFETY,
        "if self._window is not None and loop.time() >= self._deadline:", "if False:",
        (EXTERNAL + "map_callback_cannot_extend_deadline",),
    ),
    Mutation(
        "stop_at_first_missing_map_after_clearance", SAFETY,
        "elif self._outside_floor is not None and self._window is None:", "elif False:",
        (EXTERNAL + "outside_gap[recover]",),
    ),
    Mutation(
        "allow_prolonged_loss_of_outside_evidence", SAFETY,
        "self._deadline = loop.time() + MAP_GAP_SECONDS", "self._deadline = loop.time() + 600",
        (EXTERNAL + "outside_gap[timeout]",),
    ),
    Mutation(
        "discard_last_status_before_pause_deadline", 'garage_return_flow.py',
        'await read()\n'
        '                    if (confirmed := check_sample()) is not None:',
        'await read()\n'
        '                    if False:',
        (CONCURRENCY + "final_brake_read_is_checked_before_sleep[confirmed]",),
    ),
    Mutation(
        "external_open_cancels_safety_brake", RUNTIME,
        "if self._safety.busy and self.controller.held_at_door:", "if False:",
        (CONCURRENCY + "external_cover_does_not_cancel_locked_brake[open_cover]",),
    ),
    Mutation(
        "protective_pause_accepts_precommand_status", 'garage_return_flow.py',
        "if self.robot_state() == 'paused' and self.sample_after(before, sent):\n"
        '                    return (type(floor)',
        "if self.robot_state() == 'paused':\n"
        '                    return (type(floor)',
        (BRAKE + "[old]",),
    ),
    Mutation(
        "protective_pause_accepts_another_floor", 'garage_return_flow.py',
        "return (type(floor) is int and self.robot.map_flag == floor",
        "return (type(floor) is int",
        (BRAKE + "[floor]",),
    ),
    Mutation(
        "close_alarm_masks_unconfirmed_pause", 'garage_close_flow.py',
        'if not paused:\n'
        "        self.hold_at_door('pause_not_confirmed')",
        'if stopped and not paused:\n'
        "        self.hold_at_door('pause_not_confirmed')",
        ("tests/test_garage_close_protection.py::test_protective_pause_requires_fresh_response_in_same_window[timeout]",),
    ),
    Mutation(
        "protective_pause_corrupts_passage_state", SAFETY,
        "confirmed = await c.brake_robot(rt.pause_return_robot, epoch)",
        "c._pause_epoch = epoch\n        confirmed = await c.brake_robot(rt.pause_return_robot, epoch)",
        (EXTERNAL + "external_trip_is_observed_without_ownership[False-docking]",),
    ),
    Mutation(
        "protective_pause_grants_automatic_resume", SAFETY,
        "confirmed = await c.brake_robot(rt.pause_return_robot, epoch)",
        "confirmed = await c.brake_robot(rt.pause_return_robot, epoch)\n"
        "        if confirmed:\n            await rt.async_control_command('app_resume', refresh=False)",
        (EXTERNAL + "external_trip_is_observed_without_ownership[False-docking]",),
    ),
    *(
        Mutation(
            f"ignore_return_{state}", SAFETY,
            "if state not in _MOVING or opened:",
            f"if state not in _MOVING or opened or state == {state!r}:",
            (EXTERNAL + f"external_trip_is_observed_without_ownership[False-{state}]",),
        )
        for state in ("returning_home", "docking", "going_to_wash_the_mop")
    ),
    *(
        Mutation(
            f"omit_service_{state}", "v1_task_state.py", f'    "{state}",\n', "",
            (LOSS + f"[after-{state}]",),
        )
        for state in ("washing_the_mop", "washing_the_mop_2", "emptying_the_bin",
                      "attaching_the_mop", "detaching_the_mop")
    ),
    Mutation(
        "dock_service_grants_parked_clearance", DOOR,
        "return (self._dock_revoked_at is None",
        "return self.robot_state() in DOCK_SERVICE_STATES or (self._dock_revoked_at is None",
        (LOSS + "[after-washing_the_mop]",),
    ),
    Mutation(
        "miss_topup_door_loss", SAFETY,
        "if state in DOCK_SERVICE_STATES or (state in _CHARGING and c.task_running()):",
        "if state in DOCK_SERVICE_STATES:",
        (LOSS + "[after-charging]",),
    ),
    Mutation(
        "topup_does_not_rearm_on_departure", SAFETY,
        "self._dock_retry = True", "self._dock_retry = state not in _CHARGING",
        (DEPART + "[False-charging_complete]",),
    ),
    Mutation(
        "repeated_pause_with_every_motion_frame", SAFETY,
        "                self._dock_retry = self._saw_pause = False", "                self._saw_pause = False",
        (DEPART + "[False-attaching_the_mop]",),
    ),
    Mutation(
        "safe_departure_consumes_future_brake", SAFETY,
        "if state in _MOVING and not opened and (self._dock_retry or self._saw_pause):",
        "if state in _MOVING and opened:\n"
        "                self._dock_retry = self._saw_pause = False\n"
        "            if state in _MOVING and not opened and (self._dock_retry or self._saw_pause):",
        (VISIT + "open_departure_does_not_consume_protection_against_later_door_loss",),
    ),
)

if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS))
