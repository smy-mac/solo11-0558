import json
import re
from fractions import Fraction


class InputError(ValueError):
    pass


class Conflict(ValueError):
    pass


MODES = ('joint', 'drive', 'wave', 'egress')
COMMANDS = ('HOLD', 'OPEN', 'CLOSE', 'RELEASE', 'MANUAL_OPEN', 'MANUAL_CLOSE', 'VERIFY')
COMMON = dict(scene_id='id', event_id='id', expected_revision=(0, None), tick=(0, 120))
POSITION = dict(left_mm=(0, 600), right_mm=(0, 600))
MOTOR = dict(powered=bool, command=COMMANDS, beam=bool)
PRESSURE = dict(pressure_pa=(-2000, 2000))
GROUP_FIELDS = {
    'seed': dict(**POSITION, left_speed=(1, 600), right_speed=(1, 600), locked=bool),
    'joint': dict(**MOTOR, pulse_pa=(-1000, 1000), gap=bool),
    'wave': dict(pulse_pa=(-1000, 1000)),
    'drive': dict(**MOTOR, **PRESSURE, gap_clear=bool),
    'egress': dict(**POSITION, **PRESSURE, isolated=bool, gap=bool),
}


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f'DUPLICATE_KEY {key}')
        result[key] = value
    return result


def load(text):
    def bad_constant(value):
        raise InputError(f'INVALID_JSON {value}')

    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=bad_constant)
    except InputError:
        raise
    except (ValueError, UnicodeError, RecursionError) as error:
        raise InputError(f'INVALID_JSON {error}') from error


def encode(value):
    if isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else str(value)
    raise TypeError(type(value).__name__)


def dump(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), default=encode)


def validate_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise InputError('INVALID_IDENTIFIER')


def fields(data, schema):
    if not isinstance(data, dict) or data.keys() != schema.keys():
        raise InputError(f'INVALID_FIELDS expected {", ".join(schema)}')
    for key, rule in schema.items():
        value = data[key]
        if rule == 'id':
            validate_id(value)
        elif rule == 'roster':
            continue
        elif rule is dict or rule is bool:
            if type(value) is not rule:
                raise InputError(f'INVALID_FIELD {key}')
        elif type(rule[0]) is int:
            low, high = rule
            if type(value) is not int or value < low or (high is not None and value > high):
                raise InputError(f'INVALID_FIELD {key}')
        elif value not in rule:
            raise InputError(f'INVALID_FIELD {key}')


def roster(entries, request):
    if request['mode'] != 'egress':
        raise InputError('ROSTER_MODE')
    if not isinstance(entries, list) or len(entries) != request['people']:
        raise InputError('ROSTER_SIZE')
    names = set()
    for item in entries:
        if not isinstance(item, dict) or set(item) != {'name', 'groups'}:
            raise InputError('ROSTER_FIELDS')
        name, groups = item['name'], item['groups']
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or name in names:
            raise InputError('ROSTER_NAME')
        names.add(name)
        if (not isinstance(groups, list) or not groups
                or any(not isinstance(group, str) or group not in request['groups'] for group in groups)
                or len(set(groups)) != len(groups)):
            raise InputError('ROSTER_GROUPS')


def validate(entry, request):
    mode = 'joint' if entry == 'step' else entry
    envelope = dict(**COMMON, groups=dict)
    if entry == 'seed':
        envelope.update(mode=MODES, people=(0, 10000))
        if 'roster' in request:
            envelope['roster'] = 'roster'
    else:
        envelope.update(stop_mm=(-600, 600))
    fields(request, envelope)
    groups = request['groups']
    if set(groups) not in ({'A'}, {'A', 'B'}):
        raise InputError('INVALID_GROUPS')
    for item in groups.values():
        fields(item, GROUP_FIELDS[mode])
        if entry == 'seed' and item['locked'] and (item['left_mm'] or item['right_mm']):
            raise InputError('LOCKED_OPEN_SEED')
    if entry == 'seed':
        if request['tick'] or request['expected_revision']:
            raise InputError('SEED_CLOCK')
        if request['people'] and request['mode'] in ('drive', 'wave'):
            raise InputError('BENCH_PEOPLE')
        if 'roster' in request:
            roster(request['roster'], request)
    elif request['tick'] == 0:
        raise InputError('TICK_SEQUENCE')
    return request['mode'] if entry == 'seed' else mode
