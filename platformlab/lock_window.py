"""锁钩检查时段的查时段、订时段与续办校验。

班组从当前已提交拍起填写一张未来 2–8 拍的操作表，查单沿每条走法自己的
门位、锁况、隔离、间隙和候队状态试算整张表；订票以后，普通报拍必须仍能
守住检查拍的锁况并达到开单时承诺的撤离人数，否则整笔退回、不占实绩拍。
"""
from itertools import product

from . import engine
from .input import COMMANDS, InputError, validate_id

INSPECTION_DOOR = 'A'
HORIZON_MIN = 2
HORIZON_MAX = 8
MAX_COMMANDS = 3
PREFERENCES = ('earliest', 'flow')
SHEET_ENVELOPE = {'scene_id', 'event_id', 'expected_revision', 'tick', 'horizon',
                  'min_evacuated', 'inspection_ticks', 'ticks'}
BOOK_ENVELOPE = {'scene_id', 'event_id', 'expected_revision', 'tick',
                 'inspection_tick', 'preference'}
GROUP_SPEC_KEYS = {'pulse_pa', 'powered', 'beam', 'gap', 'commands'}
FRAME_KEYS = {'stop_mm', 'groups'}


def _int_in(value, low, high):
    return type(value) is int and low <= value and (high is None or value <= high)


def _validate_group_spec(spec):
    if not isinstance(spec, dict) or set(spec) != GROUP_SPEC_KEYS:
        raise InputError('INVALID_FIELDS')
    if not _int_in(spec['pulse_pa'], -1000, 1000):
        raise InputError('INVALID_FIELD pulse_pa')
    for key in ('powered', 'beam', 'gap'):
        if type(spec[key]) is not bool:
            raise InputError(f'INVALID_FIELD {key}')
    commands = spec['commands']
    if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_COMMANDS:
        raise InputError('INVALID_FIELD commands')
    if len(set(commands)) != len(commands) or any(command not in COMMANDS for command in commands):
        raise InputError('INVALID_FIELD commands')


def validate_sheet(request, scene_groups):
    if not isinstance(request, dict) or set(request) != SHEET_ENVELOPE:
        raise InputError('INVALID_FIELDS')
    validate_id(request['scene_id'])
    validate_id(request['event_id'])
    if not _int_in(request['expected_revision'], 0, None):
        raise InputError('INVALID_FIELD expected_revision')
    if not _int_in(request['tick'], 0, 120):
        raise InputError('TICK_SEQUENCE')
    if not _int_in(request['horizon'], HORIZON_MIN, HORIZON_MAX):
        raise InputError('INVALID_FIELD horizon')
    if not _int_in(request['min_evacuated'], 0, 10000):
        raise InputError('INVALID_FIELD min_evacuated')
    ticks = request['ticks']
    horizon = request['horizon']
    if not isinstance(ticks, list) or len(ticks) != horizon:
        raise InputError('INVALID_FIELD ticks')
    candidates = request['inspection_ticks']
    if not isinstance(candidates, list) or not candidates:
        raise InputError('INVALID_FIELD inspection_ticks')
    if len(set(candidates)) != len(candidates):
        raise InputError('INVALID_FIELD inspection_ticks')
    for position in candidates:
        if not _int_in(position, 2, horizon):
            raise InputError('INVALID_FIELD inspection_ticks')
    for frame in ticks:
        if not isinstance(frame, dict) or set(frame) != FRAME_KEYS:
            raise InputError('INVALID_FIELDS')
        if not _int_in(frame['stop_mm'], -600, 600):
            raise InputError('INVALID_FIELD stop_mm')
        groups = frame['groups']
        if not isinstance(groups, dict) or set(groups) != set(scene_groups):
            raise InputError('INVALID_GROUPS')
        for spec in groups.values():
            _validate_group_spec(spec)


def validate_booking(request):
    if not isinstance(request, dict) or not set(request) <= BOOK_ENVELOPE:
        raise InputError('INVALID_FIELDS')
    validate_id(request['scene_id'])
    validate_id(request['event_id'])
    if not _int_in(request['expected_revision'], 0, None):
        raise InputError('INVALID_FIELD expected_revision')
    if not _int_in(request['tick'], 0, 120):
        raise InputError('TICK_SEQUENCE')
    if 'inspection_tick' in request and not _int_in(request['inspection_tick'], 2, 120):
        raise InputError('INVALID_FIELD inspection_tick')
    preference = request.get('preference', 'earliest')
    if preference not in PREFERENCES:
        raise InputError('INVALID_FIELD preference')


def _synthetic_request(tick, frame, choices):
    return dict(tick=tick, stop_mm=frame['stop_mm'],
                groups={name: dict(command=choices[name], pulse_pa=spec['pulse_pa'],
                                   powered=spec['powered'], beam=spec['beam'], gap=spec['gap'])
                        for name, spec in frame['groups'].items()})


def _state_key(state):
    parts = []
    for name in sorted(state['groups']):
        group = state['groups'][name]
        mechanical = group['mechanical']
        witness = group.get('witness')
        parts.append((
            name,
            tuple(str(group['leaves'][side]['mm']) for side in ('left', 'right')),
            mechanical['lock'], mechanical['powered'], mechanical['phase'],
            tuple(mechanical['isolation']), mechanical['verify_count'],
            (group['gap']['status'], group['gap']['occupied_count'],
             group['gap']['clear_count'], group['gap']['latched']),
            str(group['wave']['pressure_pa']),
            None if witness is None else (witness['tick'], witness['count'], witness['qualified']),
        ))
    parts.append(state['queue']['remaining'])
    return tuple(parts)


def _a_closed_locked(state):
    group = state['groups'].get(INSPECTION_DOOR)
    return (group is not None
            and all(group['leaves'][side]['mm'] == 0 for side in ('left', 'right'))
            and group['mechanical']['lock'] == 'ENGAGED'
            and not group['mechanical']['isolation'])


def _route_lex(route, names):
    return tuple(tuple(choices[name] for name in names) for choices in route)


def best_route(base_state, frames, inspection_pos=None, start_i=0, base_tick=1):
    """从 base_state 起试算 frames[start_i:]。

    inspection_pos 为表内检查拍（1 起）；给定时要求上一拍结束与检查拍结束时
    A 门都闭合入锁且无隔离，检查拍 A 门只能 HOLD。返回撤离人数最多的走法，
    人数并列时取字典序最小的指令序列；锁况不可满足时返回 None。
    """
    horizon = len(frames)
    if start_i >= horizon:
        return dict(final_state=base_state, route=[], per_tick_passed=[], evacuated=0)
    names = sorted(base_state['groups'])
    memo = {}

    def descend(state, index):
        if index == horizon:
            return dict(route=[], per_tick_passed=[],
                        evacuated=base_state['queue']['remaining'] - state['queue']['remaining'],
                        final_state=state)
        key = (index, _state_key(state))
        if key in memo:
            return memo[key]
        best = None
        command_lists = [sorted(frames[index]['groups'][name]['commands']) for name in names]
        for pick in product(*command_lists):
            choices = dict(zip(names, pick))
            if inspection_pos is not None and index == inspection_pos - 1 \
                    and choices[INSPECTION_DOOR] != 'HOLD':
                continue
            next_state = engine.advance(state, 'joint',
                                        _synthetic_request(base_tick + index, frames[index], choices))
            if inspection_pos is not None:
                if index == inspection_pos - 2 and not _a_closed_locked(next_state):
                    continue
                if index == inspection_pos - 1 and not _a_closed_locked(next_state):
                    continue
            tail = descend(next_state, index + 1)
            if tail is None:
                continue
            candidate = dict(
                route=[choices] + tail['route'],
                per_tick_passed=[next_state['queue']['passed']] + tail['per_tick_passed'],
                evacuated=tail['evacuated'], final_state=tail['final_state'])
            if best is None or candidate['evacuated'] > best['evacuated'] or (
                    candidate['evacuated'] == best['evacuated']
                    and _route_lex(candidate['route'], names)
                    < _route_lex(best['route'], names)):
                best = candidate
        memo[key] = best
        return best

    return descend(base_state, start_i)


def _route_by_group(route, names):
    return {name: [choices[name] for choices in route] for name in names}


def pareto_options(options):
    """剔除被“检查不晚且实过不少、至少一项更好”的安排完全比下去的项。"""
    kept = []
    for candidate in options:
        dominated = any(
            other is not candidate
            and other['inspection_tick'] <= candidate['inspection_tick']
            and other['evacuated'] >= candidate['evacuated']
            and (other['inspection_tick'] < candidate['inspection_tick']
                 or other['evacuated'] > candidate['evacuated'])
            for other in options)
        if not dominated:
            kept.append(candidate)
    kept.sort(key=lambda item: item['inspection_tick'])
    return kept


def select_default(options, preference):
    if preference == 'flow':
        return sorted(options, key=lambda item: (-item['evacuated'], item['inspection_tick']))[0]
    return sorted(options, key=lambda item: (item['inspection_tick'], -item['evacuated']))[0]


def run_query(base_state, sheet, current_tick, preference='earliest'):
    frames = sheet['ticks']
    names = sorted(base_state['groups'])
    initial_queue = base_state['queue']['initial']
    arrangements = []
    for position in sheet['inspection_ticks']:
        result = best_route(base_state, frames, inspection_pos=position,
                            base_tick=current_tick + 1)
        if result is None:
            continue
        remaining = result['final_state']['queue']['remaining']
        evacuated = initial_queue - remaining
        arrangements.append(dict(
            inspection_tick=position,
            evacuated=evacuated,
            remaining=remaining,
            bookable=evacuated >= sheet['min_evacuated'],
            per_tick_passed=list(result['per_tick_passed']),
            route=_route_by_group(result['route'], names),
        ))
    bookable = [dict(item) for item in arrangements if item['bookable']]
    options = pareto_options(bookable)
    default_tick = None
    if options:
        chosen = select_default(options, preference)
        chosen['default'] = True
        default_tick = chosen['inspection_tick']
    for item in options:
        item.setdefault('default', False)
    return dict(
        ok=True, entry='window', scene_id=sheet['scene_id'], event_id=sheet['event_id'],
        tick=current_tick, horizon=len(frames),
        min_evacuated=sheet['min_evacuated'],
        inspection_ticks=list(sheet['inspection_ticks']),
        arrangements=arrangements,
        options=options,
        bookable=bool(options),
        default_inspection_tick=default_tick,
        preference=preference,
    )


def booking_data(sheet, arrangement, current_tick, preference):
    return dict(
        scene_id=sheet['scene_id'],
        sheet_event_id=sheet['event_id'],
        status='booked',
        preference=preference,
        base_tick=current_tick,
        base_remaining=arrangement['remaining'] + arrangement['evacuated'],
        inspection_tick=arrangement['inspection_tick'],
        scene_inspection_tick=current_tick + arrangement['inspection_tick'],
        min_evacuated=sheet['min_evacuated'],
        horizon=len(sheet['ticks']),
        route=arrangement['route'],
        per_tick_passed=list(arrangement['per_tick_passed']),
        sheet=sheet,
    )


def check_step(booking, request, state):
    """普通 step 提交前的续办校验；不合法即抛 InputError，整笔退回。"""
    frames = booking['sheet']['ticks']
    horizon = booking['horizon']
    base_tick = booking['base_tick']
    inspection_pos = booking['inspection_tick']
    index = request['tick'] - base_tick
    if not 1 <= index <= horizon:
        return booking['status']
    frame = frames[index - 1]
    for name, spec in frame['groups'].items():
        if request['groups'][name]['command'] not in spec['commands']:
            raise InputError('WINDOW_COMMAND_NOT_LISTED')
    if index == inspection_pos:
        if request['groups'][INSPECTION_DOOR]['command'] != 'HOLD':
            raise InputError('WINDOW_HOLD_REQUIRED')
        if not _a_closed_locked(state):
            raise InputError('WINDOW_LOCK_NOT_HELD')
    future_pos = inspection_pos if index < inspection_pos else None
    future = best_route(state, frames, inspection_pos=future_pos, start_i=index,
                        base_tick=base_tick + 1)
    if index < inspection_pos and future is None:
        raise InputError('WINDOW_LOCK_UNREACHABLE')
    already = booking['base_remaining'] - state['queue']['remaining']
    additional = future['evacuated'] if future else 0
    if already + additional < booking['min_evacuated']:
        raise InputError('WINDOW_HEADCOUNT_UNREACHABLE')
    return 'completed' if index == horizon else 'booked'
