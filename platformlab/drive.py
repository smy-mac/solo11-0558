from fractions import Fraction


def initial(sample):
    skew = abs(sample['left_mm'] - sample['right_mm'])
    return dict(lock='ENGAGED' if sample['locked'] else 'FREE', powered=True,
                phase='AUTO', isolation=['SYNC'] if skew > 80 else [], verify_count=0)


def clip(position):
    return min(600, max(0, position))


def move(old, leaves, sample, pressure, parking):
    state = dict(old, isolation=list(old['isolation']))
    powered, command, beam = (sample[key] for key in ('powered', 'command', 'beam'))
    reasons = []
    isolated = state['isolation']
    overload = pressure['overload']
    if old['lock'] == 'ENGAGED' and overload:
        state['lock'] = 'FAULT'
        if 'OVERLOAD' not in isolated:
            isolated.append('OVERLOAD')
        reasons.append('LOCK_HOLD_LOST')
    if powered != old['powered']:
        state.update(powered=powered, phase='RECOVERY' if powered else 'OUT', verify_count=0)
    phase = state['phase']
    positions = {side: Fraction(item['mm']) for side, item in leaves.items()}
    candidate = actual = positions.copy()
    speeds = dict.fromkeys(positions)
    allowed = False
    pinch = False
    blocked = []
    if command in ('OPEN', 'CLOSE'):
        if not powered or phase != 'AUTO':
            blocked.append('AUTO_REQUIRED')
        if isolated:
            blocked.append('ISOLATED')
        if state['lock'] == 'FAULT':
            blocked.append('LOCK_FAULT')
        if command == 'OPEN':
            if not parking['aligned']:
                blocked.append('MISALIGNED')
            if overload:
                blocked.append('LOAD_LIMIT')
        if not blocked:
            allowed = True
            if command == 'OPEN':
                state['lock'] = 'FREE'
            speeds = {side: max(0, item['rated_mm_s'] - abs(pressure['pressure_pa']))
                      for side, item in leaves.items()}
    elif command in ('RELEASE', 'MANUAL_OPEN', 'MANUAL_CLOSE'):
        required = 'OUT' if command == 'RELEASE' else 'MANUAL'
        if powered or phase != required:
            blocked.append(f'{required}_REQUIRED')
        if overload:
            blocked.append('LOAD_LIMIT')
        if command == 'MANUAL_CLOSE' and beam:
            blocked.append('BEAM_BLOCKED')
        if not blocked:
            allowed = True
            if command == 'RELEASE':
                state.update(lock='FREE', phase='MANUAL')
            else:
                speeds = dict.fromkeys(positions, 150)
    elif command == 'HOLD':
        allowed = True
    if speeds['left'] is not None:
        direction = 1 if command.endswith('OPEN') else -1
        candidate = {side: clip(positions[side] + direction * speeds[side]) for side in positions}
        pinch = command == 'CLOSE' and beam and any(candidate[s] < positions[s] for s in positions)
        actual = {s: clip(positions[s] + 100) for s in positions} if pinch else candidate.copy()
    reasons.extend(blocked)
    if pinch:
        reasons.append('PINCH')
    skew = abs(actual['left'] - actual['right'])
    if actual != positions and skew > 80 and 'SYNC' not in isolated:
        isolated.append('SYNC')
        reasons.append('SYNC_LATCHED')
    motion = dict(command=command, beam=beam, allowed=allowed, before_mm=positions,
                  candidate_mm=candidate, actual_mm=actual, speed_mm_s=speeds,
                  candidate_delta_mm={s: candidate[s] - positions[s] for s in positions},
                  actual_delta_mm={s: actual[s] - positions[s] for s in positions},
                  skew_mm=skew, pinch=pinch, reasons=reasons)
    return state, motion


def finish(state, motion, pressure, gap_clear, tick, previous_witness):
    state = dict(state)
    command = motion['command']
    verify = command == 'VERIFY'
    normal = command == 'CLOSE' and motion['allowed']
    witness = None
    if verify or normal:
        checks = []
        if verify and (not state['powered'] or state['phase'] != 'RECOVERY'):
            checks.append('RECOVERY_REQUIRED')
        if any(motion['actual_mm'].values()):
            checks.append('LEAVES_OPEN')
        if verify and state['lock'] == 'FAULT':
            checks.append('LOCK_FAULT')
        if normal and motion['pinch']:
            checks.append('PINCH')
        if motion['beam']:
            checks.append('BEAM_BLOCKED')
        if not gap_clear:
            checks.append('GAP_NOT_CLEAR')
        if normal and state['isolation']:
            checks.append('ISOLATED')
        if pressure['overload']:
            checks.append('LOAD_LIMIT')
        motion['reasons'].extend(code for code in checks if code not in motion['reasons'])
        if verify:
            motion['allowed'] = not checks
            consecutive = (previous_witness and previous_witness['qualified']
                           and previous_witness['tick'] == tick - 1
                           and state['verify_count'] == previous_witness['count'])
            count = 0 if checks else 1 + (previous_witness['count'] if consecutive else 0)
            state['verify_count'] = count
            witness = dict(tick=tick, qualified=not checks, count=count, reasons=checks)
            if count == 2:
                state.update(lock='ENGAGED', phase='AUTO', isolation=[])
        elif not checks:
            state['lock'] = 'ENGAGED'
    if not verify and state['phase'] == 'RECOVERY':
        state['verify_count'] = 0
    return state, witness
