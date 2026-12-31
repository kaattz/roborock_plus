"""T58–T61. Run the original tests, then one change at a time in a disposable copy."""

from garage_recovery_blueprint_mutations import BLUEPRINT_FILES, BLUEPRINT_MUTATIONS
from mutation_check_door_sweep import Mutation, main

RUNTIME = "garage_runtime.py"
DOOR = "garage_door.py"
RETURN = "garage_return_flow.py"
ALERT = "tests/fixtures/garage_automations/roborock_garage_issue_notify.yaml"
SUPPORT_FILES = (*BLUEPRINT_FILES, ALERT)
READY = "tests/test_garage_recovery_readiness.py::test_"
EVENT = "tests/test_garage_recovery_events.py::test_"
REPLAY = "tests/test_garage_recovery_replay.py::test_"
DENY = (READY + "diagnostics_and_real_reset_reject_the_same_fault",)
PURE = (READY + "capturing_diagnostics_is_read_only",)
HINT = (EVENT + "one_hint_after_the_entire_window_not_a_second_issue",)
HISTORY = (REPLAY + "reason_history_is_bounded_and_isolated",)

MUTATIONS = (
    Mutation("M01 charging as pause", RETURN,
             "self.robot_state() == 'paused' and self.sample_after(before, sent)",
             "self.robot_state() in ('paused', 'charging') and self.sample_after(before, sent)",
             (REPLAY + "afternoon_fast_docking",)),
    Mutation("M02 automatic reset on ready", RUNTIME,
             "                self.hass.bus.async_fire(EVENT_RECOVERY_READY, {",
             "                self.reset(recover=True)\n                self.hass.bus.async_fire(EVENT_RECOVERY_READY, {",
             HINT),
    Mutation("M03 hint clears active issue", RUNTIME,
             "                self._recovery_notified_generation = c.fault_generation",
             "                self._recovery_notified_generation = c.fault_generation\n                self._last_issue = None",
             HINT),
    Mutation("M04 skip stable charging", RUNTIME,
             "or not self._dock_settled(robot) or c.fault_utc is None",
             "or c.fault_utc is None", (READY + "only_real_charging_samples_complete_the_window",),
             also=(("or robot.sample_started_utc - max(self._dock_polls.first_end, c.fault_utc)",
                    "or 99999"),)),
    Mutation("M05 credit pre-fault charging", RUNTIME,
             "max(self._dock_polls.first_end, c.fault_utc)", "min(self._dock_polls.first_end, c.fault_utc)",
             (EVENT + "updated_fault_time_does_not_replace_incident_identity",)),
    Mutation("M06 declare ready with missing contact", RUNTIME,
             "blocker = err.reason", "blocker = None if err.reason == 'feedback_unavailable' else err.reason",
             DENY),
    Mutation("M07 allow moving door", DOOR,
             "if (self._cover_moving or self.state.open.source != 'contact'",
             "if (self.state.open.source != 'contact'", DENY),
    Mutation("M08 short exit hides invalid calibration", RUNTIME,
             "blocker = err.reason", "blocker = None if self._uses_short_exit else err.reason",
             (READY + "no_raw_pose_needed_only_for_reviewed_short_exit",)),
    Mutation("M09 hide missing dock clearance", RUNTIME,
             "blocker = err.reason", "blocker = None if err.reason == 'dock_clearance_unverified' else err.reason",
             DENY),
    Mutation("M10 overlook active motion", RUNTIME,
             "if (self._passage_lock.locked() or self.managing_motion() or self._safety.busy",
             "if (False", DENY),
    Mutation("M11 ignore SDK", RUNTIME,
             "or not self._idle_sdk_matches()):\n            raise GarageControlError('garage_task_active')",
             "):\n            raise GarageControlError('garage_task_active')", DENY),
    Mutation("M12 trust cached ready", RUNTIME, "            self._verify_reset()",
             "            pass", (READY + "live_reset_must_not_trust_a_ready_snapshot",)),
    Mutation("M13 observe in snapshot", RUNTIME,
             "        required = c.held_at_door or c.close_interrupted",
             "        c.observe_reset_endpoint()\n        required = c.held_at_door or c.close_interrupted", PURE),
    Mutation("M14 re-enter live verification", RUNTIME,
             "                self._require_recovery_context()\n                self._require_recovery_evidence()",
             "                self._verify_reset()", PURE),
    Mutation("M15 offer reset for setup failure", "garage_entities.py",
             "attributes.update(recovery_required=False", "attributes.update(recovery_required=True",
             (READY + "setup_failures_hide_even_a_previously_ready_snapshot",)),
    Mutation("M16 blocked means physical hold", RUNTIME,
             "required = c.held_at_door or c.close_interrupted",
             "required = phase == 'blocked' or c.held_at_door or c.close_interrupted",
             (READY + "nonphysical_states_do_not_offer_recovery",)),
    Mutation("M17 announce before ready", RUNTIME,
             "attrs['recovery_required'] and attrs['recovery_ready']", "attrs['recovery_required']", HINT),
    Mutation("M18 event storm", RUNTIME,
             "and self._recovery_notified_generation != c.fault_generation", "and True", HINT),
    Mutation("M19 dropout rearms", RUNTIME,
             "            if (attrs['recovery_required']",
             "            if not attrs['recovery_ready']:\n                self._recovery_notified_generation = None\n"
             "            if (attrs['recovery_required']",
             (EVENT + "contact_dropout_and_failed_reset_do_not_rearm",)),
    Mutation("M20 misuse warning channel", RUNTIME, "async_fire(EVENT_RECOVERY_READY, {",
             "async_fire(EVENT_GARAGE_ISSUE, {", HINT),
    Mutation("M21 stale vacuum entity", RUNTIME,
             "entity_id = self.coordinator.vacuum_entity_id", "entity_id = None",
             (EVENT + "both_events_resolve_the_same_robot",)),
    Mutation("M22 never rearm", DOOR, "self._fault_generation += 1", "self._fault_generation = 1",
             (EVENT + "only_successful_reset_rearms_the_next_static_hold",)),
    Mutation("M23 lose first cause", DOOR, "        if self._initial_reason is None:",
             "        if True:", (REPLAY + "morning_interrupted_manual_return",)),
    Mutation("M24 unbounded history", DOOR, "(*self._reason_history, reason)[-5:]",
             "(*self._reason_history, reason)", HISTORY),
    Mutation("M25 duplicate cause", DOOR, "if not self._reason_history or self._reason_history[-1] != reason:",
             "if True:", HISTORY),
    Mutation("M26 omit safety report", "garage_safety.py", "controller.record_fault_reason(reason)", "pass",
             (REPLAY + "safety_report_records_confirmed_pause",)),
    Mutation("M27 discard cause at manual handoff", RUNTIME,
             "                    self._safety.manual_return_accepted()",
             "                    controller.end_fault_cycle()\n                    self._safety.manual_return_accepted()",
             (REPLAY + "morning_interrupted_manual_return",)),
    *BLUEPRINT_MUTATIONS,
    Mutation("M35 recovery triggers danger alert", ALERT, "level: info", "level: warning",
             ("tests/test_garage_dock_issue_notify.py::test_recovery_and_active_issue_are_independent",)),
)


if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS, support_files=SUPPORT_FILES))
