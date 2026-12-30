"""Keep the Zones display and all edit paths consistent with retired binding locks."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_door_sweep_identity import door_binding
from test_door_sweep_services import editor_entity, method


def test_runtime_absence_does_not_enable_exit_or_invent_a_target():
    entity, fn, _ = editor_entity(options=door_binding())
    response = asyncio.run(fn(entity, prepare_candidate=False))
    status = response["exit_clearance"]
    assert status["reason"] == "runtime_unavailable"
    assert status["legacy_target"] is None
    assert response["safe_zone"] and not response["door_sweep"]["confirmed"]


@pytest.mark.parametrize("obsolete", [
    {"exit_clearance_mode": "sweep"}, {"exit_verification_pending": True},
    {"exit_clearance_mode": "unknown"}, {"exit_verification_pending": 1},
])
def test_retired_lock_blocks_zone_and_calibration_edits(obsolete):
    from _garage_pkg.safe_zone import SafeZone

    entity, fn, _ = editor_entity(options=door_binding() | obsolete)
    response = asyncio.run(fn(entity, prepare_candidate=False))
    reason = "exit_mode_reconfirmation_required"
    assert response["exit_clearance"]["reason"] == reason
    assert response["exit_clearance"]["legacy_target"] is None
    assert not response["door_sweep"]["can_confirm"] and response["zone_editor_snapshot"] is None
    entity.get_safe_zone_editor_context = AsyncMock(return_value=response)
    for name, args in (
        ("async_preview_door_sweep", ("candidate", 0, 0, True)),
        ("async_confirm_door_sweep", ("revision", "image.test", "candidate", True)),
        ("async_set_safe_zone", (1, 100, 1, 100)),
        ("async_clear_safe_zone", ()),
    ):
        with pytest.raises(ValueError, match=reason):
            asyncio.run(method(name, SafeZone=SafeZone)(entity, *args))
