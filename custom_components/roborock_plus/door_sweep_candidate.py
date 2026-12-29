"""Short-lived, server-owned raw parked positions for manual door-sweep calibration.

Physical prerequisites preserved:
- Robot must be docked (charging / charging_complete) when reading and saving.
- Fresh raw GET_MAP_V1 response supplies both the robot's parked position
  (never substituted by charger) and the wall reference.
- Candidate expires after 300 s and is invalidated on departure or floor change.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import logging
import math
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from .door_sweep_context import (
    build_preview,
    physical_binding_identity,
    read_dock_position,
    require_matching_map_reference,
    saved_map_added_at,
)
from .door_sweep_map_reference import build_fixed_wall_reference, read_departure_positions
from .garage_config import validate_binding, validate_door_placement
from .v1_map_access import map_reserved, service_map_slot
from .v1_position_trust import DEFAULT_DOCK_TOLERANCE
from .v1_status_polling import async_read_status

_LOGGER = logging.getLogger(__name__)
DOCKED = frozenset({'charging', 'charging_complete'})


class ParkedCandidates:
    """One short-lived parked calibration candidate per coordinator; never persisted."""

    def __init__(self) -> None:
        self.clock = time.monotonic
        self.generation = 0
        self.pending: dict | None = None
        self.map_flag: Any = None
        self.last_preview: dict | None = None

    def begin(self) -> int:
        self.generation += 1
        self.pending = None
        self.map_flag = None
        self.last_preview = None
        return self.generation

    def observe_status(self, state: str, map_flag: Any) -> None:
        if state not in DOCKED or (self.map_flag is not None and map_flag != self.map_flag):
            self.begin()

    def require(self, candidate_id: str) -> dict:
        record = self.pending
        if record is None or record['candidate']['id'] != candidate_id:
            raise ValueError('parked_candidate_changed')
        if not 0 <= self.clock() - record['created'] < 300:
            raise ValueError('parked_candidate_expired')
        return record


def get_candidates(coordinator: Any) -> ParkedCandidates:
    candidates = getattr(coordinator, 'door_sweep_candidates', None)
    if candidates is None:
        candidates = ParkedCandidates()
        coordinator.door_sweep_candidates = candidates
    return candidates


def binding_for(entity: Any) -> dict:
    return copy.deepcopy(entity.coordinator.config_entry.options.get(
        'garage_bindings', {}).get(entity.coordinator.duid, {}))


def _image_data_url(content: Any) -> str | None:
    if isinstance(content, bytes) and content:
        return 'data:image/png;base64,' + base64.b64encode(content).decode('ascii')
    return None


def placement_suggestion(binding: dict, confirmation: dict | None) -> tuple[dict | None, str | None]:
    """Preserve legal saved hints without giving them confirmation authority."""
    if (isinstance(confirmation, dict)
            and type(confirmation.get('geometry_schema')) is int
            and confirmation['geometry_schema'] == 2):
        try:
            placement = validate_door_placement(confirmation.get('placement'))
        except ValueError:
            pass
        else:
            return {key: placement[key] for key in ('heading_deg', 'lateral_offset_mm')}, 'saved_confirmation'
    suggestion = {}
    for old, new, minimum, maximum in (
        ('door_heading_deg', 'heading_deg', 0, 360),
        ('door_lateral_offset_mm', 'lateral_offset_mm', -65535, 65535),
    ):
        value = binding.get(old)
        if (type(value) in (int, float) and math.isfinite(value)
                and minimum <= value <= maximum and (new != 'heading_deg' or value < 360)):
            suggestion[new] = float(value)
    return (suggestion, 'legacy_configuration') if suggestion else (None, None)


async def async_read_entity_status(entity: Any) -> tuple[str, Any]:
    status = entity._status_trait
    await async_read_status(entity.coordinator, status)
    state = str(getattr(status.state, 'name', status.state))
    flag = status.current_map
    observer = getattr(entity.coordinator, 'observe_live_status', None)
    if observer is not None:
        observer()
    else:
        get_candidates(entity.coordinator).observe_status(state, flag)
    return state, flag


async def async_prepare_candidate(entity: Any, context: dict, generation: int) -> None:
    """Read one fresh raw GET_MAP_V1 frame while docked; never substitute charger."""
    from roborock.roborock_typing import RoborockCommand

    candidates = get_candidates(entity.coordinator)
    preview = context['door_sweep']
    preview.update(parked_candidate=None, parked_candidate_reason=None,
                   image_data_url=None, map_reference_reason=None)
    try:
        if preview.get('source_available') is not True or map_reserved(entity.coordinator):
            raise ValueError('map_source_unverified')
        async with asyncio.timeout(10):
            state, flag = await async_read_entity_status(entity)
            if state not in DOCKED:
                raise ValueError('geometry_calibration_requires_docked')
            if flag is None or flag != context['current_map']['flag']:
                raise ValueError('preview_changed')
            if candidates.generation != generation:
                raise ValueError('parked_candidate_changed')
            candidates.map_flag = flag
            binding = binding_for(entity)
            validate_binding(binding)
            api = entity.coordinator.properties_api
            map_added_at = saved_map_added_at(api, flag)
            trait = api.map_content
            async with service_map_slot(entity.coordinator) as available:
                if not available or candidates.generation != generation:
                    raise ValueError('map_source_unverified')
                response = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)
            if map_reserved(entity.coordinator):
                raise ValueError('map_source_unverified')
            if not isinstance(response, bytes):
                raise ValueError('position_unverifiable')
            converter = copy.deepcopy(trait.converter)
            parsed = await converter.async_parse_map_content(response)
            data = parsed.map_data
            if map_reserved(entity.coordinator):
                raise ValueError('map_source_unverified')
            state_after, flag_after = await async_read_entity_status(entity)
            if state_after not in DOCKED:
                raise ValueError('geometry_calibration_requires_docked')
            if (map_reserved(entity.coordinator) or candidates.generation != generation or flag != flag_after
                    or map_added_at != saved_map_added_at(api, flag)
                    or physical_binding_identity(binding) != physical_binding_identity(binding_for(entity))):
                raise ValueError('parked_candidate_changed')
            point = getattr(data, 'vacuum_position', None)
            x, y = getattr(point, 'x', None), getattr(point, 'y', None)
            if not all(type(n) in (int, float) and math.isfinite(n) for n in (x, y)):
                raise ValueError('position_unverifiable')
            dock = read_dock_position(data)
            if dock is None:
                raise ValueError('dock_position_unavailable')
            raw_robot, raw_dock = read_departure_positions(response)
            if raw_robot != (x, y) or raw_dock != (dock['x'], dock['y']):
                raise ValueError('position_unverifiable')
            if math.hypot(x - dock['x'], y - dock['y']) > DEFAULT_DOCK_TOLERANCE:
                raise ValueError('parked_candidate_too_far')
            image = getattr(data, 'image', None)
            preview_inputs = dict(
                binding=binding, duid=entity.coordinator.duid, map_flag=flag,
                map_data=data, image_entity_id=preview['image_entity_id'],
                calibration=data.calibration(), image_meta=None if image is None else image.as_dict(),
                source_verified=True, zone=None,
            )
            candidate = {'id': uuid4().hex, 'x': float(x), 'y': float(y), 'source': 'robot_position'}
            image_data_url = _image_data_url(getattr(parsed, 'image_content', None))
            try:
                walls = build_fixed_wall_reference(response, candidate)
            except ValueError as err:
                preview['map_reference_reason'] = str(err)
            else:
                preview_inputs['map_reference'] = {
                    'map_flag': flag, 'map_added_at': map_added_at, 'walls': walls,
                }
            candidates.pending = {
                'candidate': candidate,
                'created': candidates.clock(),
                'captured_at': datetime.now(UTC),
                'map_added_at': map_added_at,
                'binding_identity': physical_binding_identity(binding),
                'binding': binding,
                'duid': entity.coordinator.duid,
                'map_flag': flag,
                'image_entity_id': preview['image_entity_id'],
                'preview_inputs': preview_inputs,
                'image_data_url': image_data_url,
                'wall_reference_source': response,
            }
            preview['parked_candidate'] = dict(candidate)
            preview['image_data_url'] = image_data_url
    except TimeoutError:
        preview['parked_candidate_reason'] = 'position_timeout'
    except ValueError as err:
        known = {'geometry_unconfirmed', 'map_source_unverified', 'zone_does_not_cover_sweep',
                 'geometry_calibration_requires_docked', 'preview_changed', 'parked_candidate_changed',
                 'position_unverifiable', 'dock_position_unavailable', 'parked_candidate_too_far'}
        preview['parked_candidate_reason'] = str(err) if str(err) in known else 'position_unverifiable'
    except Exception as err:
        _LOGGER.warning('Parked map candidate read failed for %s: %s', entity.coordinator.duid, err)
        preview['parked_candidate_reason'] = 'position_unverifiable'


def validate_candidate_identity(entity: Any, candidate_id: str, context: dict) -> dict:
    """Check the common lease before applying either wall-reference policy."""
    candidates = get_candidates(entity.coordinator)
    status = entity._status_trait
    state, flag = str(getattr(status.state, 'name', status.state)), status.current_map
    candidates.observe_status(state, flag)
    if state not in DOCKED:
        raise ValueError('geometry_calibration_requires_docked')
    record = candidates.require(candidate_id)
    preview = context['door_sweep']
    if (map_reserved(entity.coordinator) or record['duid'] != entity.coordinator.duid
            or record['map_flag'] != flag
            or record['binding_identity'] != physical_binding_identity(binding_for(entity))
            or preview.get('source_available') is not True
            or record['image_entity_id'] != preview.get('image_entity_id')):
        candidates.begin()
        raise ValueError('parked_candidate_changed')
    return record


def validate_candidate(entity: Any, candidate_id: str, context: dict) -> dict:
    record = validate_candidate_identity(entity, candidate_id, context)
    reference = record['preview_inputs'].get('map_reference')
    if reference is not None:
        api = entity.coordinator.properties_api
        try:
            require_matching_map_reference(reference, getattr(api.map_content, 'raw_api_response', None),
                                           record['map_flag'], saved_map_added_at(api, record['map_flag']))
        except ValueError as err:
            get_candidates(entity.coordinator).begin()
            raise ValueError('parked_candidate_changed') from err
    return record


def prepare_preview(entity: Any, candidate_id: str, context: dict,
                    *, heading_deg: float, lateral_offset_mm: float,
                    alignment_confirmed: bool) -> dict:
    """Compute a door-sweep preview bound to the current parked candidate."""
    candidates = get_candidates(entity.coordinator)
    record = validate_candidate(entity, candidate_id, context)
    if alignment_confirmed is not True:
        raise ValueError('alignment_confirmation_required')
    if (type(heading_deg) not in (int, float) or not math.isfinite(heading_deg)
            or not 0 <= heading_deg < 360
            or type(lateral_offset_mm) not in (int, float)
            or not math.isfinite(lateral_offset_mm) or abs(lateral_offset_mm) > 65535):
        raise ValueError('invalid_door_placement')
    placement = {'heading_deg': float(heading_deg),
                 'lateral_offset_mm': float(lateral_offset_mm), 'alignment_confirmed': True}
    point = {key: record['candidate'][key] for key in ('x', 'y')}
    preview = build_preview(**record['preview_inputs'], parked_position=point,
                            placement=placement, bind_coordinates=True)
    preview.update(
        parked_candidate=dict(record['candidate']),
        placement=placement,
        parameters=copy.deepcopy(record['binding']),
        image_data_url=record.get('image_data_url'),
    )
    if preview.get('can_confirm') is True:
        candidates.last_preview = copy.deepcopy({
            'candidate_id': candidate_id,
            'generation': candidates.generation,
            'preview': preview,
            'parked_position': point,
            'placement': placement,
            'wall_reference_source': record.get('wall_reference_source'),
        })
    else:
        candidates.last_preview = None
    return preview


def validate_preview_for_confirm(entity: Any, candidate_id: str, context: dict) -> dict:
    """Revalidate the parked candidate and its latest preview before atomic save."""
    record = validate_candidate(entity, candidate_id, context)
    candidates = get_candidates(entity.coordinator)
    saved = candidates.last_preview
    if (saved is None or saved['candidate_id'] != candidate_id
            or saved['generation'] != candidates.generation):
        raise ValueError('preview_changed')
    if record['preview_inputs'].get('map_reference') != saved['preview'].get('map_reference'):
        candidates.begin()
        raise ValueError('parked_candidate_changed')
    return saved
