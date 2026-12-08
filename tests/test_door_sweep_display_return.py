"""Replay a saved T20 approval while the same native V1 map is re-rendered."""

import asyncio
from struct import pack
from types import SimpleNamespace

import pytest
from vacuum_map_parser_base.config.color import ColorsPalette
from vacuum_map_parser_base.config.image_config import ImageConfig
from vacuum_map_parser_base.config.size import Sizes
from vacuum_map_parser_roborock.map_data_parser import RoborockMapDataParser

from test_door_sweep_map_reference import WALLS, frame, image_block, position_block
from test_door_sweep_reference_flow import map_info
from test_garage_post_pause_map import setup, confirm_map
from _garage_pkg.garage_door import GarageControlError


# T20's committed hashes for this fixture, using the shipped scale 4 and rotation 0.
LEGACY_SOURCE = '44432f23b67d65bd38e8caf46b6cd6e4a16035f0f54cc8c5011966bb438e8fe4'
LEGACY_APPROVAL = '80342ec05c994181ceb13815c5791e809359ee2028b922effe2473a341c82257'


def raw_frame(*, point=27500, y=25500, extra_positions=(), charger=25500, index=1, left=445):
    walls = {(x + 510, y + 510) for x, y in WALLS}
    return frame(
        image_block(walls, left=left, top=445, width=131, height=131),
        pack('<HHIiii', 1, 8, 12, charger, 25500, 0),
        position_block(8, (point, y, 0)),
        *(position_block(8, (*xy, 0)) for xy in extra_positions),
        index=index,
    )


def render(raw, scale, rotation):
    parser = RoborockMapDataParser(
        ColorsPalette(), Sizes(), [], ImageConfig(scale=scale, rotate=rotation), [])
    return parser.parse(raw)


def confirmed_rig(monkeypatch):
    state = setup(monkeypatch)
    map_info(state.runtime.coordinator.properties_api)
    raw = raw_frame(point=25500)
    parked = {'x': 25500, 'y': 25500}
    zone = SimpleNamespace(min_x=22500, max_x=28500, min_y=22500, max_y=28500)
    state.runtime._zone_provider = lambda: zone
    confirm_map(state, raw, render(raw, 4, 0), (parked['x'], parked['y']))
    return state


def use_map(state, raw, scale, rotation):
    state.response_bytes = state.trait.raw_api_response = raw
    state.trait.map_data = render(raw, scale, rotation)
    state.response_map = render(raw, scale, rotation)


@pytest.mark.parametrize('manual', [False, True], ids=['automatic', 'manual'])
@pytest.mark.parametrize(('x', 'y', 'extra', 'valid'), [
    (22249, 25500, (), False), (28800, 25500, (), False),
    (27500, 22249, (), False), (27500, 28800, (), False),
    (26600, 25500, ((27500, 25500),), False),
    (27500, 25500, ((26600, 25500),), False),
    (22250, 25500, (), True), (27500, 28799, (), True),
], ids=['left', 'right', 'bottom', 'top', 'danger-then-clear', 'clear-then-danger',
        'first-column', 'last-row'])
def test_return_verifies_positions_in_its_own_raw_frame(monkeypatch, manual, x, y, extra, valid):
    state = confirmed_rig(monkeypatch)
    use_map(state, raw_frame(), 2, 90)  # A good cached position cannot authorize the reply.
    raw = raw_frame(point=x, y=y, extra_positions=extra)
    state.response_bytes = raw
    state.response_map = render(raw, 2, 90)
    runtime = state.runtime
    alerts = []
    runtime.hass.bus.async_fire = lambda event, data: alerts.append(data)

    async def run():
        if manual:
            await runtime.async_send('app_charge', lambda: state.robot.send('app_charge'))
        else:
            await runtime._handle_return()

    if manual and not valid:
        with pytest.raises(GarageControlError, match='position_unverifiable'):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert len(state.calls) == 1
    if valid:
        command = 'app_charge' if manual else 'app_resume'
        assert state.robot.events == ['robot:app_pause', 'open_cover', f'robot:{command}']
        assert not runtime.controller.held_at_door
        return

    asyncio.run(runtime._sequence_step(manual_only=False))
    assert state.robot.events == ['robot:app_pause']
    assert state.robot.state == 'paused'
    assert runtime.controller.held_at_door
    assert runtime.controller.last_error == 'position_unverifiable'
    assert [(a['reason'], a['active']) for a in alerts] == [('position_unverifiable', True)]


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('change', ['safe', 'danger', 'cached_drift', 'response_drift', 'opening_drift'])
def test_new_confirmation_checks_each_return_sample(monkeypatch, change, manual):
    state = confirmed_rig(monkeypatch)
    runtime = state.runtime
    raw = raw_frame(point=26600 if change == 'danger' else 27500)
    use_map(state, raw, 3, 270)
    drift = raw_frame(charger=25600)
    if change == 'cached_drift':
        state.trait.map_data = render(drift, 3, 270)
        state.trait.raw_api_response = drift
    elif change == 'response_drift':
        state.response_bytes = drift
        state.response_map = render(drift, 3, 270)
    elif change == 'opening_drift':
        move = runtime.controller.move_door

        async def change_before_resume(direction):
            await move(direction)
            use_map(state, drift, 3, 270)

        runtime.controller.move_door = change_before_resume
    if manual:
        command = runtime.async_send("app_charge", lambda: state.robot.send("app_charge"))
        if change == "danger":
            with pytest.raises(GarageControlError, match="robot_in_door_sweep"):
                asyncio.run(command)
        else:
            asyncio.run(command)
    else:
        asyncio.run(runtime._handle_return())
    assert len(state.calls) == 1
    if change == 'danger':
        assert runtime.controller.held_at_door
        assert runtime.controller.last_error == 'robot_in_door_sweep'
        assert state.robot.events == ['robot:app_pause']
    else:
        command = "robot:app_charge" if manual else "robot:app_resume"
        assert state.robot.events == ['robot:app_pause', 'open_cover', command]
        assert not runtime.controller.held_at_door


@pytest.mark.parametrize(('scale', 'rotation', 'point'), [
    (4, 0, 27500), (2, 0, 27500), (2, 90, 27500), (2, 90, 26600),
])
def test_legacy_approval_requires_once_off_review(monkeypatch, scale, rotation, point):
    state = confirmed_rig(monkeypatch)
    for key in ('passage_reference_version', 'reviewed_dock', 'coordinate_revision'):
        state.record.pop(key, None)
    state.record.update(source_revision=LEGACY_SOURCE, revision=LEGACY_APPROVAL)
    use_map(state, raw_frame(point=point), scale, rotation)
    asyncio.run(state.runtime._handle_return())
    assert state.robot.events == ['robot:app_pause']
    assert state.runtime.controller.last_error == 'door_reference_review_required'


def test_display_refresh_during_pause_and_open_keeps_the_same_approval(monkeypatch):
    state = confirmed_rig(monkeypatch)
    raw = raw_frame()
    use_map(state, raw, 4, 0)

    async def change_response_rendering():
        state.response_map = render(raw, 2, 90)

    move = state.runtime.controller.move_door

    async def change_cached_rendering(direction):
        await move(direction)
        state.trait.map_data = render(raw, 2, 270)

    state.before_response = change_response_rendering
    state.runtime.controller.move_door = change_cached_rendering
    asyncio.run(state.runtime._handle_return())
    assert len(state.calls) == 1
    assert state.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('crop_at', ['before', 'reply', 'opening'])
def test_return_uses_native_walls_and_position_across_crop_and_dock_drift(monkeypatch, manual, crop_at):
    state = confirmed_rig(monkeypatch)
    runtime = state.runtime
    raw = raw_frame()
    cropped = raw_frame(left=446, charger=25400)
    use_map(state, cropped if crop_at == 'before' else raw, 4, 0)
    if crop_at == 'reply':
        state.response_bytes = cropped
        state.response_map = render(cropped, 2, 90)
    elif crop_at == 'opening':
        move = runtime.controller.move_door

        async def refresh_after_open(direction):
            await move(direction)
            use_map(state, cropped, 2, 90)

        runtime.controller.move_door = refresh_after_open

    if manual:
        asyncio.run(runtime.async_send('app_charge', lambda: state.robot.send('app_charge')))
    else:
        asyncio.run(runtime._handle_return())

    assert state.robot.events == [
        'robot:app_pause', 'open_cover', 'robot:app_charge' if manual else 'robot:app_resume',
    ]
    assert len(state.calls) == 1
    assert not runtime.controller.held_at_door


@pytest.mark.parametrize('manual', [False, True])
def test_crop_that_removes_reference_walls_cannot_authorize_return(monkeypatch, manual):
    state = confirmed_rig(monkeypatch)
    use_map(state, raw_frame(), 4, 0)
    state.response_bytes = raw_frame(left=485)
    runtime = state.runtime
    if manual:
        with pytest.raises(GarageControlError, match='map_reference_coverage_unverified'):
            asyncio.run(runtime.async_send('app_charge', lambda: state.robot.send('app_charge')))
    else:
        asyncio.run(runtime._handle_return())
    assert state.robot.events == ['robot:app_pause']
    assert runtime.controller.last_error == 'map_reference_coverage_unverified'


@pytest.mark.parametrize('change', ['charger', 'map_index', 'crop', 'calibration'])
def test_preview_checks_calibration_and_ignores_display_drift(monkeypatch, change):
    from _garage_pkg.door_sweep_context import build_preview
    state = confirmed_rig(monkeypatch)
    raw = raw_frame(charger=25551 if change == 'charger' else 25500,
                    index=2 if change == 'map_index' else 1,
                    left=446 if change == 'crop' else 445)
    use_map(state, raw, 2, 90)
    calibration = state.trait.map_data.calibration()
    if change == 'calibration':
        calibration = []
    result = build_preview(
        binding=state.runtime.binding, duid='robot', map_flag=0,
        map_data=state.trait.map_data, image_entity_id='image.robot',
        calibration=calibration, image_meta=state.trait.map_data.image.as_dict(),
        source_verified=True, zone=state.runtime._zone_provider(),
        confirmation=state.record,
    )
    if change == 'calibration':
        assert not result['confirmed']
        assert result['reason'] == 'map_calibration_unverified'
    else:
        assert result['confirmed']
