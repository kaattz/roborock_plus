"""Safe-zone editor display helper and atomic write entry."""

from __future__ import annotations

import base64
from copy import deepcopy
from typing import Any

from .safe_zone_store import get_safe_zone_store


def exit_clearance_for(coordinator: Any) -> dict:
    """Keep an unavailable runtime visibly disabled, including after a failed reload."""
    runtime = getattr(coordinator, 'garage_runtime', None)
    if runtime is not None and not getattr(coordinator, 'garage_setup_error', None):
        diagnostic = getattr(runtime, 'diagnostic_exit_clearance', None)
        return diagnostic() if diagnostic is not None else runtime.exit_clearance()
    binding = coordinator.config_entry.options.get('garage_bindings', {}).get(coordinator.duid, {})
    return {
        'mode': binding.get('exit_clearance_mode', 'legacy'), 'reason': 'runtime_unavailable',
        'permitted': False, 'geometry_valid': False, 'target': None, 'legacy_target': None,
        'buffer_mm': None, 'revision': None, 'review_revision': None, 'supervision': 'none',
    }


async def save_fixed_review(entity: Any, *, candidate_id: str, image_entity_id: str,
                            preview_revision: str, physical_checked: bool) -> None:
    """Preserve the independent background frame while rechecking the editor identity."""
    from homeassistant.helpers import entity_registry as er

    from .const import DOMAIN
    from .door_sweep_candidate import async_read_entity_status, get_candidates
    from .door_sweep_fixed import async_confirm_fixed_review
    from .door_sweep_store import FixedReviewStore

    coordinator = entity.coordinator
    runtime = getattr(coordinator, 'garage_runtime', None)
    if runtime is None:
        raise ValueError('runtime_unavailable')
    if runtime._passage_lock.locked():
        raise ValueError('exit_review_busy')

    def guard() -> None:
        if coordinator.garage_runtime is not runtime or not runtime.exit_review_allowed():
            raise ValueError('exit_review_busy')
        floor = entity._home_trait.current_map_data
        if floor is None or floor.map_flag != entity._status_trait.current_map:
            raise ValueError('preview_changed')
        name = floor.name or f'Map {floor.map_flag}'
        current = er.async_get(entity.hass).async_get_entity_id(
            'image', DOMAIN, f'{coordinator.duid_slug}_map_{name}')
        image = entity.hass.states.get(image_entity_id)
        if current != image_entity_id or image is None or not image.attributes.get('entity_picture'):
            raise ValueError('preview_changed')

    async with runtime._passage_lock:
        # Refreshing the whole editor here would overwrite the coordinator's independent raw frame.
        await async_read_entity_status(entity)
        guard()
        lease = get_candidates(coordinator).require(candidate_id)
        saved = lease.get('fixed_preview')
        if saved is None or saved[0]['image_entity_id'] != image_entity_id:
            raise ValueError('preview_changed')
        review = await async_confirm_fixed_review(
            entity, candidate_id, {'door_sweep': saved[0]},
            store=FixedReviewStore(entity.hass), revision=preview_revision,
            physical_checked=physical_checked, guard=guard,
        )
        runtime.set_fixed_review(review)
    entity.async_write_ha_state()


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
    store = get_safe_zone_store(entity.hass)
    await store.async_write(entity.coordinator.duid, zone, validate=None)
