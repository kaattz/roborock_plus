"""Pure map identity and physical door-sweep confirmation rules.

Confirmation binds only the 5 physical facts that determine door-sweep
collision: cover entity, map floor, door/robot physical geometry & placement,
parked/dock reference anchor, and wall reference. Editing unrelated runtime
settings (controlled exit distance, timeouts, task_door_mode, safe zone) does
not invalidate a confirmed door sweep.

Existing v2 confirmations (``passage_reference_version == 2``) remain readable
for zero-recalibration upgrade compatibility.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any

from .door_sweep_map_reference import match_wall_reference, validate_wall_reference
from .garage_config import DOOR_GEOMETRY_FIELDS

PASSAGE_REFERENCE_VERSION = 3


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def read_dock_position(map_data: Any) -> dict[str, float] | None:
    charger = getattr(map_data, 'charger', None)
    x, y = getattr(charger, 'x', None), getattr(charger, 'y', None)
    if not (_finite(x) and _finite(y)):
        return None
    return {'x': float(x), 'y': float(y)}


def calibration_is_supported(points: Any) -> bool:
    """Require three finite non-collinear pairs and the native Y-up handedness."""
    try:
        if not isinstance(points, (list, tuple)) or len(points) != 3:
            return False
        for point in points:
            if any(not _finite(point[space][axis]) for space in ('vacuum', 'map') for axis in ('x', 'y')):
                return False
        determinants = []
        for space in ('vacuum', 'map'):
            a, b, c = (p[space] for p in points)
            determinants.append((b['x'] - a['x']) * (c['y'] - a['y']) - (b['y'] - a['y']) * (c['x'] - a['x']))
        return all(math.isfinite(d) and abs(d) > 1e-9 for d in determinants) and determinants[0] * determinants[1] < 0
    except (KeyError, TypeError):
        return False


def preview_revision(**source: Any) -> str:
    """Deterministic SHA-256 digest over canonical confirmation inputs."""
    return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _canonical_numbers(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _canonical_numbers(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical_numbers(item) for item in value]
    if _finite(value):
        return float(value)
    return value


def _zone_values(zone: Any) -> dict | None:
    if zone is None:
        return None
    return {key: zone[key] if isinstance(zone, Mapping) else getattr(zone, key)
            for key in ('min_x', 'max_x', 'min_y', 'max_y')}


def door_identity(binding: Mapping[str, Any]) -> dict[str, Any]:
    """Feedback & cover identity used for v2 confirmation compatibility and runtime checks."""
    identity: dict[str, Any] = {'cover_entity_id': binding.get('cover_entity_id')}
    numeric_fields: set[str] = set()
    sources = {direction: binding.get(f'{direction}_source') for direction in ('open', 'close')}
    for direction, source in sources.items():
        identity[f'{direction}_source'] = source
        if source == 'contact':
            for suffix in ('contact', 'contact_state'):
                key = f'{direction}_{suffix}'
                identity[key] = binding.get(key)
        if source == 'timed' or (source == 'position' and binding.get('position_kind') == 'estimated'):
            numeric_fields.update((f'{direction}_travel_seconds', 'travel_margin_seconds'))
            identity['allow_estimated'] = binding.get('allow_estimated') is True
    if 'position' in sources.values():
        identity['position_kind'] = binding.get('position_kind')
        numeric_fields.update(('open_position', 'close_position', 'position_settle_seconds'))
    for key in numeric_fields:
        value = binding.get(key)
        identity[key] = float(value) if _finite(value) else value
    return identity


def physical_binding_identity(binding: Mapping[str, Any]) -> dict[str, Any]:
    """Only physical door identity + geometry fields (excludes exit distance, timeouts, mode)."""
    out: dict[str, Any] = {
        'enabled': binding.get('enabled') is True,
        'cover_entity_id': binding.get('cover_entity_id'),
        'door_feedback': door_identity(binding),
    }
    for key in DOOR_GEOMETRY_FIELDS:
        if key in binding:
            out[key] = binding[key]
    return _canonical_numbers(out)


def physical_revision(
    *,
    duid: str,
    cover_entity_id: str | None,
    map_flag: int,
    parked_position: Mapping[str, float],
    reviewed_dock: Mapping[str, float],
    placement: Mapping[str, Any],
    parameters: Mapping[str, Any],
    map_reference: Mapping[str, Any] | None,
) -> str:
    """Bind confirmation strictly to the 5 physical collision-relevant inputs."""
    inputs: dict[str, Any] = {
        'geometry_schema': 2,
        'passage_reference_version': PASSAGE_REFERENCE_VERSION,
        'duid': duid,
        'cover_entity_id': cover_entity_id,
        'map_flag': map_flag,
        'parked_position': {'x': float(parked_position['x']), 'y': float(parked_position['y'])},
        'reviewed_dock': {'x': float(reviewed_dock['x']), 'y': float(reviewed_dock['y'])},
        'placement': dict(placement),
        'parameters': _canonical_numbers(parameters),
    }
    if map_reference is not None:
        inputs['map_reference'] = map_reference
    return preview_revision(**_canonical_numbers(inputs))


def _legacy_v2_revision(
    *,
    binding: Mapping[str, Any],
    confirmation: Mapping[str, Any],
    duid: str,
    image_entity_id: str | None,
    zone: Any,
    parked: Mapping[str, float],
    placement: Mapping[str, Any],
    parameters: Mapping[str, Any],
    map_reference: Mapping[str, Any],
) -> str:
    """Verify an existing pre-P2 (v2) confirmation without forcing recalibration."""
    from .garage_config import DoorSweepError

    if not image_entity_id:
        raise DoorSweepError('map_source_unverified')
    snapshot_id = confirmation.get('image_snapshot_id')
    if not isinstance(snapshot_id, str) or not re.fullmatch('[0-9a-f]{64}', snapshot_id):
        raise DoorSweepError('image_snapshot_required')
    coordinates, dock = confirmation.get('coordinate_revision'), confirmation.get('reviewed_dock')
    if (not isinstance(coordinates, str) or not re.fullmatch('[0-9a-f]{64}', coordinates)
            or not isinstance(dock, Mapping) or set(dock) != {'x', 'y'}
            or not all(_finite(value) for value in dock.values())):
        raise DoorSweepError('geometry_confirmation_changed')
    inputs = dict(
        geometry_schema=2,
        source_revision=confirmation.get('source_revision'),
        parked_position=parked,
        image_snapshot_id=snapshot_id,
        placement=placement,
        parameters=_canonical_numbers(parameters),
        door_identity=door_identity(binding),
        passage_reference_version=2,
        coordinate_revision=coordinates,
        reviewed_dock=dock,
        zone=_canonical_numbers(_zone_values(zone)),
        duid=duid,
        image_entity_id=image_entity_id,
        map_reference=map_reference,
    )
    return preview_revision(**inputs)


def saved_map_added_at(api: Any, map_flag: Any) -> int | None:
    """Return the map list's save timestamp for the selected floor slot."""
    info = getattr(getattr(api, 'maps', None), 'current_map_info', None)
    flag, added_at = getattr(info, 'map_flag', None), getattr(info, 'add_time', None)
    if type(flag) is int and flag == map_flag and type(added_at) is int and added_at > 0:
        return added_at
    return None


def validate_map_reference(reference: Any, map_flag: Any) -> None:
    if (not isinstance(reference, Mapping)
            or reference.keys() != {'map_flag', 'map_added_at', 'walls'}
            or type(reference['map_flag']) is not int or reference['map_flag'] < 0):
        raise ValueError('map_reference_invalid')
    if type(map_flag) is not int or reference['map_flag'] != map_flag:
        raise ValueError('map_reference_floor_changed')
    added_at = reference['map_added_at']
    if added_at is not None and (type(added_at) is not int or added_at <= 0):
        raise ValueError('map_reference_invalid')
    validate_wall_reference(reference['walls'])


def validate_reviewed_map_reference(reference: Any, map_flag: Any) -> None:
    """A reviewed floor must carry a timestamp to compare across a passage."""
    if reference is None:
        raise ValueError('map_reference_required')
    validate_map_reference(reference, map_flag)
    if reference['map_added_at'] is None:
        raise ValueError('map_reference_generation_unverified')


def require_matching_map_reference(reference: Any, raw: Any, map_flag: Any,
                                   observed_added_at: int | None) -> None:
    """An editor candidate stays bound to the map save that supplied it."""
    validate_map_reference(reference, map_flag)
    if reference['map_added_at'] is not None and reference['map_added_at'] != observed_added_at:
        if observed_added_at is None:
            raise ValueError('map_reference_generation_unverified')
        raise ValueError('map_reference_generation_changed')
    if not match_wall_reference(raw, reference['walls']):
        raise ValueError('map_reference_walls_changed')


def require_passage_generation(reference: Any, map_flag: Any, observed_added_at: int | None,
                               expected_added_at: int | None = None) -> int:
    """Check the live floor and save independently of the map response."""
    validate_reviewed_map_reference(reference, map_flag)
    if observed_added_at is None:
        raise ValueError('map_reference_generation_unverified')
    if (observed_added_at < reference['map_added_at']
            or (expected_added_at is not None and observed_added_at != expected_added_at)):
        raise ValueError('map_reference_generation_changed')
    return observed_added_at


def require_passage_map_reference(reference: Any, raw: Any, map_flag: Any,
                                  observed_added_at: int | None, expected_added_at: int | None) -> int:
    """Verify a reviewed floor across saves, pinning one save per return attempt."""
    generation = require_passage_generation(reference, map_flag, observed_added_at, expected_added_at)
    if not match_wall_reference(raw, reference['walls']):
        raise ValueError('map_reference_walls_changed')
    return generation


def _validate_reviewed_dock(confirmation: Mapping[str, Any]) -> dict[str, float]:
    from .garage_config import DoorSweepError

    dock = confirmation.get('reviewed_dock')
    if (not isinstance(dock, Mapping) or set(dock) != {'x', 'y'}
            or not all(_finite(value) for value in dock.values())):
        raise DoorSweepError('geometry_confirmation_changed')
    return {'x': float(dock['x']), 'y': float(dock['y'])}


def build_confirmed_passage_sweep(*, binding: Mapping[str, Any], confirmation: Mapping | None,
                                  duid: str, map_flag: int, image_entity_id: str | None = None,
                                  zone: Any = None):
    """Rebuild the signed-off sweep from physical parameters and its saved identity."""
    from .door_sweep import DoorSweepError, build_parked_door_sweep
    from .garage_config import validate_door_placement

    if not confirmation:
        raise DoorSweepError('geometry_unconfirmed')
    if type(confirmation.get('geometry_schema')) is not int or confirmation['geometry_schema'] != 2:
        raise DoorSweepError('geometry_calibration_update_required')
    prv = confirmation.get('passage_reference_version')
    if type(prv) is not int or prv not in (2, PASSAGE_REFERENCE_VERSION):
        raise DoorSweepError('door_reference_review_required')
    map_reference = confirmation.get('map_reference')
    validate_reviewed_map_reference(map_reference, map_flag)
    parked = confirmation.get('parked_position')
    if not isinstance(parked, Mapping) or not all(_finite(parked.get(key)) for key in ('x', 'y')):
        raise DoorSweepError('invalid_parked_position')
    parked = {'x': float(parked['x']), 'y': float(parked['y'])}
    dock = _validate_reviewed_dock(confirmation)
    placement = validate_door_placement(confirmation.get('placement'))
    sweep = build_parked_door_sweep(binding, parked, placement)
    if sweep.hits(parked['x'], parked['y']):
        raise DoorSweepError('dock_inside_sweep')
    if prv == PASSAGE_REFERENCE_VERSION:
        expected = physical_revision(
            duid=duid,
            cover_entity_id=binding.get('cover_entity_id'),
            map_flag=map_flag,
            parked_position=parked,
            reviewed_dock=dock,
            placement=placement,
            parameters=sweep.parameters,
            map_reference=map_reference,
        )
    else:
        if not sweep.fits_inside(zone):
            raise DoorSweepError('zone_does_not_cover_sweep')
        expected = _legacy_v2_revision(
            binding=binding, confirmation=confirmation, duid=duid,
            image_entity_id=image_entity_id, zone=zone, parked=parked,
            placement=placement, parameters=sweep.parameters, map_reference=map_reference,
        )
    if confirmation.get('revision') != expected:
        raise DoorSweepError('geometry_confirmation_changed')
    return sweep


def upgrade_v2_confirmation(*, confirmation: dict, duid: str, binding: Mapping[str, Any],
                            map_flag: int, image_entity_id: str | None, zone: Any) -> dict:
    """Re-sign only the original reviewed geometry after checking the entire v2 identity."""
    from .door_sweep_map_reference import _CELL_MM
    from .garage_config import DoorSweepError
    from .return_wall_shadow import validate_return_baseline

    if confirmation.get('passage_reference_version') != 2 or zone is None:
        raise DoorSweepError('door_reference_review_required')
    identity = dict(binding=binding, duid=duid, map_flag=map_flag)
    sweep = build_confirmed_passage_sweep(
        **identity, confirmation=confirmation, image_entity_id=image_entity_id, zone=zone)
    record = {k: v for k, v in confirmation.items()
              if k not in ('source_revision', 'image_snapshot_id', 'coordinate_revision')}
    record['passage_reference_version'] = PASSAGE_REFERENCE_VERSION
    record['revision'] = physical_revision(
        duid=duid, cover_entity_id=binding['cover_entity_id'], map_flag=map_flag,
        parked_position=record['parked_position'], reviewed_dock=record['reviewed_dock'],
        placement=record['placement'], parameters=sweep.parameters, map_reference=record['map_reference'])
    if 'return_wall_reference' in record:
        reference = record['return_wall_reference']
        validate_return_baseline(reference, confirmation)
        # The legacy signature covers P, but not the quadrant origin derived from P.
        if reference['center'] != [round(value / _CELL_MM) for value in sweep.parked_position]:
            raise DoorSweepError('geometry_confirmation_changed')
        record['return_wall_reference'] = {**reference, 'revision': record['revision']}
    if build_confirmed_passage_sweep(**identity, confirmation=record) != sweep:
        raise DoorSweepError('geometry_confirmation_changed')
    return record


def build_preview(*, binding: Mapping[str, Any], duid: str, map_flag: Any,
                  map_data: Any, image_entity_id: str | None, calibration: Any,
                  image_meta: Any = None, source_verified: bool = True, zone: Any = None,
                  confirmation: dict | None = None, parked_position: Any = None,
                  placement: Any = None, image_snapshot_id: str | None = None,
                  map_reference: dict | None = None, bind_coordinates: bool = False) -> dict[str, Any]:
    """Build editor preview or verify a saved confirmation."""
    from .door_sweep import DoorSweepError, build_parked_door_sweep
    from .garage_config import validate_door_placement

    result: dict[str, Any] = {
        'available': False, 'can_confirm': False, 'status': 'unconfigured',
        'reason': 'geometry_unconfirmed', 'confirmed': False,
        'image_entity_id': image_entity_id, 'preview_revision': None,
        'geometry': None, 'dock_position': read_dock_position(map_data),
        'position_verifiable': False, 'source_available': False,
        'geometry_schema': 2, 'configuration_confirmed': False,
    }
    if result['dock_position'] is None:
        result.update(status='invalid', reason='dock_position_unavailable')
        return result
    if not calibration_is_supported(calibration):
        result.update(status='invalid', reason='map_calibration_unverified')
        return result
    if source_verified is not True or not image_entity_id or map_flag is None:
        result.update(status='invalid', reason='map_source_unverified')
        return result
    result['source_available'] = True
    try:
        reviewed_dock = result['dock_position']
        prv = PASSAGE_REFERENCE_VERSION
        if confirmation is not None:
            if type(confirmation.get('geometry_schema')) is not int or confirmation['geometry_schema'] != 2:
                raise DoorSweepError('geometry_calibration_update_required')
            prv = confirmation.get('passage_reference_version')
            if type(prv) is not int or prv not in (2, PASSAGE_REFERENCE_VERSION):
                raise DoorSweepError('door_reference_review_required')
            parked_position = confirmation.get('parked_position')
            placement = confirmation.get('placement')
            map_reference = confirmation.get('map_reference')
            reviewed_dock = _validate_reviewed_dock(confirmation)
        if not binding.get('door_type') or binding.get('door_type') == 'unconfigured':
            return result
        if type(binding.get('geometry_schema')) is not int or binding.get('geometry_schema') != 2:
            raise DoorSweepError('geometry_calibration_update_required')
        if not isinstance(parked_position, Mapping):
            raise DoorSweepError('parked_candidate_required')
        x, y = parked_position.get('x'), parked_position.get('y')
        if not (_finite(x) and _finite(y)):
            raise DoorSweepError('invalid_parked_position')
        parked = {'x': float(x), 'y': float(y)}
        reviewed = validate_door_placement(placement)
        sweep = build_parked_door_sweep(binding, parked, reviewed, y_down=False)
        geometry = sweep.as_dict()
        if bind_coordinates or confirmation is not None:
            validate_reviewed_map_reference(map_reference, map_flag)
            result.update(passage_reference_version=prv, reviewed_dock=reviewed_dock)
        if confirmation is not None and prv == 2:
            revision = _legacy_v2_revision(
                binding=binding, confirmation=confirmation, duid=duid,
                image_entity_id=image_entity_id, zone=zone, parked=parked,
                placement=reviewed, parameters=geometry['parameters'], map_reference=map_reference,
            )
        else:
            revision = physical_revision(
                duid=duid,
                cover_entity_id=binding.get('cover_entity_id'),
                map_flag=map_flag,
                parked_position=parked,
                reviewed_dock=reviewed_dock,
                placement=reviewed,
                parameters=geometry['parameters'],
                map_reference=map_reference,
            )
        result.update(
            available=True, geometry=geometry, preview_revision=revision,
            map_reference=map_reference, parked_position=parked, placement=reviewed,
            status='draft', reason=None,
        )
        if sweep.hits(x, y):
            raise DoorSweepError('dock_inside_sweep')
        if zone is not None and not sweep.fits_inside(zone):
            if confirmation is None or prv == 2:
                raise DoorSweepError('zone_does_not_cover_sweep')
        result['can_confirm'] = True
        if confirmation is not None:
            if confirmation.get('revision') != revision:
                raise DoorSweepError('geometry_confirmation_changed')
            result.update(status='ready', confirmed=True, configuration_confirmed=True)
    except (DoorSweepError, ValueError, TypeError, AttributeError, OverflowError) as err:
        result.update(
            status='invalid', can_confirm=False,
            reason=(getattr(err, 'reason', None)
                    or (str(err) if str(err).startswith('map_reference_') else 'invalid_door_geometry')),
        )
    return result


def validate_confirmation(preview: Mapping[str, Any], *, revision: str,
                          image_entity_id: str, parked_x: float, parked_y: float,
                          physical_checked: bool) -> dict[str, float]:
    if physical_checked is not True:
        raise ValueError('physical_check_required')
    if preview.get('can_confirm') is not True:
        raise ValueError(preview.get('reason') or 'geometry_unconfirmed')
    if preview.get('preview_revision') != revision or preview.get('image_entity_id') != image_entity_id:
        raise ValueError('preview_changed')
    if not (_finite(parked_x) and _finite(parked_y)):
        raise ValueError('invalid_parked_position')
    return {'x': float(parked_x), 'y': float(parked_y)}
