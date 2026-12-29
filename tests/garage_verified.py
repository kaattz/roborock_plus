"""Simulated independent motion, brake and timing evidence for positive replays."""
from datetime import UTC, datetime
import time

import garage_pkg_loader  # noqa: F401
from _garage_pkg.garage_close import CloseProtection
from _garage_pkg.v1_map_position import GaragePositionSample


def publish_frame(coordinator, frame: GaragePositionSample) -> None:
    """Publish a frame paired with this replay's status poll, never a later poll."""
    status = coordinator.garage_status_sample
    assert frame.duid == coordinator.duid
    assert frame.state == status['state']
    assert frame.requested_at == status['request_started_at']
    assert frame.completed_at == status['sampled_at']
    assert frame.requested_at <= frame.completed_at
    assert status.get('map_flag', frame.map_flag) == frame.map_flag
    status['map_flag'] = frame.map_flag
    coordinator.last_map_position_update = frame.completed_at
    coordinator.garage_position_sample = frame
    if not hasattr(coordinator, 'garage_departure_map_ready'):
        coordinator.garage_departure_map_ready = True


def allow_close(controller, *, moving=None, held=lambda: False,
                verified=lambda: True, age=20, uncertainty=1):
    async def stop():
        pass

    if controller.stop_door is None:
        controller.stop_door = stop
    if moving is None:
        moving = lambda: controller.phase == 'closing'
    controller.close_protection = CloseProtection(
        reserve_mm=600, max_speed_mm_s=600 / (age + 2), sensor_lag_s=1,
        reaction_s=1, uncertainty_mm=uncertainty, verified=verified, moving=moving, held=held)


def replay_departure(controller, elapsed):
    """Replay one map frame per scripted status ID, never per refresh."""
    observe = controller.robot_observation
    origin = int(time.time())
    previous = frame = status = None
    controller.task_in_progress = True
    controller.utc = lambda: time.time() + elapsed()

    def read():
        nonlocal previous, frame, status
        robot = observe()
        if robot.sample_id != previous:
            previous = robot.sample_id
            status = controller.utc()
            when = datetime.fromtimestamp(origin + elapsed(), UTC)
            index = 1 if frame is None else frame.request_id + 1
            frame = GaragePositionSample(
                index, when, when, f'frame-{index}', 'test-robot', 0, robot.state,
                getattr(robot, 'x', 25696.0), getattr(robot, 'y', 26500.0), 25696.0, 24500.0,
            )
        robot.position_sample = frame
        robot.departure_map_ready = True
        robot.x, robot.y, robot.map_flag = frame.x, frame.y, frame.map_flag
        robot.sample_id = robot.sample_started_utc = robot.sample_utc = status
        return robot

    controller.robot_observation = read
