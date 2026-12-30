"""Safe-zone editor display helper and atomic write entry."""

from __future__ import annotations

import base64
from copy import deepcopy
from typing import Any

from .garage_config import requires_exit_reconfirmation
from .safe_zone_store import get_safe_zone_store


def _needs_confirmation(coordinator: Any) -> bool:
    binding = coordinator.config_entry.options.get('garage_bindings', {}).get(coordinator.duid, {})
    return requires_exit_reconfirmation(binding)


def exit_clearance_for(coordinator: Any) -> dict:
    """Keep an unavailable runtime visibly disabled, including after a failed reload."""
    runtime = getattr(coordinator, 'garage_runtime', None)
    locked = _needs_confirmation(coordinator)
    if not locked and runtime is not None and not getattr(coordinator, 'garage_setup_error', None):
        return runtime.diagnostic_exit_clearance()
    return {
        'reason': 'exit_mode_reconfirmation_required' if locked else 'runtime_unavailable',
        'legacy_target': None, 'revision': None, 'cabinet_configured': False,
        'controlled_exit_method': None,
    }


def issue_zone_snapshot(entity: Any, context: dict, frame_png: bytes | None) -> dict | None:
    """Provide the same-frame map image and projection metadata for zone drawing."""
    preview = context['door_sweep']
    if not preview.get('source_available'):
        return None
    meta = context.get('image_meta')
    if not isinstance(meta, dict):
        return None
    width, height = meta.get('width'), meta.get('height')
    if (type(width) not in (int, float) or type(height) not in (int, float)
            or width <= 0 or height <= 0):
        return None
    data_url = None
    if isinstance(frame_png, bytes) and frame_png:
        data_url = 'data:image/png;base64,' + base64.b64encode(frame_png).decode('ascii')
    elif preview.get('image_data_url'):
        data_url = preview['image_data_url']
    if not data_url:
        return None
    return {
        'image_entity_id': context['image_entity_id'],
        'data_url': data_url,
        'width': width,
        'height': height,
        'vacuum_entity_id': entity.entity_id,
        'calibration': deepcopy(context['calibration']),
        'image_meta': deepcopy(meta),
    }


async def write_zone(entity: Any, zone: Any) -> None:
    """Persist or clear the robot's danger-zone rectangle atomically."""
    if _needs_confirmation(entity.coordinator):
        raise ValueError('exit_mode_reconfirmation_required')
    store = get_safe_zone_store(entity.hass)
    await store.async_write(entity.coordinator.duid, zone, validate=None)
