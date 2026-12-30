"""Run retired exit-lock mutations only against isolated copies."""
from mutation_check_door_sweep import Mutation, main

TEST = "tests/test_garage_exit_retirement.py::test_"
INVALID = (TEST + "invalid_or_retired_lock_never_becomes_ordinary",)
BLOCK = TEST + "disabled_lock_blocks_all_start_paths"
MODE = 'binding.get("exit_clearance_mode", "legacy") != "legacy"'
PENDING = 'binding.get("exit_verification_pending", False) is not False'

MUTATIONS = (
    Mutation("sweep_treated_as_ordinary", "garage_config.py", MODE,
             'binding.get("exit_clearance_mode", "legacy") not in ("legacy", "sweep")', INVALID),
    Mutation("ignore_verification_pending", "garage_config.py", PENDING, "False", INVALID),
    Mutation("disabled_skips_lock", "garage_runtime.py", " or requires_exit_reconfirmation(binding))",
             ")", (BLOCK + "[vacuum]",)),
    Mutation("ignore_malformed_retired_fields", "garage_config.py", MODE,
             'binding.get("exit_clearance_mode") == "sweep"', INVALID,
             also=((PENDING, 'binding.get("exit_verification_pending") is True'),)),
    Mutation("start_after_failed_setup", "vacuum.py",
             "raise GarageControlError(error or 'session_recovery_required')",
             "return await dispatch()", (BLOCK + "[vacuum]",)),
    Mutation("routine_after_failed_setup", "button.py",
             "if error:\n                raise GarageControlError(error)",
             "if error:\n                return await self._coordinator.execute_routines(self._routine_id)",
             (BLOCK + "[routine]",)),
    Mutation("stage_after_failed_setup", "vacuum.py",
             "raise GarageControlError(getattr(self.coordinator, 'garage_setup_error', None) or 'garage_not_configured')\n            effective = dict(stage)",
             "return await super(RoborockVacuum, self).send(stage['command'], None)\n            effective = dict(stage)",
             (BLOCK + "[stage]",)),
    Mutation("display_save_unlocks_binding", "config_flow.py", "bindings = previous",
             "bindings = previous\n        if binding is None:\n            result[CONF_GARAGE_BINDINGS] = {k: without_retired_exit_fields(v) for k, v in previous.items()}",
             (TEST + "non_target_saves_leave_lock_in_place",)),
    Mutation("sibling_save_unlocks_binding", "config_flow.py",
             "bindings = {**previous, self._garage_duid: binding}",
             "bindings = {**{k: without_retired_exit_fields(v) for k, v in previous.items()}, self._garage_duid: binding}",
             (TEST + "non_target_saves_leave_lock_in_place",)),
    Mutation("skip_reconfirmation", "config_flow.py",
             'user_input.get("confirm_exit_mode") is not True or ', "",
             (TEST + "no_implicit_confirmation",)),
    Mutation("missing_ordinary_exit_distance", "garage_config.py",
             'if result.get("controlled_exit_enabled"):',
             'if result.get("controlled_exit_enabled") and "controlled_exit_distance_mm" in result:',
             (TEST + "confirmation_requires_valid_ordinary_parameters",)),
    Mutation("discard_lock_while_moving", "garage_binding_guard.py",
             "if device.duid in affected and not _parked(device):", "if False:",
             (TEST + "lock_release_rechecks_safety_and_concurrency[dock]",)),
    Mutation("failed_reload_restores_control", "__init__.py",
             "if binding_changed and success is not True:\n            for coordinator in coordinators:",
             "if binding_changed and success is not True:\n            for coordinator in coordinators:\n                coordinator.garage_setup_error = None",
             (TEST + "failed_reload_keeps_old_runtime_revoked",)),
    Mutation("accept_retired_save_strategy", "services.py", "vol.Required('preview_revision'): str,",
             "vol.Required('preview_revision'): str, vol.Optional('strategy'): vol.In(['parked_20_v1']),",
             ("tests/test_garage_services.py::test_garage_services_register_on_vacuum_without_force_schema",)),
)

if __name__ == "__main__":
    raise SystemExit(main(MUTATIONS))
