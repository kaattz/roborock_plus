"""Offline adversarial checks for T4–T6 using only an isolated copy."""
from mutation_check_door_sweep import Mutation, main

FIXED = 'tests/test_door_sweep_fixed.py::test_'
EXIT = 'tests/test_exit_sweep.py::test_'
TRACE = 'tests/test_exit_close_shadow.py::test_'

MUTATIONS = (
    Mutation('allow_duplicate_wall_window', 'door_sweep_map_reference.py',
             'raise ValueError("wall_pattern_ambiguous")', 'pass',
             (FIXED + 'bad_baselines_do_not_produce_a_review',)),
    Mutation('accept_saved_floor_replacement', 'door_sweep_fixed.py',
             "or saved['map_added_at'] != map_added_at", "or False",
             (FIXED + 'cross_frame_identity_checks[generation]',)),
    Mutation('ignore_native_dock_mismatch', 'door_sweep_fixed.py',
             'elif reviewed_dock != dock:', 'elif False:',
             (FIXED + 'bad_baselines_do_not_produce_a_review',)),
    Mutation('skip_second_frame_identity', 'door_sweep_fixed.py',
             'if parsed != sample:', 'if False:',
             (FIXED + 'refuse_invalid_second_frame_or_stale_review',)),
    Mutation('ignore_rounding_loss', 'exit_sweep.py',
             'bounds.stopped_mm + bounds.shortfall_mm + loss', 'bounds.stopped_mm + bounds.shortfall_mm',
             (EXIT + 'diagonal_rounding_loss_can_consume_the_last_fraction_of_clearance',)),
    Mutation('ignore_route', 'exit_sweep.py', 'or not route.path.clear', '',
             (EXIT + 'floor_at_target_does_not_explain_wall_or_unknown_under_route',)),
    Mutation('accept_side_exit', 'exit_sweep.py', 'if v <= radius + EPSILON_MM:', 'if False:',
             (EXIT + 'stopped_position_needs_forward_travel_sweep_and_lateral_clearance',)),
    Mutation('accept_sweep_contact', 'exit_sweep.py', 'if sweep.hits(*point, uncertainty_mm=uncertainty):',
             'if False:', (EXIT + 'tangency_counts_as_collision',)),
    Mutation('trust_map_before_settle', 'exit_close_shadow.py',
             'or clean.position_sample.requested_at.timestamp() < settled.utc', 'or False',
             (TRACE + 'independent_verdicts_and_deadlines',)),
    Mutation('count_same_status_twice', 'exit_close_shadow.py',
             'or first.sample_utc == settled.sample_utc', 'or False',
             (TRACE + 'only_independent_settled_polls_can_be_compared',)),
    Mutation('ignore_close_uncertainty', 'exit_close_shadow.py', ' - model.close_error_mm', '',
             (TRACE + 'independent_verdicts_and_deadlines',)),
    Mutation('lose_shutdown_record', 'garage_runtime.py',
             "self._shadow('end', reason='shutdown')", "pass",
             (TRACE + 'runtime_baseline_has_identical_commands_and_polls[restart]',)),
)

if __name__ == '__main__':
    raise SystemExit(main(MUTATIONS))
