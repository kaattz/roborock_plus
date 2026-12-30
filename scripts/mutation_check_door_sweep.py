"""Check door-sweep safety mutations against real code in one disposable copy.

Run with the cached HA environment; this script also selects it automatically:
    .analysis/venvha314/Scripts/python.exe scripts/mutation_check_door_sweep.py

V1 cannot prove a post-pause source position. The accepted design assumes a new
post-pause map response contains the stopped position. Mutations enforce that
new request and its own native coordinates; cached positions cannot replace it.
Controller mutations also cover the existing test-owned boundary.
Tangency removes both inclusive comparison and its
floating-point allowance: changing <= to < alone still protects physical contact
because EPSILON_MM extends the comparison beyond the physical radius.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET


REPO = Path(__file__).resolve().parents[1]
COMPONENT = Path('custom_components/roborock_plus')
PYTHON = REPO / '.analysis/venvha314/Scripts/python.exe'
# Includes a cold HA import and the full baseline collection. A timeout is
# always a runner error, never evidence that a mutant was caught.
TIMEOUT_SECONDS = 300
GATE = 'tests/test_garage_door_sweep_gate.py'
GEOMETRY = 'tests/test_door_sweep_geometry.py'
SERVICES = 'tests/test_door_sweep_services.py'
POST_PAUSE = 'tests/test_garage_post_pause_map.py'
CANDIDATE = 'tests/test_door_sweep_candidate.py'
OBSERVATION = 'tests/test_garage_observation_revocation.py'
STORE = 'tests/test_door_sweep_store.py'
ANCHOR = 'tests/test_garage_parked_anchor.py'
GEOMETRY_ANCHOR = 'tests/test_door_sweep_parked_anchor.py'
IDENTITY = 'tests/test_door_sweep_identity.py'
JUST_CLEAR = (
    'tests/test_garage_dock_reference_return.py'
    '::test_return_counts_configured_margin_once[50-226-True-automatic]'
)


@dataclass(frozen=True)
class Mutation:
    name: str
    module: str
    before: str
    after: str
    tests: tuple[str, ...]
    also: tuple[tuple[str, str], ...] = ()


# The public HA replay loads the fixture when the isolated copy has no
# household automations directory. Mutate exactly that fixture.
UNLOCK = 'tests/fixtures/garage_automations/vacuum_garage_door_auto_unlock.yaml'
CYCLE = 'tests/test_garage_auto_unlock.py::test_unlock_is_bound_to_one_closed_cycle'
COMMAND = 'tests/test_garage_commands.py::test_'
CABINET = 'tests/test_cabinet_sweep_exit.py::test_'
SUPPORT_FILES = (UNLOCK,)

MUTATIONS = (
    Mutation('allow_duplicate_wall_window', 'door_sweep_map_reference.py',
             'raise ValueError("wall_pattern_ambiguous")', 'pass',
             ('tests/test_door_sweep_map_reference.py::test_invalid_fixed_wall_window',)),
    Mutation('cabinet_tangency', 'door_sweep.py', '> self.outside_clearance_mm + EPSILON_MM',
             '>= self.outside_clearance_mm', (CABINET + 'whole_body_must_pass_outer_edge',)),
    Mutation('cabinet_unexpanded_distance', 'garage_geometry.py',
             'sweep.distance_mm(robot.x, robot.y) - sweep.radius_mm', 'sweep.distance_mm(robot.x, robot.y)',
             (CABINET + 'reviewed_heading_and_expanded_edge_replace_rectangle',)),
    Mutation('cabinet_buffer_lost', 'door_sweep.py', 'sweep.outside_clearance_mm + buffer_mm',
             'sweep.outside_clearance_mm', (CABINET + 'reviewed_heading_and_expanded_edge_replace_rectangle',)),
    Mutation('unlock_from_cover_echo', UNLOCK,
             '  id: closed\n  entity_id: binary_sensor.vacuum_garage_door_close_state',
             '  id: closed\n  entity_id: cover.vacuum_garage_door', (CYCLE + '[normal-close]',)),
    Mutation('unlock_without_settle', UNLOCK, 'seconds: 10', 'seconds: 0', (CYCLE + '[normal-close]',)),
    Mutation('unlock_after_dropout', UNLOCK, "  from: 'on'\n", '', (CYCLE + '[contact-reconnect]',)),
    Mutation('unlock_unknown', UNLOCK, "    state: 'off'", "    state: ['off', 'unknown']",
             (CYCLE + '[contact-still-lost]',), also=(
                 ('== trigger.to_state.last_changed }}', '== trigger.to_state.last_changed or true }}'),)),
    Mutation('unlock_changed_cycle', UNLOCK, '== trigger.to_state.last_changed }}',
             '== trigger.to_state.last_changed or true }}', (CYCLE + '[contact-reconnect]',)),
    Mutation('unlock_no_alert', UNLOCK, 'script.alert_notify', 'script.no_notification',
             (CYCLE + '[contact-reconnect]',)),
    Mutation('spot_bypasses_guard', 'vacuum.py', 'await self.send(RoborockCommand.APP_SPOT)',
             'await super().send(RoborockCommand.APP_SPOT)',
             (COMMAND + 'entity_movement_cannot_bypass_missing_garage_owner',)),
    Mutation('goto_bypasses_guard', 'vacuum.py', 'await self.send(RoborockCommand.APP_GOTO_TARGET, [x, y])',
             'await super().send(RoborockCommand.APP_GOTO_TARGET, [x, y])',
             (COMMAND + 'entity_movement_cannot_bypass_missing_garage_owner',)),
    Mutation('spot_not_guarded', 'garage_commands.py', '    "app_spot",', '',
             (COMMAND + 'clean_commands_are_guarded',)),
    Mutation('charge_replaces_resume', 'resume_logic.py', 'APP_RESUME_COMMAND = "app_resume"',
             'APP_RESUME_COMMAND = "app_charge"',
             ('tests/test_resume_logic.py::test_resume_transport_command_keeps_the_original_task',)),
    Mutation('user_stop_leaves_pending_movement', 'garage_runtime.py',
             "if name in ('app_stop', 'app_pause'):", "if name == 'app_pause':",
             ('tests/test_garage_charge_command.py::test_stop_revokes_manual_close_even_after_dock_was_seen',)),
    Mutation('ignore_household_permission', 'garage_runtime.py',
             "entity_id = self.binding.get('close_permission_entity')",
             "entity_id = None", ('tests/test_garage_runtime_behaviour.py::test_the_permission_blocks_closing',)),
    Mutation(
        'legacy_confirmation_invents_snapshot_evidence', 'door_sweep_context.py',
        "    snapshot_id = confirmation.get('image_snapshot_id')\n",
        "    snapshot_id = confirmation.get('image_snapshot_id') or 'a' * 64\n",
        (ANCHOR + '::test_legacy_v2_confirmation_without_bound_image_never_opens',),
    ),
    Mutation(
        'unconfirmed_alignment_accepted', 'door_sweep_candidate.py',
        "    if alignment_confirmed is not True:\n",
        "    if False:\n",
        (CANDIDATE + '::test_unconfirmed_alignment_cannot_produce_preview',),
    ),
    Mutation(
        'parked_candidate_substitutes_charger', 'door_sweep_candidate.py',
        "            point = getattr(data, 'vacuum_position', None)\n",
        "            point = getattr(data, 'charger', None)\n",
        (CANDIDATE + '::test_new_raw_position_not_charger_is_returned',
         CANDIDATE + '::test_invalid_raw_position_never_falls_back_to_charger'),
    ),
    Mutation(
        'parked_candidate_accepts_expiration', 'door_sweep_candidate.py',
        "        if not 0 <= self.clock() - record['created'] < 300:\n",
        '        if False:\n',
        (CANDIDATE + '::test_candidate_expiration_uses_server_clock',),
    ),
    Mutation(
        'parked_candidate_accepts_unseen_id', 'door_sweep_candidate.py',
        "        if record is None or record['candidate']['id'] != candidate_id:\n",
        '        if record is None:\n',
        (CANDIDATE + '::test_confirm_rejects_changed_or_unseen_candidate[wrong_token]',
         CANDIDATE + '::test_unseen_candidate_cannot_be_used_to_start_a_preview'),
    ),
    Mutation(
        'parked_candidate_revives_after_departure', 'door_sweep_candidate.py',
        "        if state not in DOCKED or (self.map_flag is not None and map_flag != self.map_flag):\n",
        '        if False:\n',
        (CANDIDATE + '::test_context_changes_during_read_revoke_candidate[depart_return]',
         CANDIDATE + '::test_confirm_rejects_changed_or_unseen_candidate[depart_return]'),
    ),
    Mutation(
        'store_skips_validate_callback_before_write', 'door_sweep_store.py',
        '            if validate is not None:\n                validate()\n',
        '            pass\n',
        (STORE + '::test_validate_callback_failure_blocks_write',),
    ),
    Mutation(
        'store_accepts_mismatched_return_wall_reference', 'door_sweep_store.py',
        "            if return_wall_reference is not None and (\n"
        "                    type(return_wall_reference) is not dict\n"
        "                    or type(return_wall_reference.get('format')) is not int\n"
        "                    or return_wall_reference.get('format') != 2\n"
        "                    or return_wall_reference.get('revision') != revision\n"
        "                    or return_wall_reference.get('map_reference') != map_reference\n"
        "                    or return_wall_reference.get('reviewed_dock') != reviewed_dock):\n"
        "                raise ValueError('map_reference_invalid')\n",
        '            pass\n',
        (STORE + '::test_mismatched_return_wall_reference_is_rejected',),
    ),
    Mutation(
        'physical_revision_ignores_cover_entity', 'door_sweep_context.py',
        "        'cover_entity_id': cover_entity_id,\n",
        '',
        (IDENTITY + '::test_reloaded_runtime_cannot_open_another_door_using_old_confirmation',
         IDENTITY + '::test_physical_door_or_geometry_change_invalidates_confirmation'),
    ),
    Mutation(
        'physical_revision_ignores_parameters', 'door_sweep_context.py',
        "        'parameters': _canonical_numbers(parameters),\n",
        '',
        (IDENTITY + '::test_physical_door_or_geometry_change_invalidates_confirmation',),
    ),
    Mutation(
        'safety_margin_moves_door_plane', 'door_sweep.py',
        "dock_to_door_mm=parameters['parked_body_to_door_gap_mm'] + parameters['robot_diameter_mm'] / 2,",
        "dock_to_door_mm=parameters['parked_body_to_door_gap_mm'] + parameters['robot_diameter_mm'] / 2 + parameters['safety_margin_mm'],",
        (GEOMETRY_ANCHOR + '::test_margin_never_moves_the_door',),
    ),
    Mutation(
        'current_position_replaces_fixed_parked_anchor', 'garage_geometry.py',
        '\n'
        '        sweep = self._confirmed_return_sweep(confirmation)\n',
        '\n'
        '        from .door_sweep import build_parked_door_sweep\n'
        "        sweep = build_parked_door_sweep(self.binding, snapshot['position'], confirmation['placement'])\n",
        (ANCHOR + '::test_return_collision_uses_reviewed_center_not_charger',),
    ),
    Mutation(
        'legacy_record_authorizes_new_geometry', 'door_sweep_context.py',
        "\n    if type(confirmation.get('geometry_schema')) is not int or confirmation['geometry_schema'] != 2:\n",
        '\n    if False:\n',
        (ANCHOR + '::test_old_or_unknown_geometry_record_never_authorizes_return',
         ANCHOR + '::test_old_record_is_not_shown_as_confirmed_in_zones'),
        also=((
            "\n            if type(confirmation.get('geometry_schema')) is not int or confirmation['geometry_schema'] != 2:\n",
            '\n            if False:\n',
        ),),
    ),
    Mutation(
        'live_status_push_does_not_revoke_return', 'coordinator.py',
        '            runtime.observe_live_status(state, map_flag, from_push=from_push)\n',
        '            pass\n',
        (OBSERVATION + '::test_real_push_motion_revokes_before_open',),
    ),
    Mutation(
        'map_change_back_revives_return', 'garage_door.py',
        '        if (map_flag != self._pause_map\n',
        '        if (False\n',
        (OBSERVATION + '::test_map_aba_permanently_revokes_owned_or_pending_pause',),
    ),
    Mutation(
        'deleted_binding_field_uses_runtime_value', 'garage_geometry.py',
        '        normalized = validate_binding(configured)\n',
        '        normalized = validate_binding({**self.binding, **configured})\n',
        (OBSERVATION + '::test_missing_binding_field_cannot_reuse_old_runtime_value',),
    ),
    Mutation(
        'options_reload_does_not_revoke_return', '__init__.py',
        '            runtime.shutdown()\n',
        '            pass\n',
        (OBSERVATION + '::test_options_aba_revokes_before_awaiting_reload',),
    ),
    Mutation(
        'skip_active_return_status_recheck', 'garage_return_flow.py',
        '    if self.read_return_status is not None:\n'
        '        await self.read_return_status()\n'
        '    self.require_passage_clearance()',
        '    self.require_passage_clearance()',
        ('tests/test_garage_return_status_checks.py::test_return_checks_pause_around_three_second_map',),
    ),
    Mutation(
        'remove_position_gate', 'garage_return_flow.py',
        '        reason = self.passage_clearance()\n',
        '        reason = None\n',
        (GATE + '::test_unsafe_or_unknown_position_never_moves_door',),
    ),
    Mutation(
        'missing_post_pause_snapshot_allowed', 'garage_geometry.py',
        '    if snapshot is None:\n'
        "        return 'position_unverifiable'\n",
        '    if snapshot is None:\n'
        '        return None\n',
        (GATE + '::test_current_v1_read_timestamp_is_never_a_source_timestamp',),
    ),
    Mutation(
        'reuse_cached_map_without_new_request', 'garage_geometry.py',
        '            response = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)\n'
        '            position = read_return_position(response)\n',
        '            response = trait.raw_api_response\n'
        '            position = read_return_position(response)\n',
        (POST_PAUSE + '::test_safe_response_automatically_resumes_even_when_cached_bytes_are_equal',),
    ),
    Mutation(
        'accept_ambiguous_raw_robot_position', 'door_sweep_map_reference.py',
        'if kind in positions or block_header_size != _BLOCK_HEADER.size',
        'if block_header_size != _BLOCK_HEADER.size',
        ('tests/test_door_sweep_display_return.py::test_return_verifies_positions_in_its_own_raw_frame',),
    ),
    Mutation(
        'ignore_raw_robot_image_bounds', 'door_sweep_map_reference.py',
        '            raise ValueError(_COVERAGE)\n    return image, positions',
        '            pass\n    return image, positions',
        ('tests/test_door_sweep_display_return.py::test_return_verifies_positions_in_its_own_raw_frame',),
    ),
    Mutation(
        'background_position_replaces_own_response', 'garage_geometry.py',
        "        if sweep.hits(*snapshot['position'], uncertainty_mm=snapshot['frame_padding_mm']):\n",
        '        point = self.coordinator.properties_api.map_content.map_data.vacuum_position\n'
        "        if sweep.hits(point.x, point.y, uncertainty_mm=snapshot['frame_padding_mm']):\n",
        (POST_PAUSE + '::test_inflight_background_overwrite_cannot_replace_response_position',),
    ),
    Mutation(
        'skip_post_pause_map_preparation', 'garage_return_flow.py',
        '        if self.prepare_passage_clearance is not None:\n'
        '            await self.prepare_passage_clearance()\n',
        '        if self.prepare_passage_clearance is not None:\n'
        '            pass\n',
        (POST_PAUSE + '::test_safe_response_automatically_resumes_even_when_cached_bytes_are_equal',),
    ),
    Mutation(
        'revive_pause_after_observed_motion', 'garage_door.py',
        "                or (state != 'paused' and (self._pause_seen or self._pause_owned))):\n",
        '                or False):\n',
        (POST_PAUSE + '::test_observed_motion_then_pause_cannot_revive_position_permission',),
    ),
    Mutation(
        'ignore_complete_binding_change', 'garage_geometry.py',
        "        if self.passage_bindings() != snapshot['bindings']:\n",
        '        if False:\n',
        (POST_PAUSE + '::test_complete_binding_change_revokes_permission',),
    ),
    Mutation(
        'accept_old_status_sample', 'garage_return_flow.py',
        "        if (self.robot_state() == 'paused'\n"
        '                and (self._pause_started is None or self.sample_after(\n'
        '                    self._pause_before, self._pause_started))):',
        "        if self.robot_state() == 'paused':",
        (GATE + '::test_stale_paused_response_cannot_authorize_open',),
    ),
    Mutation(
        'accept_request_started_before_pause', 'garage_door.py',
        'sent_at <= started <= sample <= self.utc()',
        'started <= sample <= self.utc()',
        (GATE + '::test_poll_started_before_pause_is_not_command_confirmation',),
    ),
    Mutation(
        'tangency_treated_as_clear', 'door_sweep.py',
        'min(part.distance(u, v) for part in self._parts) <= self.radius_mm + extra + EPSILON_MM',
        'min(part.distance(u, v) for part in self._parts) < self.radius_mm + extra',
        (GEOMETRY + '::test_lift_disc_rectangle_edges_and_corners',
         GEOMETRY + '::test_single_swing_expanded_arc_includes_tangency'),
    ),
    Mutation(
        'ignore_robot_radius', 'door_sweep.py',
        "parameters['robot_diameter_mm'] / 2 + parameters['safety_margin_mm']",
        "parameters['safety_margin_mm']",
        (GEOMETRY + '::test_robot_radius_not_diameter_or_square_diagonal',),
    ),
    Mutation(
        'held_tick_automatically_retries', 'garage_return_flow.py',
        '    if self.held_at_door or not self.is_returning():\n'
        '        return\n',
        '    if self.held_at_door:\n'
        '        await self._finish_return(resume)\n'
        '        return\n'
        '    if not self.is_returning():\n'
        '        return\n',
        (GATE + '::test_repeat_ticks_and_coordinate_change_do_not_release_hold',),
    ),
    Mutation(
        'held_close_bypass', 'garage_close_flow.py',
        "if self.held_at_door or self.manual_return_waiting() or self._closing:",
        "if self.manual_return_waiting() or self._closing:",
        (GATE + '::test_held_robot_cannot_be_closed_out_by_old_reactive_paths[close_door]',),
    ),
    Mutation(
        'manual_return_closes_on_old_dock_sample', 'garage_door.py',
        '        if self.robot_docked() and self.sample_after(previous, sent_at):\n',
        '        if self.robot_docked():\n',
        ('tests/test_garage_charge_command.py::test_manual_return_takes_over_a_held_return_until_a_new_dock_observation',),
    ),
    Mutation(
        'skip_reviewed_walls_in_post_pause_response', 'garage_geometry.py',
        '                self._require_passage_map_reference(confirmation, response, expected_added_at=map_added_at)\n',
        '                pass\n',
        ('tests/test_door_sweep_reference_flow.py::test_return_uses_walls_from_post_pause_response[automatic-response_walls]',),
    ),
    Mutation(
        'let_wall_similarity_veto_v3_return', 'return_wall_shadow.py',
        'if v3 and isinstance(err, _WallCheckFailure) and str(err) in (',
        'if False and isinstance(err, _WallCheckFailure) and str(err) in (',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'ignore_dock_drift_without_extended_reference', 'return_wall_shadow.py',
        'if drift > MAX_DOCK_DRIFT_MM:',
        'if False:',
        ('tests/test_return_wall_shadow.py::test_v3_without_extended_reference_checks_dock_even_when_walls_change',),
    ),
    Mutation(
        'omit_map_alignment_error_at_door', 'garage_geometry.py',
        "        if sweep.hits(*snapshot['position'], uncertainty_mm=snapshot['frame_padding_mm']):\n",
        "        if sweep.hits(*snapshot['position']):\n",
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_global_iou_check', 'return_wall_shadow.py',
        '    if global_iou < MIN_GLOBAL_IOU:\n        raise _WallCheckFailure("wall_alignment_mismatch", metrics)\n',
        '    pass\n',
        ('tests/test_return_wall_shadow.py::test_wall_hold_logs_the_actual_measurements[global]',),
    ),
    Mutation(
        'skip_quadrant_iou_check', 'return_wall_shadow.py',
        '    if min_quadrant_iou < MIN_QUADRANT_IOU:\n        raise _WallCheckFailure("quadrant_wall_mismatch", metrics)\n',
        '    pass\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_dock_coarse_guard', 'return_wall_shadow.py',
        '    if dock_drift > MAX_DOCK_DRIFT_MM:\n        raise _WallCheckFailure("dock_drift_too_large", metrics)\n',
        '    pass\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_local_wall_digest_check', 'return_wall_shadow.py',
        '    if _mask_digest(_door_subset_mask(base_walls, door_bounds), door_bounds) != walls_ref["digest"]:\n        raise ValueError("local_wall_baseline_invalid")\n',
        '    pass\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_multiwall_when_local_digest_matches', 'return_wall_shadow.py',
        '        check = verify_return_walls(raw, confirmation["return_wall_reference"], confirmation)\n',
        '        if strict_result == "matched":\n            return 0.0\n        check = verify_return_walls(raw, confirmation["return_wall_reference"], confirmation)\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_approach_path_protection', 'return_wall_shadow.py',
        '    if d_now > d_prev and d_proj >= d_now:\n        return base_uncertainty_mm\n    return base_uncertainty_mm + APPROACH_EXTRA_UNCERTAINTY_MM\n',
        '    return base_uncertainty_mm\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'skip_path_robot_gap_check', 'return_wall_shadow.py',
        '    if hypot(rx - last_x, ry - last_y) > MAX_PATH_ROBOT_GAP_MM:\n        raise ValueError("path_robot_gap_too_large")\n',
        '    pass\n',
        ('tests/test_return_wall_shadow.py::test_boundary_uses_reviewed_walls_and_path_on_both_return_entries',),
    ),
    Mutation(
        'double_count_configured_margin', 'door_sweep.py',
        "parameters['robot_diameter_mm'] / 2 + parameters['safety_margin_mm']",
        "parameters['robot_diameter_mm'] / 2 + 2 * parameters['safety_margin_mm']",
        (JUST_CLEAR,),
    ),
    Mutation(
        'move_reviewed_door_to_saved_charger', 'door_sweep_context.py',
        "    sweep = build_parked_door_sweep(binding, parked, placement)\n",
        "    sweep = build_parked_door_sweep(binding, confirmation['reviewed_dock'], placement)\n",
        ('tests/test_garage_parked_anchor.py::test_return_collision_uses_reviewed_center_not_charger',),
    ),
    Mutation(
        'let_cached_walls_block_a_valid_return', 'garage_geometry.py',
        '    except GarageControlError as err:\n'
        "        snapshot['cached_map_mismatch_logged'] = True\n"
        "        _LOGGER.warning('Ignoring cached return map for %s: %s', self.coordinator.duid, err.reason)\n",
        '    except GarageControlError:\n'
        '        raise\n',
        ('tests/test_door_sweep_reference_flow.py::test_return_uses_walls_from_post_pause_response[automatic-opening_cache]',),
    ),
    Mutation(
        'ignore_map_save_change_during_passage', 'door_sweep_context.py',
        'expected_added_at is not None and observed_added_at != expected_added_at',
        'False',
        ('tests/test_garage_dock_reference_return.py::test_return_rejects_older_map_or_a_save_during_passage',),
    ),
    Mutation(
        'saved_wall_reference_not_bound_to_revision', 'door_sweep_context.py',
        "        inputs['map_reference'] = map_reference\n",
        '        pass\n',
        ('tests/test_door_sweep_reference_flow.py::test_changing_saved_reference_breaks_confirmation_revision',),
    ),
    Mutation(
        'held_open_bypass', 'garage_door.py',
        "        if self.held_at_door and not continuing_return:\n"
        "            raise GarageControlError('return_continue_required')\n",
        '',
        (GATE + '::test_ordinary_open_cannot_spend_a_held_return_permission',),
    ),
    Mutation(
        'stale_docked_status_bypass', 'garage_door.py',
        "        return (self._dock_revoked_at is None\n"
        "                and getattr(self.robot, 'fresh', False) is True\n"
        "                and getattr(self.robot, 'docked', False) is True)",
        "        return getattr(self.robot, 'docked', False) is True",
        (GATE + '::test_stale_charging_status_cannot_bypass_opening_gate',),
    ),
    Mutation(
        'departure_push_keeps_old_docked_exemption', 'garage_door.py',
        '        return (self._dock_revoked_at is None\n',
        '        return (True\n',
        (OBSERVATION + '::test_departure_push_revokes_old_docked_open_exemption',),
    ),
    Mutation(
        'late_old_poll_restores_docked_exemption', 'garage_door.py',
        '                and self.sample_after(None, self._dock_revoked_at)):\n',
        '                and True):\n',
        (OBSERVATION + '::test_only_post_departure_poll_can_restore_docked_exemption',),
    ),
    Mutation(
        'accept_stale_preview_revision', 'door_sweep_context.py',
        "if preview.get('preview_revision') != revision or preview.get('image_entity_id') != image_entity_id:",
        "if preview.get('image_entity_id') != image_entity_id:",
        (SERVICES + '::test_confirmation_cannot_accept_wrong_preview_or_image',),
    ),
    Mutation(
        'failed_pause_still_opens_door', 'garage_return_flow.py',
        '        if not confirmed:\n'
        "            self.hold_at_door('pause_not_observed')\n",
        '        if not confirmed:\n'
        "            await self.move_door('open')\n"
        "            self.hold_at_door('pause_not_observed')\n",
        (GATE + '::test_explicit_charge_failed_pause_never_moves_the_door',),
    ),
    Mutation(
        'unknown_geometry_treated_as_clear', 'garage_return_flow.py',
        '        reason = self.passage_clearance()\n',
        '        reason = self.passage_clearance()\n'
        "        if reason == 'geometry_unconfirmed':\n"
        '            reason = None\n',
        (GATE + '::test_unsafe_or_unknown_position_never_moves_door[geometry_unconfirmed]',),
    ),
    Mutation(
        'departure_ignores_hold_open_mode', 'garage_close_flow.py',
        "if (self.binding.get('task_door_mode') == 'hold_open' or self.held_at_door",
        "if (self.held_at_door",
        ('tests/test_garage_departure_map.py::test_hold_open_mode_never_closes_after_departure',),
        also=(("or self.binding.get('task_door_mode') == 'hold_open'", "or False"),),
    ),
    Mutation(
        'departure_ignores_1500mm_distance', 'garage_close_flow.py',
        "return moving or distance >= DEPARTURE_CLOSE_MIN_DISTANCE_MM",
        "return True",
        ('tests/test_garage_departure_map.py::test_distance_below_1500mm_never_closes_and_resets_timer',),
    ),
    Mutation(
        'departure_ignores_15s_settle', 'garage_close.py',
        "and start - self.first_end >= duration",
        "and True",
        ('tests/test_garage_departure_map.py::test_departure_closes_without_pausing_after_15s_at_1500mm',),
    ),
    Mutation(
        'departure_ignores_distinct_map_samples', 'garage_close.py',
        "or sample.content_id in self.seen",
        "or False",
        ('tests/test_garage_departure_map.py::test_stale_single_map_sample_cannot_satisfy_15s_settle',
         'tests/test_garage_close_protection.py::test_status_or_elapsed_time_never_substitutes_for_a_position[same_content]'),
        also=(('self.seen.add(sample.content_id)', 'self.seen.add(sample.request_id)'),),
    ),
    Mutation(
        'departure_close_ignores_approaching_robot', 'garage_close_flow.py',
        "if moving and (self.is_on_the_way_back()",
        "if False and (self.is_on_the_way_back()",
        ('tests/test_garage_departure_map.py::test_robot_approaching_during_close_stops_door_pauses_robot_and_holds',),
    ),
    Mutation(
        'departure_close_abort_skips_stop_door', 'garage_close_flow.py',
        '\n'
        '                    await self.stop_door()',
        '\n'
        '                    pass',
        ('tests/test_garage_departure_map.py::test_robot_approaching_during_close_stops_door_pauses_robot_and_holds',
         GATE + '::test_stop_during_departure_close_stops_door_and_holds'),
        also=(('\n'
               '                await self.stop_door()', '\n'
                                                               '                pass'),),
    ),
    Mutation(
        'departure_close_clears_task_in_progress', 'garage_close_flow.py',
        "    self.phase = 'closed_outside'\n"
        '    return True\n',
        '    self.task_in_progress = False\n'
        "    self.phase = 'closed_outside'\n"
        '    return True\n',
        ('tests/test_garage_departure_map.py::test_departure_closes_without_pausing_after_15s_at_1500mm',),
    ),
    Mutation(
        'departure_distance_ignores_floor_mismatch', 'garage_geometry.py',
        "generation = self._require_passage_map_reference(confirmation, raw)",
        "generation = None",
        ('tests/test_garage_departure_map.py::test_confirmed_door_sweep_distance_is_used_and_wrong_floor_refuses_close',),
    ),
)


def run_tests(workspace: Path, tests: tuple[str, ...]) -> tuple[str, str]:
    """Count only assertion failures; imports, collection and timeouts are errors."""
    report = workspace / 'result.xml'
    report.unlink(missing_ok=True)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
               PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    # No source bytecode is copied and -B prevents it being regenerated. This
    # avoids timestamp/size cache hits between same-length mutations in one second.
    try:
        result = subprocess.run(
            [str(PYTHON), '-B', '-m', 'pytest', *tests, '-q', '--tb=short',
             '-p', 'no:cacheprovider', f'--junitxml={report}'],
            cwd=workspace, env=env, capture_output=True, encoding='utf-8',
            errors='replace', timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return 'ERROR', f'timed out after {TIMEOUT_SECONDS}s (not counted as caught)'
    output = result.stdout + result.stderr
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError) as err:
        return 'ERROR', f'no valid test report: {err}\n{output}'
    cases = list(root.iter('testcase'))
    if not cases or list(root.iter('error')) or list(root.iter('skipped')):
        return 'ERROR', f'collection/setup error, skipped or no tests\n{output}'
    failures = list(root.iter('failure'))
    if result.returncode == 0 and not failures:
        return 'PASS', f'{len(cases)} passed'
    assertions = [failure for failure in failures if (
        'AssertionError' in (failure.get('message', '') + (failure.text or ''))
        or 'Failed: DID NOT RAISE' in (failure.get('message', '') + (failure.text or ''))
        or failure.get('message', '').startswith('assert ')
    )]
    if result.returncode == 1 and failures and len(assertions) == len(failures):
        names = [case.get('name', '') for case in cases if case.find('failure') is not None]
        return 'ASSERTION', ', '.join(names)
    return 'ERROR', f'unexpected test exception or runner exit {result.returncode}\n{output}'


def main(mutations=MUTATIONS, *, support_files: tuple[str, ...] = ()) -> int:
    if not PYTHON.is_file():
        print(f'ERROR: cached HA interpreter missing: {PYTHON}', flush=True)
        return 1
    started = time.monotonic()
    failed = []
    with tempfile.TemporaryDirectory(prefix='roborock-door-sweep-') as directory:
        workspace = Path(directory)
        ignored = shutil.ignore_patterns('__pycache__', '*.pyc', '.pytest_cache')
        # Prepare once and reuse this copy for the baseline and every mutation.
        shutil.copytree(REPO / COMPONENT, workspace / COMPONENT, ignore=ignored)
        shutil.copytree(REPO / 'tests', workspace / 'tests', ignore=ignored)
        # Some garage tests also load a blueprint or helper by its repository path.
        # Keep that path inside the scratch copy, including for non-Python mutants.
        for relative in support_files:
            target = (workspace / relative).resolve()
            if not target.is_relative_to(workspace.resolve()):
                raise ValueError(f'Invalid mutation support path: {relative}')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / relative, target)
        files = {m.module: (workspace if m.module in support_files else workspace / COMPONENT) / m.module
                 for m in mutations}
        originals = {name: path.read_text(encoding='utf-8') for name, path in files.items()}
        targets = tuple(dict.fromkeys(test for m in mutations for test in m.tests))
        # Remove individual parameter selectors when the whole parametrized
        # function is already selected, so the baseline has no duplicate cases.
        targets = tuple(test for test in targets if '[' not in test or test.split('[')[0] not in targets)
        status, detail = run_tests(workspace, targets)
        if status != 'PASS':
            print(f'BASELINE FAILED: {detail}', flush=True)
            return 1
        print(f'BASELINE PASS: {detail}', flush=True)
        for mutation in mutations:
            source = originals[mutation.module]
            path = files[mutation.module]
            replacements = ((mutation.before, mutation.after), *mutation.also)
            if any(source.count(before) != 1 for before, _ in replacements):
                failed.append(mutation.name)
                print(f'ERROR {mutation.name}: expected one mutation anchor', flush=True)
                continue
            changed = source
            for before, after in replacements:
                changed = changed.replace(before, after, 1)
            try:
                if path.suffix == '.py':
                    compile(changed, str(path), 'exec')
                path.write_text(changed, encoding='utf-8')
                status, detail = run_tests(workspace, mutation.tests)
            except (SyntaxError, OSError) as err:
                status, detail = 'ERROR', str(err)
            finally:
                path.write_text(source, encoding='utf-8')
            if status == 'ASSERTION':
                print(f'CAUGHT {mutation.name}: {detail}', flush=True)
            else:
                failed.append(mutation.name)
                label = 'SURVIVED' if status == 'PASS' else 'ERROR'
                print(f'{label} {mutation.name}: {detail}', flush=True)
    caught = len(mutations) - len(failed)
    print(f'{caught}/{len(mutations)} caught; {time.monotonic() - started:.1f}s', flush=True)
    return int(bool(failed))


if __name__ == '__main__':
    raise SystemExit(main(support_files=SUPPORT_FILES))
