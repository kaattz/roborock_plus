"""Offline T47 and T50–53 regressions. Mutate only the isolated copy."""
from mutation_check_door_sweep import Mutation, main

MAP = "tests/test_map_pipeline_observation.py::test_"
CACHE = "tests/test_exit_display_cache.py::test_"
ENTITY = "tests/test_garage_entities.py::test_"
SNAPSHOT = "tests/test_runtime_diagnostic_snapshot.py::test_"
WATCH = "tests/test_clean_watch_ownership.py::test_"

MAP_DIAGNOSTICS = (
    Mutation("faster_render", "coordinator.py", "MAP_RENDER_INTERVAL = 5.0",
             "MAP_RENDER_INTERVAL = 1.0", (MAP + "render_cadence_retains_latest_without_delaying_coordinates",)),
    Mutation("render_while_closing", "coordinator.py", 'return (getattr(garage, "_closing", False) is True',
             'return (False', (MAP + "render_timer_rechecks_context[closing]",)),
    Mutation("lost_stuck_change", "coordinator.py", "tracker.is_stuck != was_stuck",
             "False", (MAP + "duplicate_only_signals_when_stuck_changes",)),
    Mutation("retain_old_metrics", "map_pipeline_stats.py", "maxlen=60", "maxlen=61",
             (MAP + "statistics_roll_over_and_never_retain_payloads",)),
    Mutation("decode_without_debug", "v1_diagnostics.py", "if logger.isEnabledFor(logging.DEBUG):",
             "if True:", ("tests/test_v1_diagnostics.py::test_debug_disabled_forwards_binary_frame_without_description",)),
    Mutation("unsafe_options", "diagnostics.py", '"options": _options(config_entry.options, aliases)',
             '"options": config_entry.options', ("tests/test_entry_diagnostics.py::test_diagnostics_only_export_safe_cached_values",)),
)

ENTITY_AND_OPTIONS = (
    Mutation("stale_setup_snapshot", "garage_entities.py", "if self._setup_error:", "if False:",
             (ENTITY + "reload_failure_never_reads_stale_snapshot",)),
    Mutation("getter_refresh", "garage_entities.py", 'return getattr(self._runtime, "diagnostic_snapshot", None) or None',
             'self._runtime.controller.refresh()\n        return self._runtime.diagnostic_snapshot',
             (ENTITY + "binary_keeps_blueprint_and_evidence_fields_but_phase_has_all_details",)),
    Mutation("wrong_operation_id", "garage_runtime.py", "'operation_id': getattr(state, 'operation_id', None)",
             "'operation_id': getattr(c, 'operation_id', None)", (SNAPSHOT + "snapshot_uses_observation_identity_not_controller",)),
    Mutation("stale_close_permission", "garage_runtime.py", "'close_allowed': self.diagnostic_close_allowed()",
             "'close_allowed': True", (SNAPSHOT + "permission_event_refreshes_one_snapshot",)),
    Mutation("ignore_map_frame", "exit_permission.py", "if frame is raw and previous == key:",
             "if previous == key:", (CACHE + "display_cache_reuses_work_but_never_returns_shared_targets",)),
    Mutation("expire_late", "exit_permission.py", "if rt.clock() >= self.armed_until:",
             "if rt.clock() > self.armed_until:", (CACHE + "read_only_does_not_revoke_or_reuse_expired_authorization",)),
    Mutation("double_shutdown", "__init__.py", "if pending is None:\n            pending = asyncio.gather(",
             "if True:\n            pending = asyncio.gather(",
             ("tests/test_platform_resilience.py::test_ha_stop_and_unload_share_the_same_shutdown",)),
    Mutation("missing_stop", "config_flow.py", 'and not features & CoverEntityFeature.STOP:',
             'and False:', ("tests/test_options_ui.py::test_stop_is_required_only_for_enabled_after_exit",)),
    Mutation("leaked_watch", "clean_command_watch.py", "        task.cancel()", "        pass",
             (WATCH + "watch_replacement_is_per_device_and_stale_cleanup_is_harmless",)),
    Mutation("cross_device_cancel", "clean_command_watch.py", "watchers.pop(coordinator.duid, None)",
             "watchers.pop('a' if coordinator.duid == 'b' else 'b', None)",
             (WATCH + "watch_replacement_is_per_device_and_stale_cleanup_is_harmless",)),
    Mutation("ignore_garage_monitor", "clean_command_watch.py", "runtime.monitors_clean_start(command)", "False",
             (WATCH + "real_garage_dispatch_takes_over_start_watch[vacuum]",)),
    Mutation("binding_suppresses_warnings", "clean_command_watch.py", "runtime.monitors_clean_start(command)", "True",
             (WATCH + "unowned_command_still_warns_and_unload_cleans_up",)),
)

MUTATIONS = MAP_DIAGNOSTICS + ENTITY_AND_OPTIONS

if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS))
