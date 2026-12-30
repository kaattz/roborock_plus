"""Shared door states, status confirmations and refusal reasons for both flows."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple


#: Robot states in which it is driving home and needs the door open.
RETURNING_STATES = frozenset({'returning_home', 'docking', 'going_to_wash_the_mop'})

# A visit can finish without a charging poll. These states never grant dock clearance.
DOCK_SERVICE_STATES = frozenset({
    'detaching_the_mop', 'attaching_the_mop', 'washing_the_mop', 'washing_the_mop_2', 'emptying_the_bin',
})

#: Robot states in which it is provably not moving and not cleaning.
PARKED_STATES = frozenset({'charging', 'charging_complete', 'idle'})

#: Robot states in which it is actively cleaning away from the dock.
ACTIVE_CLEANING_STATES = frozenset({'cleaning', 'segment_cleaning', 'zoned_cleaning', 'spot_cleaning'})

def cabinet_configured(binding: Mapping[str, Any]) -> bool:
    return (binding.get('door_type', 'unconfigured') != 'unconfigured'
            or 'parked_body_to_door_gap_mm' in binding)


class ResumeConfirmation(NamedTuple):
    """One direct status response, valid only for confirming this resume."""

    sample_id: float
    max_age: float


class PauseReplyLost(Exception):
    """Automatic return only. The pause still needs a new status confirmation."""


class GarageControlError(ValueError):
    """A refusal the caller can act on, with a stable reason code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)
