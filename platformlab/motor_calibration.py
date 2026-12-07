"""Offline calibration of replaced platform-door motors.

A test sheet (``试车单``) describes one door group exercised on an
independent ``drive`` bench: starting leaf positions and lock state,
then one to twelve consecutive beats of stop deviation, external
pressure, power supply, command, beam and gap-clear samples.  The only
observations are sparse: the sum of the two actual openings and/or the
presence of latched ``SYNC`` isolation at beat end; either may be missing.
A missing beam sample may be either blocked or clear (at most four such
beats).

For every integer rated-speed pair in ``1..600 mm/s`` the module decides
whether *one* complete start-to-finish trajectory exists that explains
the whole sheet with that single pair.  Pairs are never fitted beat by
beat and concatenated; a trajectory is carried forward beat by beat with
the production :mod:`platformlab.drive` physics, so rebound positions,
latched isolation and lock state all feed the next beat (including beats
whose readings are missing).

The default recommendation is **original-rating-first**: when the sheet
carries the previous/original rated pair and that pair is feasible it is
recommended unchanged, preserving the already validated motor
characteristics and the continuity of joint settlement/egress ledger.
Any other feasible pair may still be selected explicitly when installing
through an ordinary ``step`` event carrying a ``motor_install`` block.
"""

from argparse import ArgumentParser
from fractions import Fraction
from pathlib import Path
import hashlib

from . import drive, wave
from .input import COMMANDS, InputError, dump, load, validate_id

SPEED_MIN = 1
SPEED_MAX = 600
MAX_BEATS = 12
MAX_MISSING_BEAM = 4
INSTALL_KEY = 'motor_install'

POLICY_ORIGINAL_FIRST = 'original_first'
BASIS_ORIGINAL_RATING = 'original_rating'
BASIS_NEAREST_ORIGINAL = 'nearest_original'
BASIS_BALANCED = 'balanced'

_SAMPLE_KEYS = ('stop_mm', 'pressure_pa', 'powered', 'command', 'beam', 'gap_clear')
_BEAT_KEYS = set(_SAMPLE_KEYS + ('total_mm', 'sync'))
_SHEET_KEYS = {'sheet_id', 'left_mm', 'right_mm', 'locked', 'beats',
               'original_left_speed', 'original_right_speed'}
_INSTALL_KEYS = {'group', 'left_speed', 'right_speed', 'sheet'}

# digest -> tuple of qualified (left, right) pairs; repeated queries and the
# install gate within one process reuse the same whole-sheet search.
_ENUM_CACHE = {}


class SheetError(InputError):
    """The calibration sheet is malformed or violates the record limits."""


class InstallRejected(InputError):
    """An install-through-step request fails the calibration or boundary gate.

    The surrounding ``step`` transaction is rolled back, so the scene
    revision, the group's rated speeds and the candidate queue are unchanged.
    """

    def __init__(self, code, detail='', reasons=()):
        self.code = code
        self.detail = detail
        self.reasons = [str(item) for item in reasons]
        message = f'INSTALL_REJECTED {code}'
        if detail:
            message += f' {detail}'
        super().__init__(message)


def _strict_int(value, low, high, name):
    if type(value) is not int or value < low or value > high:
        raise SheetError(f'INVALID_FIELD {name}')
    return value


def _strict_bool(value, name):
    if type(value) is not bool:
        raise SheetError(f'INVALID_FIELD {name}')
    return value


def parse_sheet(data):
    """Validate a raw sheet dict and return a normalized sheet."""
    if type(data) is not dict:
        raise SheetError('INVALID_FIELDS sheet must be an object')
    unknown = set(data) - _SHEET_KEYS
    if unknown:
        raise SheetError('INVALID_FIELDS sheet unexpected keys: ' + ','.join(sorted(unknown)))
    for key in ('left_mm', 'right_mm', 'locked', 'beats'):
        if key not in data:
            raise SheetError(f'INVALID_FIELDS sheet missing {key}')
    sheet = {
        'left_mm': _strict_int(data['left_mm'], 0, 600, 'left_mm'),
        'right_mm': _strict_int(data['right_mm'], 0, 600, 'right_mm'),
        'locked': _strict_bool(data['locked'], 'locked'),
        'beats': [],
    }
    if 'sheet_id' in data and data['sheet_id'] is not None:
        validate_id(data['sheet_id'])
        sheet['sheet_id'] = data['sheet_id']
    originals = []
    for key in ('original_left_speed', 'original_right_speed'):
        if key in data and data[key] is not None:
            originals.append(_strict_int(data[key], SPEED_MIN, SPEED_MAX, key))
        else:
            originals.append(None)
    if (originals[0] is None) != (originals[1] is None):
        raise SheetError('INVALID_FIELDS original_left_speed and original_right_speed must be given together')
    if originals[0] is not None:
        sheet['original_left_speed'] = originals[0]
        sheet['original_right_speed'] = originals[1]
    beats = data['beats']
    if type(beats) is not list or not 1 <= len(beats) <= MAX_BEATS:
        raise SheetError(f'INVALID_FIELD beats must be a list of 1..{MAX_BEATS}')
    missing_beam = 0
    for position, raw_beat in enumerate(beats, start=1):
        if type(raw_beat) is not dict:
            raise SheetError(f'INVALID_FIELD beats[{position}] must be an object')
        extra = set(raw_beat) - _BEAT_KEYS
        if extra:
            raise SheetError(f'INVALID_FIELDS beat {position} unexpected keys: ' + ','.join(sorted(extra)))
        beat = {}
        for key in _SAMPLE_KEYS:
            if key not in raw_beat:
                raise SheetError(f'INVALID_FIELDS beat {position} missing {key}')
        beat['stop_mm'] = _strict_int(raw_beat['stop_mm'], -600, 600, f'beats[{position}].stop_mm')
        beat['pressure_pa'] = _strict_int(raw_beat['pressure_pa'], -2000, 2000,
                                         f'beats[{position}].pressure_pa')
        beat['powered'] = _strict_bool(raw_beat['powered'], f'beats[{position}].powered')
        command = raw_beat['command']
        if command not in COMMANDS:
            raise SheetError(f'INVALID_FIELD beats[{position}].command')
        beat['command'] = command
        beam = raw_beat['beam']
        if beam is not None and type(beam) is not bool:
            raise SheetError(f'INVALID_FIELD beats[{position}].beam')
        if beam is None:
            missing_beam += 1
        beat['beam'] = beam
        beat['gap_clear'] = _strict_bool(raw_beat['gap_clear'], f'beats[{position}].gap_clear')
        for key, low, high in (('total_mm', 0, 1200), ('sync', None, None)):
            if key in raw_beat and raw_beat[key] is not None:
                value = raw_beat[key]
                if key == 'sync':
                    beat[key] = _strict_bool(value, f'beats[{position}].sync')
                else:
                    beat[key] = _strict_int(value, low, high, f'beats[{position}].{key}')
            else:
                beat[key] = None
        sheet['beats'].append(beat)
    if missing_beam > MAX_MISSING_BEAM:
        raise SheetError(f'TOO_MANY_MISSING_BEAM at most {MAX_MISSING_BEAM} beam beats may be missing')
    return sheet


def load_sheet(path):
    return parse_sheet(load(Path(path).read_text(encoding='utf-8')))


def sheet_digest(sheet):
    """Stable content fingerprint used to correlate a sheet with its install."""
    return hashlib.sha256(dump(sheet).encode('utf-8')).hexdigest()[:16]


def missing_beam_beats(sheet):
    return [index + 1 for index, beat in enumerate(sheet['beats']) if beat['beam'] is None]


def _beam_choices(sheet):
    """All assignments of blocked/clear to the missing beam beats."""
    missing = [index for index, beat in enumerate(sheet['beats']) if beat['beam'] is None]
    for mask in range(1 << len(missing)):
        yield {index: bool((mask >> bit) & 1) for bit, index in enumerate(missing)}


def _walk(sheet, left_speed, right_speed, beam_choice, want_trace=False):
    """Advance one complete sheet with the production drive bench physics.

    Returns a result dict when every known reading matches, otherwise None.
    """
    mechanical = drive.initial(sheet)
    leaves = {
        'left': {'mm': Fraction(sheet['left_mm']), 'rated_mm_s': left_speed},
        'right': {'mm': Fraction(sheet['right_mm']), 'rated_mm_s': right_speed},
    }
    previous_witness = None
    trace = []
    for index, beat in enumerate(sheet['beats']):
        parking = wave.alignment(beat['stop_mm'])
        pressure = wave.sample('drive', beat, 0)
        beam = beat['beam']
        if beam is None:
            beam = beam_choice[index]
        sample = {'powered': beat['powered'], 'command': beat['command'], 'beam': beam}
        mechanical, motion = drive.move(mechanical, leaves, sample, pressure, parking)
        leaves = {side: dict(item, mm=motion['actual_mm'][side]) for side, item in leaves.items()}
        mechanical, witness = drive.finish(mechanical, motion, pressure,
                                           beat['gap_clear'], index + 1, previous_witness)
        previous_witness = witness
        total = leaves['left']['mm'] + leaves['right']['mm']
        sync = 'SYNC' in mechanical['isolation']
        if beat['total_mm'] is not None and total != beat['total_mm']:
            return None
        if beat['sync'] is not None and sync != beat['sync']:
            return None
        if want_trace:
            trace.append(dict(
                tick=index + 1, command=beat['command'], beam=beam,
                total_mm=total, sync=sync,
                actual_mm={side: leaves[side]['mm'] for side in ('left', 'right')},
                lock=mechanical['lock'], phase=mechanical['phase'],
                powered=mechanical['powered'], isolation=list(mechanical['isolation']),
                pinch=motion['pinch'], reasons=list(motion['reasons']),
            ))
    return dict(mechanical=mechanical, leaves=leaves, trace=trace)


def evaluate_pair(sheet, left_speed, right_speed, *, want_trace=False):
    """Return whether one pair has any full-sheet trajectory.

    The first feasible beam assignment is returned (with its trace when
    requested); missing beam beats are existentially assigned blocked or
    clear independently.  This path drives the production
    :mod:`platformlab.drive` implementation directly.
    """
    for choice in _beam_choices(sheet):
        walked = _walk(sheet, left_speed, right_speed, choice, want_trace=want_trace)
        if walked is not None:
            return dict(qualified=True, beam_choice=choice, trace=walked['trace'],
                        final_mechanical=walked['mechanical'])
    return dict(qualified=False, beam_choice={}, trace=[], final_mechanical=None)


def pair_qualified(sheet, left_speed, right_speed):
    return evaluate_pair(sheet, left_speed, right_speed)['qualified']


def _clip_mm(value):
    return min(600, max(0, value))


def _fast_step(state, position, beat, tick, left_speed, right_speed, beam, previous_witness):
    """Integer-only mirror of one ``drive.move`` + ``drive.finish`` beat.

    The calibration sheet always carries integer external pressure and integer
    ratings/positions, so every drive quantity is integral here.  The
    production ``drive`` path remains the authoritative witness used by
    :func:`evaluate_pair`; the parity test in ``tests/`` locks this mirror to
    it across random sheets.
    """
    lock = state['lock']
    powered = state['powered']
    phase = state['phase']
    isolation = list(state['isolation'])
    verify_count = state['verify_count']
    overload = abs(beat['pressure_pa']) > 80  # |p|/2 N > 40 N

    if lock == 'ENGAGED' and overload:
        lock = 'FAULT'
        if 'OVERLOAD' not in isolation:
            isolation.append('OVERLOAD')
    if beat['powered'] != powered:
        powered = beat['powered']
        phase = 'RECOVERY' if powered else 'OUT'
        verify_count = 0

    old_position = (position[0], position[1])
    command = beat['command']
    candidate = list(old_position)
    actual = list(old_position)
    allowed = False
    pinch = False
    speeds = None

    if command in ('OPEN', 'CLOSE'):
        blocked = []
        if not beat['powered'] or phase != 'AUTO':
            blocked.append('AUTO_REQUIRED')
        if isolation:
            blocked.append('ISOLATED')
        if lock == 'FAULT':
            blocked.append('LOCK_FAULT')
        if command == 'OPEN':
            if abs(beat['stop_mm']) > 50:
                blocked.append('MISALIGNED')
            if overload:
                blocked.append('LOAD_LIMIT')
        if not blocked:
            allowed = True
            if command == 'OPEN':
                lock = 'FREE'
            pressure_abs = abs(beat['pressure_pa'])
            speeds = (max(0, left_speed - pressure_abs),
                      max(0, right_speed - pressure_abs))
    elif command in ('RELEASE', 'MANUAL_OPEN', 'MANUAL_CLOSE'):
        required = 'OUT' if command == 'RELEASE' else 'MANUAL'
        blocked = []
        if beat['powered'] or phase != required:
            blocked.append(f'{required}_REQUIRED')
        if overload:
            blocked.append('LOAD_LIMIT')
        if command == 'MANUAL_CLOSE' and beam:
            blocked.append('BEAM_BLOCKED')
        if not blocked:
            allowed = True
            if command == 'RELEASE':
                lock = 'FREE'
                phase = 'MANUAL'
            else:
                speeds = (150, 150)
    elif command == 'HOLD':
        allowed = True

    if speeds is not None:
        direction = 1 if command.endswith('OPEN') else -1
        candidate = [_clip_mm(old_position[side] + direction * speeds[side])
                     for side in (0, 1)]
        pinch = (command == 'CLOSE' and beam
                 and any(candidate[side] < old_position[side] for side in (0, 1)))
        if pinch:
            actual = [_clip_mm(old_position[side] + 100) for side in (0, 1)]
        else:
            actual = list(candidate)

    skew = abs(actual[0] - actual[1])
    if actual != list(old_position) and skew > 80 and 'SYNC' not in isolation:
        isolation.append('SYNC')

    verify = command == 'VERIFY'
    normal_close = command == 'CLOSE' and allowed
    witness = None
    if verify or normal_close:
        checks = []
        if verify and (not powered or phase != 'RECOVERY'):
            checks.append('RECOVERY_REQUIRED')
        if actual[0] != 0 or actual[1] != 0:
            checks.append('LEAVES_OPEN')
        if verify and lock == 'FAULT':
            checks.append('LOCK_FAULT')
        if normal_close and pinch:
            checks.append('PINCH')
        if beam:
            checks.append('BEAM_BLOCKED')
        if not beat['gap_clear']:
            checks.append('GAP_NOT_CLEAR')
        if normal_close and isolation:
            checks.append('ISOLATED')
        if overload:
            checks.append('LOAD_LIMIT')
        if verify:
            consecutive = (
                previous_witness is not None and previous_witness['qualified']
                and previous_witness['tick'] == tick - 1
                and verify_count == previous_witness['count'])
            verify_count = 0 if checks else 1 + (previous_witness['count'] if consecutive else 0)
            witness = dict(tick=tick, qualified=not checks, count=verify_count)
            if verify_count == 2:
                lock = 'ENGAGED'
                phase = 'AUTO'
                isolation = []
        elif not checks:
            lock = 'ENGAGED'
    if not verify and phase == 'RECOVERY':
        verify_count = 0

    new_state = dict(lock=lock, powered=powered, phase=phase,
                     isolation=tuple(isolation), verify_count=verify_count)
    return new_state, (actual[0], actual[1]), witness


def fast_pair_feasible(sheet, left_speed, right_speed):
    """Whole-sheet existence check using the compact integer drive mirror."""
    initial_skew = abs(sheet['left_mm'] - sheet['right_mm'])
    for choice in _beam_choices(sheet):
        state = dict(lock='ENGAGED' if sheet['locked'] else 'FREE',
                     powered=True, phase='AUTO',
                     isolation=('SYNC',) if initial_skew > 80 else (),
                     verify_count=0)
        position = (sheet['left_mm'], sheet['right_mm'])
        previous_witness = None
        for index, beat in enumerate(sheet['beats']):
            beam = beat['beam']
            if beam is None:
                beam = choice[index]
            state, position, witness = _fast_step(
                state, position, beat, index + 1, left_speed, right_speed,
                beam, previous_witness)
            previous_witness = witness
            total = position[0] + position[1]
            sync = 'SYNC' in state['isolation']
            if beat['total_mm'] is not None and total != beat['total_mm']:
                break
            if beat['sync'] is not None and sync != beat['sync']:
                break
        else:
            return True
    return False


def enumerate_pairs(sheet):
    """All feasible ``(left, right)`` integer pairs, sorted lexicographically."""
    digest = sheet_digest(sheet)
    cached = _ENUM_CACHE.get(digest)
    if cached is not None:
        return list(cached)
    pairs = []
    for left in range(SPEED_MIN, SPEED_MAX + 1):
        for right in range(SPEED_MIN, SPEED_MAX + 1):
            if fast_pair_feasible(sheet, left, right):
                pairs.append((left, right))
    _ENUM_CACHE[digest] = pairs
    return list(pairs)


def recommend(pairs, sheet):
    """Choose the default pair under the original-rating-first policy.

    Priority:
    1. the sheet's original rated pair, if it remains feasible (preserves the
       previously approved motor characteristics and ledger continuity);
    2. otherwise the feasible pair closest to the original pair (L1 distance,
       then best left/right balance, then lexicographic);
    3. without original evidence, the most balanced pair (smallest skew, then
       smaller left speed, then lexicographic).
    """
    if not pairs:
        return None
    pair_set = set(pairs)
    original = None
    if 'original_left_speed' in sheet and 'original_right_speed' in sheet:
        original = (sheet['original_left_speed'], sheet['original_right_speed'])
    if original is not None and original in pair_set:
        return dict(left=original[0], right=original[1], basis=BASIS_ORIGINAL_RATING,
                    policy=POLICY_ORIGINAL_FIRST,
                    reason='原额定速度对仍可解释整张试车单，默认原样沿用，优先保留在用电机特性与联合结算连续性')
    if original is not None:
        chosen = min(pairs, key=lambda pair: (
            abs(pair[0] - original[0]) + abs(pair[1] - original[1]),
            abs(pair[0] - pair[1]), pair[0], pair[1]))
        return dict(left=chosen[0], right=chosen[1], basis=BASIS_NEAREST_ORIGINAL,
                    policy=POLICY_ORIGINAL_FIRST,
                    reason='原额定对不在可装集合，选择与原额定总偏差最小的合格对')
    chosen = min(pairs, key=lambda pair: (abs(pair[0] - pair[1]), pair[0], pair[1]))
    return dict(left=chosen[0], right=chosen[1], basis=BASIS_BALANCED,
                policy=POLICY_ORIGINAL_FIRST,
                reason='试车单无原额定证据，默认选择左右差最小的均衡合格对')


def calibrate(sheet, *, list_pairs=False):
    """Run the whole-sheet search and report count and default recommendation."""
    pairs = enumerate_pairs(sheet)
    result = dict(
        sheet_id=sheet.get('sheet_id'),
        beats=len(sheet['beats']),
        missing_beam_beats=missing_beam_beats(sheet),
        pair_count=len(pairs),
        policy=POLICY_ORIGINAL_FIRST,
        recommended=recommend(pairs, sheet),
    )
    if list_pairs:
        result['pairs'] = [[left, right] for left, right in pairs]
    return result


def validate_install_block(install):
    """Validate the ``motor_install`` object carried by an ordinary step."""
    if type(install) is not dict:
        raise SheetError('INVALID_FIELD motor_install')
    if set(install) != _INSTALL_KEYS:
        raise SheetError('INVALID_FIELDS motor_install keys must be group,left_speed,right_speed,sheet')
    group = install['group']
    validate_id(group)
    left = _strict_int(install['left_speed'], SPEED_MIN, SPEED_MAX, 'motor_install.left_speed')
    right = _strict_int(install['right_speed'], SPEED_MIN, SPEED_MAX, 'motor_install.right_speed')
    sheet = parse_sheet(install['sheet'])
    return dict(group=group, left_speed=left, right_speed=right, sheet=sheet)


def _boundary_gate(mechanical, leaves, stage, motion=None):
    problems = []
    if mechanical.get('powered') is not True:
        problems.append('POWER_OFF')
    if mechanical.get('phase') != 'AUTO':
        problems.append(f'PHASE_{mechanical.get("phase")}')
    if mechanical.get('lock') != 'ENGAGED':
        problems.append(f'LOCK_{mechanical.get("lock")}')
    isolation = mechanical.get('isolation') or []
    if isolation:
        problems.append('ISOLATED:' + ','.join(isolation))
    if any(leaf.get('mm') != 0 for leaf in leaves.values()):
        problems.append('LEAVES_OPEN')
    if problems:
        reasons = list(motion.get('reasons', ())) if motion else []
        code = ('INSTALL_START_CONDITIONS_FAILED' if stage == 'START'
                else 'INSTALL_END_CONDITIONS_FAILED')
        raise InstallRejected(code, ';'.join(problems), reasons)


def commit_install(request, old_state, new_state):
    """Validate and apply a step-carried motor installation.

    On success replaces only the target group's two rated speeds and stamps
    ``state[INSTALL_KEY]`` with the ledger attestation.  On any failure raises
    :class:`InstallRejected` before the transaction writes, so the whole beat
    rolls back.  Returns the attestation, or ``None`` for ordinary steps.
    """
    install = request.get(INSTALL_KEY)
    if install is None:
        return None
    normalized = validate_install_block(install)
    group = normalized['group']
    if group not in request['groups']:
        raise InstallRejected('INSTALL_GROUP_UNKNOWN', f'group {group!r} is not in this step groups')
    sheet = normalized['sheet']
    pair = (normalized['left_speed'], normalized['right_speed'])
    verdict = evaluate_pair(sheet, *pair)
    if not verdict['qualified']:
        raise InstallRejected(
            'CALIBRATION_PAIR_NOT_QUALIFIED',
            f'pair left={pair[0]} right={pair[1]} cannot explain sheet {sheet.get("sheet_id")!r} '
            f'from start to finish')
    target_sample = request['groups'][group]
    if target_sample.get('command') != 'HOLD':
        raise InstallRejected('INSTALL_HOLD_REQUIRED',
                              f'install target group {group} must report HOLD in the install beat')
    before = old_state['groups'][group]
    after = new_state['groups'][group]
    # Separate checks: the recovered sheet first, then the live install beat's
    # own start and end boundaries (pressure can still break the lock hook).
    _boundary_gate(before['mechanical'], before['leaves'], 'START')
    _boundary_gate(after['mechanical'], after['leaves'], 'END', after.get('motion'))

    after['leaves']['left']['rated_mm_s'] = pair[0]
    after['leaves']['right']['rated_mm_s'] = pair[1]
    summary = calibrate(sheet)
    attestation = dict(
        kind='MOTOR_INSTALL',
        group=group,
        left_speed=pair[0],
        right_speed=pair[1],
        sheet_id=sheet.get('sheet_id'),
        sheet_digest=sheet_digest(sheet),
        policy=POLICY_ORIGINAL_FIRST,
        qualified=True,
        qualified_pair_count=summary['pair_count'],
        recommended=summary['recommended'],
        tick=request['tick'],
        event_id=request['event_id'],
    )
    new_state[INSTALL_KEY] = attestation
    return attestation


def build_parser():
    parser = ArgumentParser(prog='platformlab.motor_calibration',
                            description='离线试车单左右额定速度标定查询')
    parser.add_argument('--file', required=True, type=Path, help='试车单 JSON 文件')
    parser.add_argument('--left', type=int, help='指定待判定的左扇额定速度 mm/s (1..600)')
    parser.add_argument('--right', type=int, help='指定待判定的右扇额定速度 mm/s (1..600)')
    parser.add_argument('--list', action='store_true', help='同时输出全部合格速度对')
    return parser


def query_file(path, *, left=None, right=None, list_pairs=False):
    """Public CLI/library query: either one pair verdict or the full result."""
    sheet = load_sheet(path)
    if (left is None) ^ (right is None):
        raise SheetError('INVALID_FIELD --left and --right must be supplied together')
    if left is not None:
        if type(left) is not int or type(right) is not int or not (
                SPEED_MIN <= left <= SPEED_MAX and SPEED_MIN <= right <= SPEED_MAX):
            raise SheetError('INVALID_FIELD speed must be an integer in 1..600')
        verdict = evaluate_pair(sheet, left, right, want_trace=True)
        return dict(
            ok=True, command='calibrate', sheet_id=sheet.get('sheet_id'),
            pair=dict(left=left, right=right), qualified=verdict['qualified'],
            missing_beam_beats=missing_beam_beats(sheet),
            beam_assignment={str(index + 1): blocked
                             for index, blocked in sorted(verdict['beam_choice'].items())},
            trace=verdict['trace'],
        )
    result = calibrate(sheet, list_pairs=list_pairs)
    return dict(ok=True, command='calibrate', **result)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = query_file(args.file, left=args.left, right=args.right,
                             list_pairs=args.list)
    except (InputError, OSError, UnicodeError) as error:
        print(dump(dict(ok=False, error=str(error), status=2)))
        return 2
    print(dump(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
