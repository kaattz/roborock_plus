"""Exercise the active-cleaning departure close flow through GarageRuntime."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace as NS

import pytest
from jinja2 import Template

from garage_automation_fixtures import load_garage_automation
import garage_pkg_loader  # noqa: F401
from _garage_pkg.garage_door import (
    DEPARTURE_CLOSE_ABORT_DISTANCE_MM,
    DEPARTURE_CLOSE_MIN_DISTANCE_MM,
    DEPARTURE_CLOSE_SETTLE_SECONDS,
)
from _garage_pkg.garage_runtime import GarageRuntime
from _garage_pkg.v1_map_position import GaragePositionSample
from garage_verified import allow_close, publish_frame

COVER = 'cover.garage'
ZONE = NS(min_x=24997.0, max_x=26069.0, min_y=27123.0, max_y=28764.0)


class DepartureRig:
    """Real GarageRuntime with controllable time, coordinates, cover stop, and robot commands."""

    def __init__(self, *, mode: str = 'after_exit', supports_stop: bool = True,
                 close_confirms: bool = True) -> None:
        self.events: list[str] = []
        self.issues: list[dict] = []
        self.opened = True
        self.closing = False
        self.stopped = False
        self.close_confirms = close_confirms
        self.supports_stop = supports_stop
        self.close_ticks = 0
        self.on_close_tick = None

        self.state = 'cleaning'
        self.docked = False
        self.x = 25696.0
        self.y = 25500.0  # 1623 mm outside ZONE.min_y (27123)
        self.trusted = True
        self.map_flag = 0
        self.now = 1000.0
        self.mono = 100.0
        self.map_updated_at = 1000.0
        self.sample_seq = 0
        self.door_sweep_confirmation = None

        self.binding = {
            'enabled': True,
            'cover_entity_id': COVER,
            'task_door_mode': mode,
            'open_source': 'contact',
            'close_source': 'contact',
            'open_contact': 'binary_sensor.open',
            'close_contact': 'binary_sensor.closed',
            'open_contact_state': 'off',
            'close_contact_state': 'off',
            'position_settle_seconds': 0,
            'contact_settle_seconds': 0,
            'handover_confirmed': True,
            'operation_timeout_seconds': 5,
            'dock_settle_seconds': 1,
        }
        self._build()

    def _build(self) -> None:
        rig = self

        class States:
            def get(self, entity_id):
                if entity_id == COVER:
                    state = 'open' if rig.opened else ('closing' if rig.closing else 'closed')
                    return NS(state=state, attributes={
                        'current_position': 100 if rig.opened else (50 if rig.closing else 0),
                        'supported_features': 15 if rig.supports_stop else 7,
                    })
                if entity_id == 'binary_sensor.open':
                    return NS(state='off' if rig.opened else 'on', attributes={})
                if entity_id == 'binary_sensor.closed':
                    closed = (not rig.opened) and (not rig.closing)
                    return NS(state='off' if closed else 'on', attributes={})
                return None

        async def async_call(domain, service, data, blocking=False, context=None):
            rig.events.append(f'{domain}:{service}')
            if service == 'close_cover':
                rig.opened = False
                rig.closing = True
                if rig.close_confirms and rig.on_close_tick is None:
                    rig.closing = False
            elif service == 'stop_cover':
                rig.stopped = True
            elif service == 'open_cover':
                rig.opened = True
                rig.closing = False

        async def send_robot(command, params=None):
            name = getattr(command, 'value', str(command))
            rig.events.append(f'robot:{name}')
            if name == 'app_pause':
                rig.before_pause = rig.state
                rig.state = 'paused'
            elif name == 'app_resume':
                rig.state = rig.before_pause
            return {'ok': True}

        class Coordinator:
            def __init__(self):
                self.duid = 'robot'
                self.duid_slug = 'robot'
                self.last_update_success = True
                self.update_interval = dt.timedelta(seconds=30)
                self.garage_status_sample = None
                self.last_map_position_update = None
                self.config_entry = NS(options={'garage_bindings': {'robot': dict(rig.binding)}}, entry_id='entry')
                self.data = NS(clean_summary=None)
                self.properties_api = NS(
                    status=NS(current_map=rig.map_flag),
                    map_content=NS(map_data=NS(charger=NS(x=25696.0, y=28439.0))),
                    command=NS(send=send_robot),
                )

            async def async_refresh(self):
                rig.publish_sample(dt_seconds=0.01)

            async def async_read_garage_status(self):
                await self.async_refresh()
                return self.garage_status_sample

            def resolve_vacuum_position(self):
                return NS(x=rig.x, y=rig.y, trusted=rig.trusted)

        self.coordinator = Coordinator()
        self.hass = NS(
            states=States(),
            services=NS(async_call=async_call),
            bus=NS(
                async_fire=lambda _, data: rig.issues.append(data),
                async_listen=lambda *a, **k: (lambda: None),
            ),
            data={},
        )
        self.runtime = GarageRuntime(
            self.hass,
            self.coordinator,
            self.binding,
            zone_provider=lambda: ZONE,
            clock=lambda: rig.mono,
            utc=lambda: rig.now,
        )
        self.runtime.controller.task_in_progress = True
        allow_close(self.runtime.controller, moving=lambda: rig.closing and not rig.stopped,
                    held=lambda: rig.stopped, verified=lambda: rig.supports_stop)
        # A straight test footprint whose edge coincides with the old zone edge.
        self.runtime._motion_geometry = lambda: ({}, NS(distance_mm=lambda x, y: max(0, ZONE.min_y - y)))

        async def fake_sleep(delay):
            rig.mono += delay
            rig.now += delay
            if rig.closing:
                rig.close_ticks += 1
                if rig.on_close_tick is not None:
                    rig.on_close_tick(rig.close_ticks)
                elif rig.close_confirms:
                    rig.closing = False

        self.runtime.controller.sleep = fake_sleep
        self.publish_sample()
        self.runtime.controller.refresh()

    def publish_sample(self, *, dt_seconds: float = 0.0, new_map: bool = True) -> None:
        self.mono += dt_seconds
        self.now = round(self.now + dt_seconds, 6)
        self.sample_seq += 1
        stamp = dt.datetime.fromtimestamp(self.now, dt.timezone.utc)
        self.coordinator.properties_api.status.current_map = self.map_flag
        self.coordinator.garage_status_sample = {
            'sampled_at': stamp,
            'request_started_at': stamp,
            'state': self.state,
            'in_cleaning': 1 if self.state in ('cleaning', 'segment_cleaning', 'zoned_cleaning', 'spot_cleaning') else 0,
            'in_returning': 1 if self.state in ('returning_home', 'docking', 'going_to_wash_the_mop') else 0,
            'map_flag': self.map_flag,
        }
        if new_map:
            self.map_updated_at = self.now
            publish_frame(self.coordinator, GaragePositionSample(
                self.sample_seq, stamp, stamp, str(self.sample_seq), 'robot', self.map_flag,
                self.state, self.x, self.y, 25696.0, 28439.0))

    async def tick(self) -> bool:
        return await self.runtime._sequence_step(False)


def test_departure_closes_without_pausing_after_15s_at_1500mm():
    rig = DepartureRig()

    async def run():
        # 1623 mm outside zone edge; first sample starts the settle clock.
        assert not await rig.tick()
        assert rig.events == []

        # 14.5 s is still short of 15.0 s.
        rig.publish_sample(dt_seconds=DEPARTURE_CLOSE_SETTLE_SECONDS - 0.5, new_map=True)
        assert not await rig.tick()
        assert rig.events == []

        # Reaching 15.0 s across distinct map samples closes directly without pause/resume.
        rig.publish_sample(dt_seconds=0.5, new_map=True)
        assert not await rig.tick()

    asyncio.run(run())
    assert rig.events == ['cover:close_cover']
    assert rig.runtime.controller.phase == 'closed_outside'
    assert rig.runtime.controller.task_in_progress is True
    assert not rig.runtime.controller.held_at_door
    assert rig.issues == []


def test_departure_waits_for_continuous_map_before_dispatch():
    rig = DepartureRig()
    rig.runtime.controller.close_protection = None
    rig.coordinator.garage_departure_map_ready = False

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=15)
        await rig.tick()
        assert not rig.events and rig.opened and not rig.issues
        rig.coordinator.garage_departure_map_ready = True
        rig.publish_sample(dt_seconds=1)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == ['cover:close_cover']


def test_departure_revokes_unstable_map_at_dispatch():
    rig = DepartureRig()
    controller = rig.runtime.controller
    original = controller.close_door

    async def lose_map_budget(**kwargs):
        rig.coordinator.garage_departure_map_ready = False
        await original(**kwargs)

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=15)
        controller.close_door = lose_map_budget
        await rig.tick()

    asyncio.run(run())
    assert rig.events == [] and rig.opened and not controller.close_interrupted


def test_hold_open_mode_never_closes_after_departure():
    rig = DepartureRig(mode='hold_open')

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=15.0, new_map=True)
        await rig.tick()
        rig.publish_sample(dt_seconds=15.0, new_map=True)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == []
    assert rig.opened is True


@pytest.mark.parametrize('state', [
    'idle', 'paused', 'washing_the_mop', 'going_to_wash_the_mop', 'returning_home', 'docking',
])
def test_non_cleaning_states_never_close_and_reset_settle_timer(state):
    rig = DepartureRig()
    expected = (['robot:app_pause', 'cover:open_cover', 'robot:app_resume']
                if state in {'going_to_wash_the_mop', 'returning_home', 'docking'} else [])

    async def run():
        # Start accumulating while cleaning far away.
        await rig.tick()
        rig.publish_sample(dt_seconds=10.0, new_map=True)
        await rig.tick()

        # Enter non-cleaning state: must not close and must reset the timer.
        rig.state = state
        rig.publish_sample(dt_seconds=6.0, new_map=True)
        await rig.tick()
        assert rig.events == expected

        # Returning to cleaning must wait a fresh 15 s.
        rig.state = 'cleaning'
        rig.publish_sample(dt_seconds=1.0, new_map=True)
        await rig.tick()
        rig.publish_sample(dt_seconds=10.0, new_map=True)
        await rig.tick()
        assert rig.events == expected

    asyncio.run(run())
    assert rig.events == expected


def test_distance_below_1500mm_never_closes_and_resets_timer():
    rig = DepartureRig()
    # 1499 mm beyond ZONE.min_y (27123) -> 25624.0
    rig.y = ZONE.min_y - (DEPARTURE_CLOSE_MIN_DISTANCE_MM - 1.0)

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=20.0, new_map=True)
        await rig.tick()
        assert rig.events == []

        # Move to exactly 1500 mm: must wait a fresh 15 s from now.
        rig.y = ZONE.min_y - DEPARTURE_CLOSE_MIN_DISTANCE_MM - 1  # 1 mm uncertainty
        rig.publish_sample(dt_seconds=1.0, new_map=True)
        await rig.tick()
        rig.publish_sample(dt_seconds=14.0, new_map=True)
        await rig.tick()
        assert rig.events == []

        rig.publish_sample(dt_seconds=1.0, new_map=True)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == ['cover:close_cover']


def test_stale_single_map_sample_cannot_satisfy_15s_settle():
    rig = DepartureRig()

    async def run():
        await rig.tick()
        # Time advances 20 s, status refreshes, but map position sample never changes.
        rig.publish_sample(dt_seconds=20.0, new_map=False)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == []


@pytest.mark.parametrize('trigger', ['returning', 'going_to_wash_the_mop', 'inside_zone', 'below_800mm'])
def test_robot_approaching_during_close_stops_door_pauses_robot_and_holds(trigger):
    rig = DepartureRig()

    def on_tick(tick_no):
        if tick_no == 1:
            if trigger == 'returning':
                rig.state = 'returning_home'
            elif trigger == 'going_to_wash_the_mop':
                rig.state = 'going_to_wash_the_mop'
            elif trigger == 'inside_zone':
                rig.y = 28000.0
            elif trigger == 'below_800mm':
                rig.y = ZONE.min_y - (DEPARTURE_CLOSE_ABORT_DISTANCE_MM - 1.0)
            rig.publish_sample(dt_seconds=0.1, new_map=True)

    rig.on_close_tick = on_tick

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=DEPARTURE_CLOSE_SETTLE_SECONDS, new_map=True)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == ['cover:close_cover', 'cover:stop_cover', 'robot:app_pause']
    assert rig.runtime.controller.held_at_door is True
    assert rig.runtime.controller.phase == 'held_at_door'
    assert rig.runtime.controller.last_error == 'close_aborted_robot_approaching'
    assert len(rig.issues) == 1
    assert rig.issues[0]['reason'] == 'close_aborted_robot_approaching'
    assert rig.issues[0]['active'] is True


def test_unconfirmed_close_holds_and_notifies_without_retrying():
    rig = DepartureRig(close_confirms=False)

    async def run():
        await rig.tick()
        rig.publish_sample(dt_seconds=DEPARTURE_CLOSE_SETTLE_SECONDS, new_map=True)
        await rig.tick()
        # A subsequent tick must not retry closing.
        rig.publish_sample(dt_seconds=20.0, new_map=True)
        await rig.tick()

    asyncio.run(run())
    assert rig.events == ['cover:close_cover', 'cover:stop_cover', 'robot:app_pause']
    assert rig.runtime.controller.held_at_door is True
    assert rig.runtime.controller.last_error == 'close_not_confirmed'
    assert len(rig.issues) == 1
    assert rig.issues[0]['reason'] == 'close_not_confirmed'


def test_confirmed_door_sweep_distance_is_used_and_wrong_floor_refuses_close(monkeypatch):
    rig = DepartureRig()

    class FakeSweep:
        def __init__(self, dist):
            self.dist = dist

        def distance_mm(self, x, y):
            return self.dist

    del rig.runtime._motion_geometry
    confirmation = {'map_reference': {'map_flag': 0}, 'reviewed_dock': {'x': 25696, 'y': 28439}}
    fake_store = NS(for_motion=lambda duid: confirmation)
    rig.runtime._passage_bindings = lambda: ()
    rig.coordinator.properties_api.map_content.raw_api_response = b'test'
    def check_floor(conf, raw):
        if conf['map_reference']['map_flag'] != rig.map_flag:
            raise ValueError('wrong floor')
    rig.runtime._require_passage_map_reference = check_floor
    from _garage_pkg import door_sweep_store
    monkeypatch.setattr(door_sweep_store, 'get_door_sweep_store', lambda hass: fake_store)

    sweep_dist = {'value': 1200.0}
    monkeypatch.setattr(rig.runtime, '_confirmed_return_sweep', lambda conf: FakeSweep(sweep_dist['value']))

    # Even though zone distance is 1623 mm, confirmed sweep distance is 1200 mm -> refuse.
    assert rig.runtime.departure_distance_mm() == pytest.approx(1200.0)

    # Wrong floor must refuse (return None).
    rig.map_flag = 2
    rig.publish_sample(dt_seconds=1.0, new_map=True)
    rig.runtime.controller.refresh()
    assert rig.runtime.departure_distance_mm() is None

    # Correct floor with sweep distance >= 1500 mm passes.
    rig.map_flag = 0
    sweep_dist['value'] = 1600.0
    rig.publish_sample(dt_seconds=1.0, new_map=True)
    rig.runtime.controller.refresh()
    assert rig.runtime.departure_distance_mm() == pytest.approx(1600.0)


@pytest.mark.parametrize('phase', ['held_at_door', 'blocked'])
@pytest.mark.parametrize(('reason', 'message'), [
    ('robot_in_danger_zone', '红框'),
    ('robot_in_the_way', '门口'),
    ('robot_in_door_sweep', '门扇活动范围'),
    ('close_not_confirmed', '未确认全闭'),
    ('close_aborted_robot_approaching', '靠近门口'),
    ('close_protection_unverified', '制动'),
    ('position_unverifiable', '位置'),
    ('position_timeout', '超时'),
    ('dock_clearance_unverified', '停靠'),
    ('close_aborted_position_lost', '失去'),
    ('close_stop_unverified', '无法确认柜门已停稳'),
    ('clean_command_not_started', '未确认清扫启动'),
    ('garage_task_active', '已有任务'),
    ('clean_command_failed', '清扫指令执行失败'),
    ('sequence_timeout', '流程超时'),
    ('open_not_confirmed', '未确认全开'),
    ('return_context_lost', '通行条件'),
    ('pause_not_confirmed', '未确认暂停'),
    ('unrecognized_error', '现场核对'),
])
def test_garage_alert_does_not_claim_unconfirmed_device_actions(phase, reason, message):
    automation = load_garage_automation('roborock_garage_issue_notify.yaml')
    template = Template(automation['actions'][0]['then'][0]['data']['message'])
    text = template.render(trigger=NS(event=NS(data={'reason': reason, 'phase': phase})))
    assert message in text
    assert reason in text and phase in text
    for unverified in ('返航已暂停', '保持暂停', '已急停', '已暂停扫地机', '点一次「回基站」'):
        assert unverified not in text


@pytest.mark.parametrize(('reason', 'action_hint'), [
    ('door_reference_review_required', '保存防撞设置'),
    ('dock_reference_drift', '基站'),
    ('map_reference_walls_changed', '墙格'),
    ('map_coordinates_changed', '坐标'),
])
def test_return_reference_alert_explains_the_blocker_without_retry(reason, action_hint):
    automation = load_garage_automation('roborock_garage_issue_notify.yaml')
    template = Template(automation['actions'][0]['then'][0]['data']['message'])
    message = template.render(trigger=NS(event=NS(data={'reason': reason, 'phase': 'held_at_door'})))
    assert action_hint in message
    assert '点一次「回基站」' not in message
    assert '机器人保持暂停' not in message
