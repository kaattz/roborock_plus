"""Check the second garage safety batch in an isolated, device-free copy."""

from mutation_check_door_sweep import Mutation, main

RUNTIME = "garage_runtime.py"
DOOR = "garage_door.py"
STAGE = "tests/test_garage_stage_integration.py::test_stage_"
DISPATCH = STAGE + "settings_and_command_wait_for_final_close"
SEQUENCE = "tests/test_garage_stage_service.py::test_stage_sequence"
ARRIVAL = "tests/test_garage_fast_arrival.py::test_"
VALID = ARRIVAL + "post_resume_arrival_ends_only_this_passage"
INVALID = ARRIVAL + "invalid_arrival_never_completes_passage"
RESET = "tests/test_garage_explicit_reset.py::test_"
UNSAFE = RESET + "reset_rejects_unsafe"
BOUNDARY = "tests/test_garage_service_boundaries.py::test_"
SSH = "tests/test_no_committed_secrets.py::test_"
HELPER = "scripts/ha_ssh.py"
CALLERS = ("garage_button_cycle/verify_deployed.py", "validate_map_block_against_library.py")
BLUEPRINT = "blueprints/扫地机分区定时清扫.yaml"
NOTIFY = "tests/test_blueprint_door_and_notify.py::test_"
OPTIONAL_NOTIFY = NOTIFY + "every_notification_is_optional_and_best_effort"
NOTIFY_INPUT = NOTIFY + "every_outcome_has_a_notification_switch"
SUPPORT_FILES = (BLUEPRINT, HELPER, *("scripts/" + name for name in CALLERS))
Q10_STAGE = '''    """Representation of a Roborock Q10 vacuum."""

    async def async_start_garage_cleaning_stage(
        self, stage: dict[str, Any], previous_receipt: dict[str, Any] | None = None,
'''

T42 = (
    Mutation(
        "stage_accepts_missing_settings", "garage_stage.py",
        "if not _REQUIRED <= seen or", "if False or",
        ("tests/test_garage_stage_service.py::test_invalid_stage_has_no_side_effects[missing]",),
    ),
    Mutation(
        "skip_settings_before_short_exit", 'garage_exit.py',
        "await prepare(lambda: self._require_short_exit(epoch, floor))", "pass",
        ("tests/test_garage_stage_service.py::test_stage_settings_precede_short_departure[app_start]",),
    ),
    Mutation(
        "ignore_stage_settings", RUNTIME,
        "for setting in settings:", "for setting in ():",
        (DISPATCH,),
    ),
    Mutation(
        "reverse_stage_settings", RUNTIME,
        "for setting in settings:", "for setting in reversed(settings):",
        (DISPATCH,),
    ),
    Mutation(
        "discard_stage_parameters", RUNTIME,
        "return await send(command, params)", "return await send(command, None)",
        (DISPATCH,),
    ),
    # Both the shared dispatch and the stage callback check the final endpoint.
    Mutation(
        "dispatch_stage_after_losing_full_open", RUNTIME,
        "                self._require_open_dispatch(epoch, resuming=resuming)\n            dispatch =",
        "            dispatch =",
        (STAGE + "lost_open_after_last_setting_blocks_clean",),
        also=(("if not c.open_confirmed() or not c.return_open() or c.held_at_door:", "if False:"),),
    ),
    Mutation(
        "charging_before_stage_start_is_success", RUNTIME,
        "            if not sequence.done():",
        "            if c.robot_docked() and not c.task_running():\n"
        "                return\n            if not sequence.done():",
        (SEQUENCE + "[never_started]",),
    ),
    Mutation(
        "ignore_final_close_failure", RUNTIME,
        "            if c.held_at_door or self._safety.issue:",
        "            if sequence.done():\n                return\n"
        "            if c.held_at_door or self._safety.issue:",
        (SEQUENCE + "[failed]", SEQUENCE + "[forbidden]"),
    ),
    Mutation(
        "skip_stage_monitor_wait", RUNTIME,
        "await self._await_stage_completion(timeout, epoch=epoch, sequence=self._sequence_task)",
        "pass",
        (DISPATCH,),
    ),
    Mutation(
        "stage_timeout_cancels_safety_monitor", RUNTIME,
        "                raise GarageControlError('stage_timeout')",
        "                sequence.cancel()\n                await asyncio.sleep(0)\n"
        "                raise GarageControlError('stage_timeout')",
        (SEQUENCE + "[timeout]",),
    ),
)

T43 = (
    Mutation(
        "ignore_arrival_before_returning_poll", 'garage_return_flow.py',
        "if self.arrived_after_resume(dispatch, direct):", "if False:",
        (VALID + "[charging-refresh]",),
    ),
    Mutation(
        "ignore_valid_dock_service_after_lost_reply", RUNTIME,
        " or controller.arrived_after_resume(dispatch, direct)", "",
        (VALID + "[washing_the_mop-lost]",),
    ),
    Mutation(
        "arrival_accepts_active_return_flag", 'garage_return_flow.py',
        "and getattr(robot, 'in_returning', None) == 0", "",
        (INVALID + "[flag-charging-refresh]", INVALID + "[missing-charging-refresh]"),
    ),
    Mutation(
        "arrival_accepts_another_floor", 'garage_return_flow.py',
        "and robot.sample_map_flag == robot.map_flag == self._pause_map", "",
        (INVALID + "[floor-charging-refresh]",),
    ),
    Mutation(
        "arrival_forgets_intervening_door_loss", DOOR,
        "if self._return_dispatch is not None and not self.return_open():", "if False:",
        (INVALID + "[door-charging-lost]",),
    ),
    Mutation(
        "arrival_accepts_another_resume", 'garage_return_flow.py',
        " and self._return_dispatch is dispatch", "",
        (INVALID + "[swapped-charging-refresh]",),
    ),
    Mutation(
        "arrival_forgets_invalid_intermediate_status", 'garage_return_flow.py',
        "if self._unexpected_resume_sample:", "if False:",
        (INVALID + "[bad_flag-charging-refresh]",),
    ),
    Mutation(
        "arrival_uses_sample_requested_before_resume", 'garage_return_flow.py',
        "and self.sample_after(*dispatch, resume_status=direct)", "",
        (INVALID + "[stale-washing_the_mop-refresh]",),
    ),
    Mutation(
        "arrival_accepts_robot_still_cleaning", 'garage_return_flow.py',
        'or self.robot_state() in DOCK_SERVICE_STATES)\n'
        "        and getattr(robot, 'in_returning'",
        "or self.robot_state() in DOCK_SERVICE_STATES or self.robot_state() == 'cleaning')\n"
        "        and getattr(robot, 'in_returning'",
        (ARRIVAL + "unexpected_movement_cannot_claim_arrival[refresh-cleaning]",),
    ),
)

T44 = (
    Mutation(
        "reset_service_silently_observes_only", "vacuum.py",
        "runtime.reset(recover=True)", "runtime.reset()",
        ("tests/test_garage_stage_integration.py::test_reset_service_requests_verified_recovery",),
    ),
    Mutation(
        "reset_ignores_intervening_movement", RUNTIME,
        "                or (self._dock_polls and self._dock_polls.floor != map_flag)):\n"
        "            self._dock_polls = None",
        "                or (self._dock_polls and self._dock_polls.floor != map_flag)):",
        (RESET + "reset_does_not_bridge_an_interruption[push]",),
    ),
    Mutation(
        "reset_counts_pre_fault_charge", RUNTIME,
        "max(self._dock_polls.first_end, c.fault_utc)", "self._dock_polls.first_end",
        (RESET + "reset_requires_post_fault_settle",),
    ),
    Mutation(
        "reset_while_passage_locked", RUNTIME,
        "self._passage_lock.locked() or self.managing_motion() or self._safety.busy",
        "self.managing_motion() or self._safety.busy",
        (UNSAFE + "[lock]",),
    ),
    Mutation(
        "reset_interrupts_protective_brake", RUNTIME,
        "self._passage_lock.locked() or self.managing_motion() or self._safety.busy",
        "self._passage_lock.locked() or self.managing_motion()",
        (UNSAFE + "[protecting_dock]",),
    ),
    Mutation(
        "reset_ignores_endpoint_conflict", RUNTIME,
        "c.observe_reset_endpoint()", "c.refresh()",
        (UNSAFE + "[conflict]", UNSAFE + "[travel]", UNSAFE + "[moving]"),
    ),
    Mutation(
        "reset_ignores_newer_sdk_activity", RUNTIME,
        "or not self._idle_sdk_matches()):\n            raise GarageControlError('garage_task_active')",
        "or False):\n            raise GarageControlError('garage_task_active')",
        (UNSAFE + "[sdk_flag]", UNSAFE + "[sdk_state]"),
    ),
    Mutation(
        "reset_normal_dock_without_clearance", RUNTIME,
        "c.require_docked_clearance(use_saved_sweep=self.uses_parked_center)", "pass",
        (UNSAFE + "[missing_frame]",),
    ),
    Mutation(
        "reset_short_exit_without_signed_sweep", RUNTIME,
        "self._reviewed_sweep(use_saved_sweep=True, require_v3=True)\n        else:\n            phase, error",
        "pass\n        else:\n            phase, error",
        (RESET + "short_exit_rejects_invalid_sweep",),
    ),
    Mutation(
        "reset_revives_stale_permission", RUNTIME,
        "self._verify_reset()\n            c.cancel_return()", "self._verify_reset()",
        (RESET + "reset_revokes_old_epoch",),
    ),
    Mutation(
        "observer_can_unlock_without_operator", RUNTIME,
        "if recover and (c.held_at_door or c.close_interrupted):",
        "if c.held_at_door or c.close_interrupted:",
        (RESET + "observation_reset_cannot_recover",),
    ),
)

T45 = (
    Mutation(
        "door_filter_uses_legacy_top_level_field", BLUEPRINT,
        "                device_class:\n                - door",
        "              device_class:\n                - door",
        (NOTIFY + "the_door_sensor_picker_offers_doors_not_motion",),
    ),
    Mutation(
        "private_notification_script_required_by_default", BLUEPRINT,
        '          default: ""\n          selector:\n            entity:\n              domain:\n              - script',
        '          default: script.offline_example\n          selector:\n            entity:\n              domain:\n              - script',
        (NOTIFY_INPUT,),
    ),
    Mutation(
        "critical_alert_level_not_documented", BLUEPRINT,
        "info、warning 或 critical", "info 或 warning",
        (NOTIFY_INPUT,),
    ),
    Mutation(
        "skip_alert_ignores_blank_script", BLUEPRINT,
        "{{ notify_on_skip and notify_script | default('', true) | trim != '' }}",
        "{{ notify_on_skip }}",
        (OPTIONAL_NOTIFY,),
    ),
    Mutation(
        "alert_error_aborts_cleaning_retry", BLUEPRINT,
        "continue_on_error: true\n            data:\n              level: info\n              title: '{{ area_label }}：本轮跳过'",
        "continue_on_error: false\n            data:\n              level: info\n              title: '{{ area_label }}：本轮跳过'",
        (OPTIONAL_NOTIFY,),
    ),
    Mutation(
        "valid_notification_silently_skipped", BLUEPRINT,
        "{{ clean_started and notify_on_start and notify_script | default('', true) | trim != '' }}",
        "{{ false }}",
        ("tests/ha_native_cleaning_retry.py::test_native_blueprint_and_optional_notifications",),
    ),
    Mutation(
        "stuck_event_selects_first_sibling", "coordinator.py",
        'return er.async_get(self.hass).async_get_entity_id("vacuum", DOMAIN, self.duid_slug)',
        'return er.async_get(self.hass).async_get_entity_id("vacuum", DOMAIN, "first")',
        (BOUNDARY + "renamed_vacuum_uses_exact_device",),
    ),
    Mutation(
        "silently_accept_unsupported_resume", "vacuum.py",
        'raise ServiceNotSupported(DOMAIN, "resume_task", self.entity_id)', "return None",
        (BOUNDARY + "non_v1_garage_methods_reject_without_dispatch",),
    ),
    Mutation(
        "q10_omits_stage_timeout", "vacuum.py",
        Q10_STAGE + "        timeout_minutes: float | None = None,\n", Q10_STAGE,
        (BOUNDARY + "non_v1_stage_timeout_keeps_unsupported_protocol",),
    ),
    Mutation(
        "ssh_helper_silently_selects_default_host", HELPER,
        'os.environ.get("ROBOROCK_HA_HOST")', 'os.environ.get("ROBOROCK_HA_HOST", "offline.invalid")',
        (SSH + "ssh_configuration_is_required[None]",),
    ),
    *(
        Mutation(
            "bypass_shared_ssh_helper_" + caller.split("/")[-1], "scripts/" + caller,
            "from ha_ssh import connect", "from missing_helper import connect",
            (SSH + f"script_uses_shared_ssh_helper[{caller}]",),
        )
        for caller in CALLERS
    ),
)

MUTATIONS = T42 + T43 + T44 + T45

if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS, support_files=SUPPORT_FILES))
