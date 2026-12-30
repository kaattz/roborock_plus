"""Replay return-trip failures in an isolated copy, one mutant per pytest run.

2026-11-08 14:33:16: a return was mistaken for a departure and the door shut.
14:33:50: a failed release was missed. Departure no longer pauses and resumes
the robot. Test both release defects where resume still exists (return), plus
the equivalent false success after an aborted departure close.
"""

from mutation_check_door_sweep import Mutation, main

DOOR = "garage_door.py"
RUNTIME = "garage_runtime.py"
TRIP = "tests/test_garage_return_trip.py::test_"
RESUME = "tests/test_garage_resume_recheck.py::test_"
CHARGE = "tests/test_garage_charge_command.py::test_"

# When two guards independently prevent the same action, remove both in
# the same isolated mutant. Only a real assertion failure counts as caught.
MUTATIONS = (
    Mutation(
        '14:33:16: a return can be closed out by the departure rule', 'garage_close_flow.py',
        'or self.is_on_the_way_back() or not self.task_in_progress',
        'or not self.task_in_progress',
        (TRIP + 'latched_return_blocks_even_two_clear_cleaning_frames',),
        also=(
            ('if (not self.robot_outside() or self.is_on_the_way_back()', 'if (not self.robot_outside()'),
            ('if moving and (self.is_on_the_way_back()', 'if moving and (False'),
        ),
    ),
    Mutation(
        'a mid-task dock visit is mistaken for a completed return', DOOR,
        'return bool(self.robot_docked() and self.task_running())',
        'return False',
        (TRIP + 'a_mid_task_dock_visit_is_excluded_too',),
    ),
    Mutation(
        'a return leaves the phase looking like a departed clean', 'garage_return_flow.py',
        "self.phase = 'resuming_return'",
        "self.phase = 'outside'",
        (TRIP + 'a_return_does_not_leave_the_phase_looking_like_an_exit',),
    ),
    Mutation(
        '14:33:50: a failed release is swallowed', 'garage_return_flow.py',
        '        result = await resume()\n',
        '        try:\n'
        '            result = await resume()\n'
        '        except Exception:\n'
        '            return\n',
        (RESUME + 'successful_resume_with_paused_refresh_needs_independent_status',),
    ),
    Mutation(
        'resume is called successful while the robot is still paused', 'garage_return_flow.py',
        "raise GarageControlError('resume_not_observed')",
        'return',
        (TRIP + 'failed_or_unconfirmed_resume_is_held_even_after_open',),
    ),
    Mutation(
        'a failed close is reported as a successful departure', 'garage_close_flow.py',
        '        await self.close_door(departure=True, pause=pause)\n',
        '        try:\n'
        '            await self.close_door(departure=True, pause=pause)\n'
        '        except GarageControlError:\n'
        '            self.held_at_door = False\n'
        '            self.last_error = None\n',
        (TRIP + 'return_during_departure_close_aborts_stops_door_and_pauses',),
    ),
    Mutation(
        'app_charge bypasses passage checks', RUNTIME,
        'return await self._request_manual_return(send)',
        'return await send()',
        (CHARGE + 'a_working_robot_outside_is_paused_then_let_in',),
    ),
    Mutation(
        'the robot is not paused before the door opens', RUNTIME,
        '        await controller.pause_for_passage(self.pause_return_robot)\n',
        '',
        (CHARGE + 'a_working_robot_outside_is_paused_then_let_in',),
    ),
    Mutation(
        'a door that will not open does not stop the command', RUNTIME,
        '                response = await self._send_charge(send, epoch)\n',
        '                try:\n'
        '                    response = await self._send_charge(send, epoch)\n'
        '                except GarageControlError:\n'
        '                    return await send()\n',
        (CHARGE + 'feedback_loss_during_charge_rpc_pauses_before_the_rpc_returns',),
    ),
    Mutation(
        'manual return opens the door even for a docked robot', RUNTIME,
        'if controller.robot_docked() and (not self._passage_lock.locked() or controller.task_running()):',
        'if False:',
        (CHARGE + 'manual_return_revokes_clean_waiting_for_the_door',),
        also=(
            ("if controller.robot_docked():\n                    _LOGGER.info('Manual return skipped:", "if False:\n                    _LOGGER.info('Manual return skipped:"),
        ),
    ),
    Mutation(
        'resumed without a confirmed pause', 'garage_return_flow.py',
        '        await self.pause_for_passage(pause)\n',
        '        try:\n'
        '            await self.pause_for_passage(pause)\n'
        '        except GarageControlError:\n'
        '            await resume()\n'
        '            raise\n',
        (TRIP + 'a_pause_that_never_arrives_neither_opens_nor_resumes',),
    ),
    Mutation(
        'the door moves without a confirmed pause', 'garage_return_flow.py',
        '        if not confirmed:\n',
        '        if not confirmed:\n'
        "            await self.move_door('open')\n",
        (TRIP + 'a_pause_that_never_arrives_neither_opens_nor_resumes',),
    ),
    Mutation(
        '15:19:49: the pause is read once instead of waited for', 'garage_return_flow.py',
        'for _ in range(max_reads):',
        'for _ in range(1):',
        (TRIP + 'the_pause_is_waited_for_rather_than_read_once',),
    ),
    Mutation(
        '16:16 loop: the latch is ignored, the snapshot decides', DOOR,
        'if self.return_in_progress and not self.return_completed:',
        'if False:',
        (TRIP + 'the_pause_this_integration_commands_does_not_unlatch_the_return',),
    ),
    Mutation(
        'the latch is never released, so the door can never shut', DOOR,
        'if self.robot_docked():\n'
        '                self.note_return_completed()',
        'if False:\n'
        '                self.note_return_completed()',
        (TRIP + 'the_latch_is_released_once_the_robot_is_on_its_dock',),
    ),
    Mutation(
        'already open skips the automatic pause', 'garage_return_flow.py',
        'if self.held_at_door or not self.is_returning():',
        'if self.open_confirmed() or self.held_at_door or not self.is_returning():',
        (TRIP + 'every_trip_reopens_once_even_if_open',),
    ),
    Mutation(
        'already open skips the new command', 'garage_return_flow.py',
        '    await self.open_door(continuing_return=True)',
        '    if not already_open:\n'
        '        await self.open_door(continuing_return=True)',
        (TRIP + 'every_trip_reopens_once_even_if_open',),
    ),
    Mutation(
        'automatic return resumes before the pause settles', DOOR,
        'RETURN_RESUME_SETTLE_SECONDS = 2.0',
        'RETURN_RESUME_SETTLE_SECONDS = 0.0',
        (RESUME + 'automatic_resume_requires_continuous_pause_then_fresh_confirmation',),
    ),
    Mutation(
        'restored feedback revives a revoked resume permission', 'garage_return_flow.py',
        'self._watch_open_before_resume = automatic',
        'self._watch_open_before_resume = False',
        (RESUME + 'automatic_resume_requires_continuous_pause_then_fresh_confirmation',),
    ),
    Mutation(
        'time alone overrides a closed cover', DOOR,
        'if self._cover_moving or self._cover_closed or',
        'if self._cover_moving or',
        (CHARGE + 'manual_timed_return_requires_new_open_and_full_travel[closed]',),
    ),
    Mutation(
        'command acknowledgement substitutes for full travel', DOOR,
        "and self.state.direction == 'open' and self.state.passage_allowed is True",
        '',
        (CHARGE + 'manual_timed_return_requires_new_open_and_full_travel[None]',),
    ),
    Mutation(
        'late confirmation after timeout', DOOR,
        'if self.clock() >= deadline:\n'
        "                raise GarageControlError('open_not_confirmed')",
        'if self.clock() >= deadline and not self.return_open():\n'
        "                raise GarageControlError('open_not_confirmed')",
        (CHARGE + 'manual_timed_return_requires_new_open_and_full_travel[timeout]',),
    ),
    Mutation(
        'ignore feedback loss after release', DOOR,
        'if self._return_dispatch is not None and not self.return_open():',
        'if False:',
        (TRIP + 'loss_after_release_pauses_once_and_holds',),
    ),
    Mutation(
        'repeated docking reports trigger a new pause', 'garage_return_flow.py',
        'if self._return_dispatch is not None:\n'
        '        await self.check_return_watch(pause)',
        'if False:\n'
        '        await self.check_return_watch(pause)',
        (TRIP + 'every_trip_reopens_once_even_if_open',),
    ),
    Mutation(
        'ignore a return push during closing', DOOR,
        'if self._closing and state in RETURNING_STATES:',
        'if False:',
        (TRIP + 'close_push_triggers_pause_before_stop_acknowledgement',),
    ),
    Mutation(
        'reissue a resume with unknown delivery', RUNTIME,
        '        return await self._recheck_resume(dispatch, reason)',
        "        await self.async_control_command('app_resume', refresh=False)\n"
        '        return await self._recheck_resume(dispatch, reason)',
        (RESUME + 'resume_can_recover_one_status_timeout_without_reissuing',),
    ),
    Mutation(
        'ignore a floor change during resume recovery', RUNTIME,
        'if type(controller.robot.map_flag) is not int or controller.robot.map_flag != controller.pause_map:',
        'if False:',
        (RESUME + 'failed_resume_never_accepts_invalid_confirmation',),
    ),
    Mutation(
        'accept an expired independent resume sample', DOOR,
        'and self.utc() - sample <= resume_status.max_age',
        '',
        (RESUME + 'failed_resume_never_accepts_invalid_confirmation',),
    ),
    Mutation(
        'trust paused refresh without polling', RUNTIME,
        "if current.get('state') != 'paused':",
        'if True:',
        (RESUME + 'successful_resume_with_paused_refresh_needs_independent_status',),
    ),
    Mutation(
        'lose the recovery status on a single timeout', RUNTIME,
        'if (expired() or self._closed or self._manual_return_pending',
        'if (True or self._closed or self._manual_return_pending',
        (RESUME + 'resume_can_recover_one_status_timeout_without_reissuing',),
    ),
)


if __name__ == '__main__':
    raise SystemExit(main(MUTATIONS))
