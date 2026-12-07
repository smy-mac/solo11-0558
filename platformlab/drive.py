from fractions import Fraction


def initial(sample):
    skew = abs(sample['left_mm'] - sample['right_mm'])
    return dict(lock='ENGAGED' if sample['locked'] else 'FREE', powered=True,
                phase='AUTO', isolation=['SYNC'] if skew > 80 else [], verify_count=0)


def clip(position):
    return min(600, max(0, position))


def plan_move(old, leaves, sample, pressure, parking):
    """按压差、指令与保护状态给出本拍运动计划。

    只做供电/锁状态切换、动作获准判定、各扇速度上限与原整拍候选轨迹；
    不结算反弹落点、同步隔离与运动回执。跨拍课目用 ``speeds`` 作为本拍
    速度上限并自行演算受净空约束的实际落点，再交给 :func:`finalize_motion`
    按实际落点结算。
    """
    state = dict(old, isolation=list(old['isolation']))
    powered, command, beam = (sample[key] for key in ('powered', 'command', 'beam'))
    blocked = []
    isolated = state['isolation']
    overload = pressure['overload']
    if old['lock'] == 'ENGAGED' and overload:
        state['lock'] = 'FAULT'
        if 'OVERLOAD' not in isolated:
            isolated.append('OVERLOAD')
    if powered != old['powered']:
        state.update(powered=powered, phase='RECOVERY' if powered else 'OUT', verify_count=0)
    phase = state['phase']
    positions = {side: Fraction(item['mm']) for side, item in leaves.items()}
    candidate = positions.copy()
    speeds = dict.fromkeys(positions)
    allowed = False
    pinch = False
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
        naive_actual = {s: clip(positions[s] + 100) for s in positions} if pinch else candidate.copy()
    else:
        naive_actual = positions.copy()
    plan = dict(command=command, beam=beam, allowed=allowed, blocked=blocked,
                before_mm=positions, speeds=speeds, candidate_mm=candidate,
                pinch=pinch, naive_actual=naive_actual)
    return state, plan


def finalize_motion(state, plan, actual, *, pinch=None):
    """依据实际落点组装运动回执，并结算反弹标记与同步隔离。"""
    command = plan['command']
    beam = plan['beam']
    positions = plan['before_mm']
    if pinch is None:
        pinch = plan['pinch']
    reasons = list(plan['blocked'])
    if pinch:
        reasons.append('PINCH')
    skew = abs(actual['left'] - actual['right'])
    isolated = state['isolation']
    if actual != positions and skew > 80 and 'SYNC' not in isolated:
        isolated.append('SYNC')
        reasons.append('SYNC_LATCHED')
    return dict(command=command, beam=beam, allowed=plan['allowed'],
                before_mm=positions, candidate_mm=plan['candidate_mm'],
                actual_mm=actual, speed_mm_s=plan['speeds'],
                candidate_delta_mm={s: plan['candidate_mm'][s] - positions[s] for s in positions},
                actual_delta_mm={s: actual[s] - positions[s] for s in positions},
                skew_mm=skew, pinch=pinch, reasons=reasons)


def move(old, leaves, sample, pressure, parking):
    state, plan = plan_move(old, leaves, sample, pressure, parking)
    motion = finalize_motion(state, plan, plan['naive_actual'])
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
