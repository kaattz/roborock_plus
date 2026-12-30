"""Short exit, fixed opening and status cadence, weakened in an isolated copy."""
from mutation_check_door_sweep import Mutation, main


def fault(name, module, before, after, case):
    return Mutation(name, module, before, after,
                    ('tests/test_garage_short_exit.py::test_' + case,))


MUTATIONS = (
    fault('idle_without_manual', 'garage_exit.py', "robot.state == 'idle' and self.manual and robot.task_active is False",
          "robot.state == 'idle' and robot.task_active is False",
          'incomplete_or_interrupted_evidence_never_dispatches_clean[no_manual]'),
    fault('pre_command_manual', 'garage_exit.py', 'if start <= self.sent or end == self.last_end:',
          'if end == self.last_end:',
          'incomplete_or_interrupted_evidence_never_dispatches_clean[pre_dispatch]'),
    fault('single_idle', 'garage_exit.py', 'self.idle_since = end', 'self.idle_since = end\n                self.settled = True',
          'incomplete_or_interrupted_evidence_never_dispatches_clean[cached_idle]'),
    fault('instant_idle', 'garage_exit.py', 'elif start >= self.idle_since + 1:', 'elif start >= self.idle_since:',
          'incomplete_or_interrupted_evidence_never_dispatches_clean[too_short]'),
    fault('ignore_brief_door_loss', 'garage_exit.py', 'self._short_exit.fault:\n'
                                                         '        raise GarageControlError(self._short_exit.fault)',
          'False:\n'
          '        raise GarageControlError(self._short_exit.fault)',
          'fast_recovery_cannot_hide_missing_evidence[contact]'),
    fault('fallback_to_idle_clean', 'garage_runtime.py', 'short = name in _CONTROLLED_EXIT_COMMANDS and self._uses_short_exit',
          'short = self._should_controlled_exit(name) and self._uses_short_exit',
          'retry_after_incomplete_idle_cannot_bypass_short_exit'),
    Mutation('skip_fixed_charge_wait', 'garage_exit.py',
             'return self._dock_settled(self.controller.robot, minimum_seconds=1)', 'return True',
             ('tests/test_fixed_opening.py::test_wait_interruption_cannot_be_repaired_by_later_polls[read_failed]',)),
    Mutation('forget_closed_contact_loss', 'garage_exit.py',
             'if waiting:\n'
             "            self._exit_dock_fault = 'close_not_confirmed'", 'if waiting:\n'
                                                                                           '            pass',
             ('tests/test_fixed_opening.py::test_wait_interruption_cannot_be_repaired_by_later_polls[contact]',)),
    Mutation('skip_fixed_dispatch_check', 'garage_door.py',
             '            self.check_fixed_exit()', '            pass',
             ('tests/test_fixed_opening.py::test_recheck_at_open_dispatch[revision]',)),
    Mutation('ignore_parked_sweep_contact', 'door_sweep_context.py',
             "if sweep.hits(parked['x'], parked['y']):", 'if False:',
             ('tests/test_garage_short_exit.py::test_fixed_start_never_waives_physical_review[clearance]',)),
    fault('accept_late_poll', 'garage_exit.py', 'if end - self.last_end > max_age:', 'if False:',
          'short_exit_status_diagnostic[poll_gap]'),
    fault('reuse_idle_before_map_loss', 'garage_exit.py', 'self.idle_since = None', 'pass',
          'original_map_needs_two_new_idles[second_idle]'),
    fault('keep_settled_after_map_loss', 'garage_exit.py', 'self.settled = False', 'pass',
          'original_map_needs_two_new_idles[after_pair]'),
    fault('accept_inflight_recovery', 'garage_exit.py', 'self.missing_at is not None and start <= self.missing_at', 'False',
          'inflight_idle_before_map_loss_cannot_restore_it'),
    fault('ignore_wrong_map_push', 'garage_runtime.py', 'type(map_flag) is int and map_flag == trip.floor', 'type(map_flag) is int',
          'missing_floor_never_masks_revocation[wrong_push]'),
    Mutation('miss_explicit_map_selection', 'coordinator.py',
             'runtime.observe_map_selection()', 'pass',
             ('tests/test_garage_sampling_guards.py::test_short_exit_status_cadence_and_catch_up[manual_map_selected]',)),
    Mutation('coerce_invalid_floor', 'v1_status_polling.py',
             'await _refresh_garage_status(status, short_exit=True)', 'await status.refresh()',
             ('tests/test_garage_direct_status.py::test_remote_exit_invalid_map_cannot_be_coerced_to_floor_zero',)),
    Mutation('discover_during_remote_mode', 'coordinator.py',
             'if priority:\n            if changed:', 'if False:\n            if changed:',
             ('tests/test_garage_sampling_guards.py::test_short_exit_status_cadence_and_catch_up[failed]',)),
)


if __name__ == '__main__':
    raise SystemExit(main(MUTATIONS))
