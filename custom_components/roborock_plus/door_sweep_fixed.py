"""Fixed-window reviews. Nothing here grants movement or replaces live calibration."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from math import hypot

from .door_sweep_context import (
    build_confirmed_passage_sweep,
    build_preview,
    preview_revision,
    require_matching_map_reference,
    saved_map_added_at,
    validate_confirmation,
    validate_reviewed_map_reference,
)
from .door_sweep_map_reference import (
    build_fixed_wall_reference,
    read_departure_positions,
)
from .return_wall_shadow import WallCheck, build_reference, verify_return_walls
from .v1_position_trust import DEFAULT_DOCK_TOLERANCE

_STRATEGY = 'parked_20_v1'


def fixed_reference(raw: bytes, *, map_flag: int, map_added_at: int,
                    parked_position: dict | None = None, reviewed_dock: dict | None = None) -> dict:
    """Use native parked coordinates, or an explicitly supplied historical P and dock for replay."""
    (x, y), (cx, cy) = read_departure_positions(raw)
    dock = {'x': cx, 'y': cy}
    if parked_position is None and reviewed_dock is None:
        parked_position = {'x': x, 'y': y}
    elif reviewed_dock != dock:
        raise ValueError('baseline_dock_changed')
    elif parked_position is None:
        raise ValueError('invalid_parked_position')
    walls = build_fixed_wall_reference(raw, parked_position)
    point = {axis: float(parked_position[axis]) for axis in ('x', 'y')}
    if hypot(point['x'] - cx, point['y'] - cy) > DEFAULT_DOCK_TOLERANCE:
        raise ValueError('parked_candidate_too_far')
    reference = {'map_flag': map_flag, 'map_added_at': map_added_at, 'walls': walls}
    validate_reviewed_map_reference(reference, map_flag)
    record = {'strategy': _STRATEGY, 'parked_position': point, 'reviewed_dock': dock,
                  'map_reference': reference}
    record['revision'] = preview_revision(**record)
    record['return_wall_reference'] = build_reference(raw, record)
    record['checksum'] = preview_revision(**record)
    return record


def check_fixed_reference(raw: bytes, reference: Mapping, *, map_flag: int, map_added_at: int) -> WallCheck:
    """Compare strict local cells and distributed anchors, never the legacy rectangle."""
    if (not isinstance(reference, Mapping) or reference.get('strategy') != _STRATEGY
            or reference.get('checksum') != preview_revision(
                **{k: v for k, v in reference.items() if k != 'checksum'})):
        raise ValueError('fixed_reference_invalid')
    saved = reference['map_reference']
    validate_reviewed_map_reference(saved, map_flag)
    if type(map_added_at) is not int or saved['map_added_at'] != map_added_at:
        raise ValueError('map_reference_generation_changed')
    if build_fixed_wall_reference(raw, reference['parked_position']) != saved['walls']:
        raise ValueError('map_reference_walls_changed')
    return verify_return_walls(raw, reference['return_wall_reference'], reference)


def rehearse_v3(raw: bytes, confirmation: Mapping, *, binding: Mapping, duid: str,
                 map_flag: int, map_added_at: int) -> dict:
    """Compare an archived v3 frame without replacing or upgrading the signed record."""
    if not isinstance(confirmation, Mapping) or confirmation.get('passage_reference_version') != 3:
        raise ValueError('door_reference_review_required')
    build_confirmed_passage_sweep(binding=binding, confirmation=confirmation, duid=duid, map_flag=map_flag)
    require_matching_map_reference(confirmation['map_reference'], raw, map_flag, map_added_at)
    return fixed_reference(raw, map_flag=map_flag, map_added_at=map_added_at,
                           parked_position=confirmation['parked_position'],
                           reviewed_dock=confirmation['reviewed_dock'])


def _lease(entity, candidate_id, context):
    from .door_sweep_candidate import get_candidates, validate_candidate_identity

    current = validate_candidate_identity(entity, candidate_id, context)
    if current['map_added_at'] != saved_map_added_at(entity.coordinator.properties_api, current['map_flag']):
        get_candidates(entity.coordinator).begin()
        raise ValueError('map_reference_generation_changed')
    return current


def prepare_fixed_preview(entity, candidate_id: str, context: dict, *, placement: dict) -> dict:
    """Re-use an existing native snapshot, ignoring both the legacy box and its wall mask."""
    lease = _lease(entity, candidate_id, context)
    lease.pop('fixed_preview', None)
    if not lease['binding'].get('cover_entity_id'):
        raise ValueError('missing_safety_configuration')
    reference = fixed_reference(lease['wall_reference_source'], map_flag=lease['map_flag'],
                                map_added_at=lease['map_added_at'])
    point = reference['parked_position']
    if any(point[k] != lease['candidate'][k] for k in ('x', 'y')):
        raise ValueError('parked_candidate_changed')
    inputs = lease['preview_inputs'] | {'zone': None, 'map_reference': reference['map_reference']}
    preview = build_preview(**inputs, parked_position=point, placement=placement, bind_coordinates=True)
    if preview.get('can_confirm') is not True:
        raise ValueError(preview.get('reason') or 'geometry_unconfirmed')
    if preview['reviewed_dock'] != reference['reviewed_dock']:
        raise ValueError('baseline_dock_changed')
    review = {'duid': lease['duid'], 'placement': preview['placement'], 'reference': reference,
                  'physical_revision': preview['preview_revision']}
    # Separate from both the original preview token and the live v3 signature.
    preview['preview_revision'] = preview_revision(candidate_id=candidate_id, review=review)
    preview['strategy'] = _STRATEGY
    preview.update(parked_candidate=dict(lease['candidate']), parameters=deepcopy(lease['binding']),
                   map_reference_reason=None,
                   image_data_url=lease.get('image_data_url'))
    lease['fixed_preview'] = deepcopy((preview, review))
    return preview


def fixed_confirmation(review: Mapping) -> dict:
    """Expose only the physical v3 record, without an operational permit."""
    reference = review.get('reference') if isinstance(review, Mapping) else None
    if not isinstance(reference, Mapping) or reference.get('strategy') != _STRATEGY:
        raise ValueError('fixed_reference_invalid')
    return {'geometry_schema': 2, 'passage_reference_version': 3,
            'revision': review.get('physical_revision'), 'placement': review.get('placement'),
            'parked_position': reference.get('parked_position'), 'reviewed_dock': reference.get('reviewed_dock'),
            'map_reference': reference.get('map_reference')}


def check_fixed_return(raw: bytes, review: Mapping, *, binding: Mapping, duid: str,
                       map_flag: int, map_added_at: int) -> WallCheck:
    """Reconstruct the reviewed physical sweep and compare walls. No passage authorization."""
    if not isinstance(review, Mapping) or review.get('duid') != duid:
        raise ValueError('fixed_review_invalid')
    reference = review.get('reference')
    check = check_fixed_reference(raw, reference, map_flag=map_flag, map_added_at=map_added_at)
    confirmation = fixed_confirmation(review)
    build_confirmed_passage_sweep(binding=binding, confirmation=confirmation, duid=duid, map_flag=map_flag)
    return check


async def async_confirm_fixed_review(entity, candidate_id: str, context: dict, *,
                                     store, revision: str, physical_checked: bool, guard=None) -> dict:
    """Save an isolated rehearsal after a separate background frame confirms the wall pattern."""
    from .door_sweep_candidate import DOCKED, get_candidates
    from .v1_map_position import garage_position_from_frame

    lease = _lease(entity, candidate_id, context)
    saved = lease.get('fixed_preview')
    if saved is None:
        raise ValueError('preview_changed')
    preview, review = saved
    point = review['reference']['parked_position']
    validate_confirmation(preview, revision=revision, image_entity_id=lease['image_entity_id'],
                          parked_x=point['x'], parked_y=point['y'], physical_checked=physical_checked)

    def validate():
        if guard is not None:
            guard()
        if _lease(entity, candidate_id, context).get('fixed_preview') is not saved:
            raise ValueError('preview_changed')
        coordinator = entity.coordinator
        sample = getattr(coordinator, 'garage_position_sample', None)
        if (sample is None or sample.state not in DOCKED or sample.request_id <= 0
                or not lease['captured_at'] <= sample.requested_at <= sample.completed_at <= datetime.now(UTC)):
            raise ValueError('position_unverifiable')
        trait = coordinator.properties_api.map_content
        raw = trait.raw_api_response
        parsed = garage_position_from_frame(
            raw, trait.map_data, request_id=sample.request_id, requested_at=sample.requested_at,
            completed_at=sample.completed_at, duid=lease['duid'], map_flag=lease['map_flag'],
            state=sample.state, previous=lease['wall_reference_source'])
        if parsed != sample:
            raise ValueError('position_unverifiable')
        check_fixed_return(raw, review, binding=lease['binding'], duid=lease['duid'],
                           map_flag=lease['map_flag'], map_added_at=lease['map_added_at'])

    await store.async_save(lease['duid'], review, validate=validate)
    candidates = get_candidates(entity.coordinator)
    if candidates.pending is lease:
        candidates.begin()
    return deepcopy(review)
