"""Remove independent mode, route, handoff and permission checks in the replay copy."""
from mutation_check_door_sweep import Mutation, main

RUNTIME = 'garage_runtime.py'
PERMIT = 'exit_permission.py'


def fault(name, module, before, after, case):
    return Mutation(name, module, before, after, ('tests/test_exit_takeover.py::test_' + case,))


MUTATIONS = (
    Mutation('cabinet_tangency', 'door_sweep.py', '> self.outside_clearance_mm + EPSILON_MM',
             '>= self.outside_clearance_mm',
             ('tests/test_cabinet_sweep_exit.py::test_whole_body_must_pass_outer_edge',)),
    Mutation('cabinet_unexpanded_distance', RUNTIME, 'sweep.distance_mm(*position) - sweep.radius_mm',
             'sweep.distance_mm(*position)',
             ('tests/test_cabinet_sweep_exit.py::test_reviewed_heading_and_expanded_edge_replace_rectangle',)),
    Mutation('cabinet_buffer_lost', 'exit_sweep.py', 'sweep.outside_clearance_mm + buffer_mm',
             'sweep.outside_clearance_mm',
             ('tests/test_cabinet_sweep_exit.py::test_reviewed_heading_and_expanded_edge_replace_rectangle',)),
    fault('stale_preview', PERMIT, 'if revision != result.revision:', 'if False:',
          'stale_revision_alone_rejects_commit'),
    fault('allow_external_conflict', PERMIT, 'if evidence.external_clear is not True:', 'if False:',
          'options_recheck[conflict]'),
    fault('skip_supervision', PERMIT, 'if self.completed != result.identity:', 'if False:',
          'options_recheck[premature]'),
    fault('ignore_active_owner', PERMIT, 'and not c.task_in_progress and not c.task_running()',
          'and not c.task_running()', 'options_recheck[active]'),
    fault('ignore_expiry', PERMIT, 'if rt.clock() >= self.armed_until:', 'if False:',
          'arm_deadline_blocks_before_dispatch'),
    fault('ignore_recent_map', PERMIT, 'token in self.frames or any(', 'any(', 'supervised_trip[replay]'),
    fault('repeat_map_header', PERMIT, 'or any(token == frame_id(frame) for frame in (previous, current))',
          '', 'supervised_trip[cached]'),
    fault('skip_departure_center', RUNTIME, 'if departure and before is None and math.dist(',
          'if False and math.dist(', 'supervised_trip[origin]'),
    fault('skip_travel', RUNTIME, 'if driving:', 'if True:', 'supervised_trip[no_start]'),
    fault('ignore_actual_stop', RUNTIME, "if arrival.verdict != 'pass':", 'if False:',
          'supervised_trip[short]'),
    fault('inside_counts_as_outside', RUNTIME, 'sweep.local_mm(*position)[1] > sweep.radius_mm + uncertainty',
          'True', 'parked_idle_does_not_mean_departed'),
    fault('return_counts_as_clean', RUNTIME,
          'and (not self._exit.supervised or self.controller.robot_state() in ACTIVE_CLEANING_STATES)',
          '', 'supervision_not_proven_by_return_status'),
    fault('unsafe_return', RUNTIME, "if result.plan.sweep.hits(*snapshot['position'], uncertainty_mm=result.evidence.bounds.travel_mm):",
          'if False:', 'return_uses_fixed_review[intersect]'),
    fault('ignore_return_age', RUNTIME, "or not 0 <= self.clock() - snapshot['started'] <= result.evidence.max_age_s",
          '', 'return_uses_fixed_review[age]'),
    fault('supervised_close', RUNTIME, 'return not self._exit.supervised and (not self._exit.active or',
          'return True or (not self._exit.active or', 'supervision_excludes_final_close'),
    fault('sibling_reload_race', PERMIT, 'return self.key[0] in getattr(', 'return self.key in getattr(',
          'entry_reload_freezes_sibling_and_failed_handoff'),
    fault('mix_dock_and_map', RUNTIME,
          'or sample.content_id != frame_id(self.coordinator.properties_api.map_content.raw_api_response)',
          '', 'fixed_dock_requires_current_raw_pair[different_frame]'),
    fault('return_to_original_floor_revives_permission', RUNTIME, "or reference.get('map_flag') != map_flag",
          '', 'no_spontaneous_reauthorization_after_live_floor_change'),
)


if __name__ == '__main__':
    raise SystemExit(main(MUTATIONS))
