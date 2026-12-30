"""Replay return-trip failures in an isolated copy, one mutant per pytest run.

2026-11-08 14:33:16: a return was mistaken for a departure and the door shut.
14:33:50: a failed release was missed. Departure no longer pauses and resumes
the robot. Test both release defects where resume still exists (return), plus
the equivalent false success after an aborted departure close.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COMPONENT = REPO / "custom_components" / "roborock_plus"
DOOR = COMPONENT / "garage_door.py"
RUNTIME = COMPONENT / "garage_runtime.py"
TESTS = ["tests/test_garage_resume_recheck.py", "tests/test_garage_return_trip.py",
         "tests/test_garage_charge_command.py", "tests/test_garage_door_rules.py"]
TEST_HELPERS = ["tests/garage_pkg_loader.py", "tests/garage_verified.py",
                "tests/test_garage_stage_service.py", "tests/test_garage_runtime_behaviour.py"]
TIMEOUT_SECONDS = 120

# Each replacement must match exactly once. When two guards independently
# prevent the same action, remove both in the same isolated mutant.
MUTATIONS = [
    ("14:33:16: a return can be closed out by the departure rule", DOOR, [
        ("or self.is_on_the_way_back() or not self.task_in_progress", "or not self.task_in_progress"),
        ("if (not self.robot_outside() or self.is_on_the_way_back()", "if (not self.robot_outside()"),
        ("if moving and (self.is_on_the_way_back()", "if moving and (False"),
    ]),
    ("a mid-task dock visit is mistaken for a completed return", DOOR, [
        ("return bool(self.robot_docked() and self.task_running())", "return False"),
    ]),
    ("a return leaves the phase looking like a departed clean", DOOR, [
        ("self.phase = 'resuming_return'", "self.phase = 'outside'"),
    ]),
    ("14:33:50: a failed release is swallowed", DOOR, [
        ("            result = await resume()\n",
         "            try:\n                result = await resume()\n            except Exception:\n                return\n"),
    ]),
    ("resume is called successful while the robot is still paused", DOOR, [
        ("raise GarageControlError('resume_not_observed')", "return"),
    ]),
    ("a failed close is reported as a successful departure", DOOR, [
        ("            await self.close_door(departure=True, pause=pause)\n",
         "            try:\n                await self.close_door(departure=True, pause=pause)\n"
         "            except GarageControlError:\n                self.held_at_door = False\n"
         "                self.last_error = None\n"),
    ]),
    ("app_charge bypasses passage checks", RUNTIME, [
        ("return await self._request_manual_return(send)", "return await send()"),
    ]),
    ("the robot is not paused before the door opens", RUNTIME, [
        ("        await controller.pause_for_passage(self._pause_return_robot)\n", ""),
    ]),
    ("a door that will not open does not stop the command", RUNTIME, [
        ("                response = await self._send_charge(send, epoch)\n",
         "                try:\n                    response = await self._send_charge(send, epoch)\n"
         "                except GarageControlError:\n                    return await send()\n"),
    ]),
    ("manual return opens the door even for a docked robot", RUNTIME, [
        ("if controller.robot_docked() and (not self._passage_lock.locked() or controller.task_running()):",
         "if False:"),
        ("if controller.robot_docked():\n                    _LOGGER.info('Manual return skipped:",
         "if False:\n                    _LOGGER.info('Manual return skipped:"),
    ]),
    ("resumed without a confirmed pause", DOOR, [
        ("            await self.pause_for_passage(pause)\n",
         "            try:\n                await self.pause_for_passage(pause)\n"
         "            except GarageControlError:\n                await resume()\n                raise\n"),
    ]),
    ("the door moves without a confirmed pause", DOOR, [
        ("            if not confirmed:\n", "            if not confirmed:\n                await self.move_door('open')\n"),
    ]),
    ("15:19:49: the pause is read once instead of waited for", DOOR, [
        ("for _ in range(max_reads):", "for _ in range(1):"),
    ]),
    ("16:16 loop: the latch is ignored, the snapshot decides", DOOR, [
        ("if self.return_in_progress and not self.return_completed:", "if False:"),
    ]),
    ("the latch is never released, so the door can never shut", DOOR, [
        ("if self.robot_docked():\n                self.note_return_completed()", "if False:\n                self.note_return_completed()"),
    ]),
    ("already open skips the automatic pause", DOOR, [
        ("if self.held_at_door or not self.is_returning():", "if self.open_confirmed() or self.held_at_door or not self.is_returning():"),
    ]),
    ("already open skips the new command", DOOR, [
        ("        await self.open_door(continuing_return=True)", "        if not already_open:\n            await self.open_door(continuing_return=True)"),
    ]),
    ("automatic return resumes before the pause settles", DOOR, [
        ("RETURN_RESUME_SETTLE_SECONDS = 2.0", "RETURN_RESUME_SETTLE_SECONDS = 0.0"),
    ]),
    ("restored feedback revives a revoked resume permission", DOOR, [
        ("self._watch_open_before_resume = automatic", "self._watch_open_before_resume = False"),
    ]),
    ("time alone overrides a closed cover", DOOR, [
        ("if self._cover_moving or self._cover_closed or", "if self._cover_moving or"),
    ]),
    ("command acknowledgement substitutes for full travel", DOOR, [
        ("and self.state.direction == 'open' and self.state.passage_allowed is True", ""),
    ]),
    ("late confirmation after timeout", DOOR, [
        ("if self.clock() >= deadline:\n                raise GarageControlError('open_not_confirmed')",
         "if self.clock() >= deadline and not self.return_open():\n                raise GarageControlError('open_not_confirmed')"),
    ]),
    ("ignore feedback loss after release", DOOR, [
        ("if self._return_dispatch is not None and not self.return_open():", "if False:"),
    ]),
    ("repeated docking reports trigger a new pause", DOOR, [
        ("if self._return_dispatch is not None:\n            await self.check_return_watch(pause)", "if False:\n            await self.check_return_watch(pause)"),
    ]),
    ("ignore a return push during closing", DOOR, [
        ("if self._closing and state in RETURNING_STATES:", "if False:"),
    ]),
    ("reissue a resume with unknown delivery", RUNTIME, [
        ("        return await self._recheck_resume(dispatch, reason)",
         "        await self.async_control_command('app_resume', refresh=False)\n        return await self._recheck_resume(dispatch, reason)"),
    ]),
    ("ignore a floor change during resume recovery", RUNTIME, [
        ("if type(controller.robot.map_flag) is not int or controller.robot.map_flag != controller._pause_map:",
         "if False:"),
    ]),
    ("accept an expired independent resume sample", DOOR, [
        ("and self.utc() - sample <= resume_status.max_age", ""),
    ]),
    ("trust paused refresh without polling", RUNTIME, [
        ("if current.get('state') != 'paused':", "if True:"),
    ]),
    ("lose the recovery status on a single timeout", RUNTIME, [
        ("if (expired() or self._closed or self._manual_return_pending", "if (True or self._closed or self._manual_return_pending"),
    ]),
]


def _run_tests(workspace: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", *TESTS, "-q", "-x", "-p", "no:cacheprovider"],
        cwd=workspace, capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
    )


def main() -> int:
    caught = 0
    with tempfile.TemporaryDirectory(prefix="roborock-return-trip-") as directory:
        workspace = Path(directory)
        component = workspace / "custom_components" / "roborock_plus"
        component.mkdir(parents=True)
        (workspace / "tests").mkdir()
        for source in COMPONENT.glob("*.py"):
            shutil.copyfile(source, component / source.name)
        for test in TESTS + TEST_HELPERS:
            shutil.copyfile(REPO / test, workspace / test)
        originals = {source: (component / source.name).read_text(encoding="utf-8")
                     for source in (DOOR, RUNTIME)}
        try:
            baseline = _run_tests(workspace)
        except subprocess.TimeoutExpired:
            print("BASELINE FAILED (timed out)")
            return 1
        if baseline.returncode:
            print("BASELINE FAILED", baseline.stdout, baseline.stderr)
            return 1
        print("BASELINE PASSED", baseline.stdout.splitlines()[-1], flush=True)

        for name, source, changes in MUTATIONS:
            path = component / source.name
            mutated = originals[source]
            try:
                for old, new in changes:
                    if mutated.count(old) != 1:
                        raise ValueError(f"expected one match for {old!r}")
                    mutated = mutated.replace(old, new)
                compile(mutated, str(path), "exec")
                path.write_text(mutated, encoding="utf-8")
                result = _run_tests(workspace)
            except (SyntaxError, ValueError, subprocess.TimeoutExpired) as err:
                print(f"SETUP FAILED  {name}: {err}", flush=True)
                continue
            finally:
                path.write_text(originals[source], encoding="utf-8")
            failure = next((line for line in result.stdout.splitlines() if line.startswith("FAILED ")), None)
            if result.returncode == 1 and failure:
                print(f"CAUGHT        {name}  {failure}", flush=True)
                caught += 1
            elif result.returncode == 0:
                print(f"ESCAPED       {name}", flush=True)
            else:
                print(f"TEST ERROR    {name}", result.stdout, result.stderr, flush=True)

    print(f"{caught}/{len(MUTATIONS)} mutations caught")
    return int(caught != len(MUTATIONS))


if __name__ == "__main__":
    sys.exit(main())
