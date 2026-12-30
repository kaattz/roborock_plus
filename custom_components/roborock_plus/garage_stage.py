"""Validate a complete, immutable-to-the-caller stage before opening the door."""
from copy import deepcopy

from .garage_door import GarageControlError

_REQUIRED = {'set_custom_mode', 'set_water_box_custom_mode', 'set_mop_mode'}
_REPEAT = 'set_clean_repeat_times'


def _positive(value):
    return type(value) is int and value > 0


def _parameters(command, params):
    if command == 'app_start':
        return params is None
    if not isinstance(params, list) or not params:
        return False
    if command == 'app_zoned_clean':
        return all(isinstance(zone, list) and len(zone) == 5
                   and all(type(v) is int for v in zone) and _positive(zone[-1]) for zone in params)
    if command != 'app_segment_clean':
        return False
    if all(_positive(v) for v in params):
        return True
    return all(isinstance(item, dict) and isinstance(item.get('segments'), list)
               and item['segments'] and all(_positive(v) for v in item['segments'])
               and _positive(item.get('repeat', 1)) for item in params)


def validate_stage(stage, default_timeout):
    if not isinstance(stage, dict) or stage.keys() - {'command', 'params', 'settings', 'timeout_minutes'}:
        raise GarageControlError('invalid_stage')
    command, settings = stage.get('command'), stage.get('settings')
    timeout = stage.get('timeout_minutes', default_timeout)
    if (not _parameters(command, stage.get('params')) or not isinstance(settings, list)
            or type(timeout) not in (float, int) or not 1 <= timeout <= 720):
        raise GarageControlError('invalid_stage')
    seen = set()
    for item in settings:
        if not isinstance(item, dict) or item.keys() != {'command', 'params'}:
            raise GarageControlError('invalid_stage')
        name, args = item['command'], item['params']
        if not isinstance(name, str) or name in seen or name not in _REQUIRED | {_REPEAT}:
            raise GarageControlError('invalid_stage')
        seen.add(name)
        if name == _REPEAT:
            if not isinstance(args, dict) or args.keys() != {'repeat'} or not _positive(args['repeat']):
                raise GarageControlError('invalid_stage')
        elif not isinstance(args, list) or len(args) != 1 or type(args[0]) is not int:
            raise GarageControlError('invalid_stage')
    if not _REQUIRED <= seen or (command == 'app_start' and _REPEAT not in seen):
        raise GarageControlError('invalid_stage')
    return command, deepcopy(stage.get('params')), deepcopy(settings), timeout * 60
