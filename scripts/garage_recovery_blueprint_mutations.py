"""Retry safety checks run by mutation_check_garage_recovery in a temporary copy."""

from mutation_check_door_sweep import Mutation


BLUEPRINT = "blueprints/扫地机分区定时清扫.yaml"
BLUEPRINT_FILES = (BLUEPRINT,)
LOCK = "tests/test_blueprint_garage_lock.py::test_"
NATIVE = "tests/ha_native_cleaning_retry.py::test_garage_lock_checkpoints"
BLUEPRINT_MUTATIONS = (
    Mutation(
        "M28_lock_before_clean_ignored", BLUEPRINT,
        "        - *stop_if_locked\n        - action: vacuum.clean_area",
        "        - action: vacuum.clean_area",
        (NATIVE + "[before_clean]",),
    ),
    Mutation(
        "M29_lock_still_sets_intensity", BLUEPRINT,
        "- &stop_if_locked\n", "- action: select.select_option\n"
        "  target:\n    entity_id: '{{ mop_intensity_entity }}'\n"
        "  data:\n    option: '{{ mop_intensity }}'\n- &stop_if_locked\n",
        (NATIVE + "[initial]",),
    ),
    Mutation(
        "M30_retry_ignores_lock", BLUEPRINT,
        "- wait_template: *garage_locked", "- wait_template: '{{ false }}'",
        (LOCK + "lock_stops_at_all_dispatch_boundaries",),
    ),
    Mutation(
        "M31_blueprint_auto_reset", BLUEPRINT,
        "  - stop: 柜门控制锁止", "  - action: roborock_plus.reset_garage_control\n  - stop: 柜门控制锁止",
        (LOCK + "no_automatic_reset",),
    ),
    Mutation(
        "M32_lock_wake_means_clean_started", BLUEPRINT,
        "{{ is_state(task_active_entity, 'on')\n"
        "                 and states(status_entity) in ['segment_cleaning', 'cleaning'] }}",
        "{{ wait.completed }}",
        (LOCK + "wakeup_does_not_prove_start",),
    ),
    Mutation(
        "M33_opening_is_lock", BLUEPRINT,
        "phase in ['held_at_door', 'blocked']\n         or",
        "phase in ['held_at_door', 'blocked', 'opening']\n         or",
        (LOCK + "wait_and_lock_agree_even_with_problem_active[opening]",),
    ),
    Mutation(
        "M34_blank_lock_notification", BLUEPRINT,
        "{{ notify_script | default('', true) | trim != '' }}\n    then:\n"
        "    - action: '{{ notify_script }}'\n      continue_on_error: true\n"
        "      data:\n        level: warning\n        title: '{{ area_label }}：柜门控制锁止，已停止重试'",
        "{{ true }}\n    then:\n"
        "    - action: '{{ notify_script }}'\n      continue_on_error: true\n"
        "      data:\n        level: warning\n        title: '{{ area_label }}：柜门控制锁止，已停止重试'",
        ("tests/test_blueprint_door_and_notify.py::test_every_notification_is_optional_and_best_effort",),
    ),
    Mutation(
        "M36_sibling_lock", BLUEPRINT,
        "garage_phase_entity: >-\n    {% set found = expand(device_entities_list)",
        "garage_phase_entity: >-\n    {% set found = states.sensor",
        (LOCK + "phase_discovery_uses_only_this_device",),
    ),
)
