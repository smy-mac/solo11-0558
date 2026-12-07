"""跨拍通行课目（cross-beat crossing course）。

课目在Seed建场时由请求顶层的 ``crossing: true`` 明确开启，只用于离线
``joint`` 联合场景；未开启的场景与独立台（drive/wave/egress）仍走
``engine.advance`` 原有办理顺序。

课目常量是合成教学量：一名匿名标记从门洞入口走到另一侧固定用时
``WALK_SECONDS``（一秒半），途中任意时刻需要至少 ``REQUIRED_WIDTH_MM``
（300 mm）净宽，恰好 300 mm 允许通过；每个门组同一时刻只容一个在途标记。

一拍为 1 秒，所有时间与宽度都用 :class:`fractions.Fraction` 精确演算，
回执经 ``input.dump`` 输出为 JSON 整数或最简 ``分子/分母`` 字符串。

选定的可重复处理办法是 **净空边界先行（BOUNDARY_FIRST_PAUSE）**：

1. 拍初按 A、B 顺序受理候队，满足全部受理条件才放一人进门，人立即离开候队；
2. 对已在门洞内的标记，把 ``drive`` 核准关门给出的两扇速度当作本拍各自的
   速度上限，门扇以该上限按原关门方向运动；
3. 占用区间内若继续走会使净宽跌破 300 mm，则先走到净空边界（净宽恰为
   300 mm）并暂停，把剩余占用时间让给通行；
4. 标记离开后，在本拍剩余时间内按原速度上限继续关门，直到拍末或闭合；
5. 保护、隔离、入锁全部由 ``drive`` 依据实际落点结算；
6. 若当拍样本或原通行门禁使在途标记即使停门也无法安全完成，整拍退回并抛出
   :class:`CrossingBlocked`，由存储层回滚事务，上一拍回执与在途剩余时间保留。
"""

from fractions import Fraction

from . import drive, egress
from .input import InputError

COURSE_ID = 'CROSSING_V1'
BEAT_SECONDS = Fraction(1)
WALK_SECONDS = Fraction(3, 2)
REQUIRED_WIDTH_MM = 300
MARKERS_PER_GROUP = 1
SIDES = ('left', 'right')

#: 回执中用于说明本段运动性质的机器码。
SEGMENT_MOVE = 'move'
SEGMENT_HOLD = 'hold'
HOLD_REASON_BOUNDARY = 'CROSSING_CLEARANCE_BOUNDARY'
HOLD_REASON_NO_SPEED = 'CROSSING_NO_APPROVED_SPEED'


class CrossingBlocked(InputError):
    """当拍课目无法安全完成：整拍退回，不生成新版本。"""

    def __init__(self, code, reasons, *, tick, group=None):
        self.code = code
        self.reasons = list(reasons)
        self.tick = tick
        self.group = group
        where = f' group={group}' if group else ''
        super().__init__(f'{code} tick={tick}{where} reasons={",".join(self.reasons)}')


def as_fraction(value):
    """把活态 Fraction、JSON 往返后的整数或 ``分子/分母`` 字符串归一为 Fraction。"""
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError('boolean is not a time/width')
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip()
        if '/' in text:
            numerator, denominator = text.split('/', 1)
            return Fraction(int(numerator), int(denominator))
        return Fraction(int(text))
    if isinstance(value, float):
        return Fraction(value).limit_denominator(1000)
    raise TypeError(f'cannot convert {type(value).__name__} to Fraction')


def render(value):
    """活态值交给 ``input.dump`` 的 Fraction 编码；这里用于预先存放的时间字段。"""
    if value is None:
        return None
    fraction = as_fraction(value)
    return fraction.numerator if fraction.denominator == 1 else f'{fraction.numerator}/{fraction.denominator}'


def net_width(positions, deduction):
    """实际门位合计扣掉当拍压力变形合计与停车偏差绝对值后的净宽。"""
    return sum(positions.values()) - deduction


def beat_deduction(pressure, parking):
    """与 ``egress.passage`` 同一口径的当拍固定扣减量。"""
    deformation_total = 2 * as_fraction(pressure['deformation_mm'])
    stop = abs(as_fraction(parking['stop_mm']))
    return deformation_total + stop


def seed_ledger():
    """门组建场时的课目账（每拍落 ``crossings`` 表）。"""
    return dict(
        course=COURSE_ID,
        enabled=True,
        walk_seconds=render(WALK_SECONDS),
        required_width_mm=REQUIRED_WIDTH_MM,
        capacity_markers=MARKERS_PER_GROUP,
        seq=0,
        markers=[],
        admitted_this_tick=0,
        arrived_this_tick=0,
        arrived_total=0,
        arrivals=[],
        segments=[],
        admission=None,
        last_tick=0,
    )


def seed_summary(queue):
    return dict(
        course=COURSE_ID,
        enabled=True,
        walk_seconds=render(WALK_SECONDS),
        required_width_mm=REQUIRED_WIDTH_MM,
        markers_per_group=MARKERS_PER_GROUP,
        counts=dict(initial=queue['initial'], waiting=queue['remaining'],
                    in_transit=0, arrived_total=0),
        waiting=queue['remaining'],
        in_transit=0,
        admitted_this_tick=0,
        arrived_this_tick=0,
        arrived_total=0,
        complete_seconds=None,
    )


def begin_course(queue):
    """拍首共享候队账；A、B 依次受理时只改 ``waiting``。"""
    return dict(waiting=int(queue['remaining']), initial=int(queue['initial']))


def _segment(kind, phase, start, end, *, positions_from=None, positions_to=None,
             speeds=None, reason=None):
    segment = dict(
        kind=kind,
        phase=phase,
        start_s=start,
        end_s=end,
        duration_s=end - start,
    )
    if reason is not None:
        segment['reason'] = reason
    if positions_from is not None:
        segment['from_mm'] = {side: positions_from[side] for side in SIDES}
        segment['to_mm'] = {side: positions_to[side] for side in SIDES}
        segment['delta_mm'] = {side: positions_to[side] - positions_from[side]
                                for side in SIDES}
    if speeds is not None:
        segment['speed_mm_s'] = {side: speeds[side] for side in SIDES}
    return segment


def simulate_closing(start, caps, window_end, boundary_sum, deduction,
                     beat_seconds=BEAT_SECONDS):
    """边界先行的精确关门轨迹。

    返回 ``(endpoint, segments, occupied_end, min_net_width)``。

    - 占用区间 ``[0, window_end]`` 内任一点净宽不得低于
      ``REQUIRED_WIDTH_MM``，即门位合计不得低于 ``boundary_sum``；
    - 两扇始终以不超过 ``caps`` 的速度沿关门方向运动，可在边界暂停；
    - 占用结束后在 ``[window_end, beat_seconds]`` 继续原关门动作直到拍末或闭合。
    """
    pos = {side: as_fraction(start[side]) for side in SIDES}
    cap = {side: as_fraction(caps.get(side) or 0) for side in SIDES}
    window_end = as_fraction(window_end)
    boundary_sum = as_fraction(boundary_sum)
    deduction = as_fraction(deduction)
    segments = []
    tau = Fraction(0)

    # ---- 占用段：尽量走，触边界即暂停；某扇先归零则该扇停。 ----
    while tau < window_end:
        active = {side: cap[side] for side in SIDES
                  if cap[side] > 0 and pos[side] > 0}
        if not active:
            segments.append(_segment(
                SEGMENT_HOLD, 'occupied', tau, window_end,
                positions_from=pos, positions_to=pos, speeds=cap,
                reason=HOLD_REASON_NO_SPEED))
            tau = window_end
            break
        rate_sum = sum(active.values(), Fraction(0))
        slack = sum(pos.values(), Fraction(0)) - boundary_sum
        time_to_boundary = slack / rate_sum if slack > 0 else Fraction(0)
        time_to_close = {side: pos[side] / cap[side] for side in active}
        dt = min(window_end - tau, time_to_boundary,
                 min(time_to_close.values()))
        if dt < 0:
            dt = Fraction(0)
        if dt == 0:
            # 已在边界或已有门扇归零；在占用剩余时间保持不动。
            reason = (HOLD_REASON_BOUNDARY if sum(pos.values()) <= boundary_sum
                      else HOLD_REASON_NO_SPEED)
            segments.append(_segment(
                SEGMENT_HOLD, 'occupied', tau, window_end,
                positions_from=pos, positions_to=pos, speeds=cap, reason=reason))
            tau = window_end
            break
        before = dict(pos)
        for side in SIDES:
            if side in active:
                pos[side] = max(Fraction(0), pos[side] - cap[side] * dt)
        segments.append(_segment(
            SEGMENT_MOVE, 'occupied', tau, tau + dt,
            positions_from=before, positions_to=pos, speeds=cap))
        tau += dt
        if sum(pos.values(), Fraction(0)) <= boundary_sum:
            if tau < window_end:
                segments.append(_segment(
                    SEGMENT_HOLD, 'occupied', tau, window_end,
                    positions_from=pos, positions_to=pos, speeds=cap,
                    reason=HOLD_REASON_BOUNDARY))
            tau = window_end
            break
        if tau >= window_end:
            break

    occupied_end = dict(pos)
    min_net = net_width(occupied_end, deduction)

    # ---- 离开后：剩余时间按速度上限继续关门，到拍末或闭合。 ----
    if window_end < beat_seconds:
        dt = beat_seconds - window_end
        before = dict(pos)
        after = {side: max(Fraction(0), pos[side] - cap[side] * dt)
                 for side in SIDES}
        if any(after[side] != before[side] for side in SIDES):
            segments.append(_segment(
                SEGMENT_MOVE, 'after_exit', window_end, beat_seconds,
                positions_from=before, positions_to=after, speeds=cap))
        pos = after
    return pos, segments, occupied_end, min_net


def _gate_row(positions, pressure, parking, mechanical, gap, beam):
    return egress.passage(
        {side: positions[side] for side in SIDES}, pressure, parking,
        mechanical, gap, beam)


def _admission_skip_reason(course, sample, mechanical_before, ledger):
    if course['waiting'] <= 0:
        return 'QUEUE_EMPTY'
    if ledger['markers']:
        return 'GROUP_OCCUPIED'
    if sample['command'] not in ('HOLD', 'OPEN'):
        return 'COMMAND_NOT_ADMITTING'
    if mechanical_before['lock'] != 'FREE':
        return 'LOCK_NOT_FREE_AT_BEAT_START'
    return 'INTERVAL_NOT_AVAILABLE'


def run_group(course, *, name, tick, ledger0, sample, pressure, parking, gap,
              mechanical_before, leaves):
    """办理一个门组的一拍课目。

    返回 ``(mechanical, motion, ledger, actual_positions)``；``motion`` 已是
    带实际落点与 ``crossing`` 段账的完整运动记录，引擎随后仍调用
    ``drive.finish`` 统一结算入锁见证。
    """
    command = sample['command']
    beam = bool(sample['beam'])
    p0 = {side: as_fraction(leaves[side]['mm']) for side in SIDES}

    # drive 先根据压差、指令与保护状态给出运动（状态切换 + 速度上限 + 原轨迹）。
    mechanical, plan = drive.plan_move(
        mechanical_before, leaves, sample, pressure, parking)
    caps = {side: (as_fraction(plan['speeds'].get(side))
                   if plan['speeds'].get(side) is not None else Fraction(0))
            for side in SIDES}

    ledger = dict(seed_ledger())
    if ledger0:
        ledger.update({k: v for k, v in ledger0.items() if k != 'segments'})
        ledger['arrivals'] = list(ledger0.get('arrivals', []))
        ledger['markers'] = [dict(m) for m in ledger0.get('markers', [])]
    ledger['admitted_this_tick'] = 0
    ledger['arrived_this_tick'] = 0
    ledger['segments'] = []
    ledger['admission'] = None
    ledger['last_tick'] = tick

    marker = None
    occupancy_window = Fraction(0)
    occupancy_kind = None

    if ledger['markers']:
        # 上一拍已承接的在途标记：本拍开头仍在门洞里。
        marker = ledger['markers'][0]
        remaining = as_fraction(marker['remaining_seconds'])
        occupancy_window = min(BEAT_SECONDS, remaining)
        occupancy_kind = 'existing'
    else:
        # 拍初按 A、B 顺序受理候队（共享候队账由 course 在组间传递）。
        eligible = (course['waiting'] > 0
                    and command in ('HOLD', 'OPEN')
                    and mechanical_before['lock'] == 'FREE')
        if eligible:
            candidate_pos = plan['naive_actual'] if command == 'OPEN' else p0
            gate = _gate_row(p0, pressure, parking, mechanical, gap, beam)
            width_start = as_fraction(gate['candidate_width_mm'])
            available = (not gate['reasons']
                         and width_start >= REQUIRED_WIDTH_MM
                         and net_width(p0, beat_deduction(pressure, parking))
                         >= REQUIRED_WIDTH_MM)
            if available:
                seq = int(ledger.get('seq', 0)) + 1
                ledger['seq'] = seq
                marker_id = f'M{seq}'
                enter_time = Fraction(tick - 1)
                marker = dict(
                    id=marker_id,
                    group=name,
                    entered_tick=tick,
                    enter_time=render(enter_time),
                    walk_seconds=render(WALK_SECONDS),
                    remaining_seconds=render(WALK_SECONDS - BEAT_SECONDS),
                    exit_time=render(enter_time + WALK_SECONDS),
                )
                ledger['markers'] = [marker]
                ledger['admitted_this_tick'] = 1
                ledger['admission'] = dict(
                    accepted=True, marker_id=marker_id, tick=tick,
                    enter_time=render(enter_time),
                    required_width_mm=REQUIRED_WIDTH_MM)
                course['waiting'] -= 1
                occupancy_window = BEAT_SECONDS
                occupancy_kind = 'new'
            else:
                ledger['admission'] = dict(
                    accepted=False, tick=tick, reasons=list(gate['reasons'])
                    or ['WIDTH_BELOW_REQUIRED'],
                    candidate_width_mm=render(width_start),
                    required_width_mm=REQUIRED_WIDTH_MM)
        else:
            ledger['admission'] = dict(
                accepted=False, tick=tick,
                reasons=[_admission_skip_reason(course, sample,
                                                 mechanical_before, ledger)])

    # 本拍没有任何门洞占用：原关门/开门轨迹照常执行，保护与入锁走原结算。
    if occupancy_window == 0:
        mechanical, motion = drive.move(mechanical_before, leaves, sample,
                                        pressure, parking)
        ledger['segments'] = []
        return mechanical, motion, ledger, {side: as_fraction(motion['actual_mm'][side])
                                           for side in SIDES}

    deduction = beat_deduction(pressure, parking)
    boundary_sum = REQUIRED_WIDTH_MM + deduction
    closing = command.endswith('CLOSE')

    if closing:
        actual, segments, occupied_end, min_net = simulate_closing(
            p0, caps, occupancy_window, boundary_sum, deduction)
    else:
        # HOLD 无位移；OPEN/MANUAL_OPEN 只会增大开度，占用区间净宽单调不减。
        actual = {side: as_fraction(plan['naive_actual'][side]) for side in SIDES}
        segments = [_segment(
            SEGMENT_MOVE if actual != p0 else SEGMENT_HOLD,
            'occupied', Fraction(0), BEAT_SECONDS,
            positions_from=p0, positions_to=actual,
            speeds=caps if any(caps.values()) else None,
            reason=None if actual != p0 else 'HOLD')]
        occupied_end = p0
        min_net = net_width(p0, deduction)

    # 占用内任意时刻都须符合原通行门禁（门禁原因与门位无关，取占用末点复算宽度）。
    gate = _gate_row(occupied_end, pressure, parking, mechanical, gap, beam)
    reasons = list(gate['reasons'])
    if min_net < REQUIRED_WIDTH_MM:
        reasons.append('CROSSING_WIDTH_BELOW_300')
    if reasons:
        raise CrossingBlocked(
            'CROSSING_UNSAFE_ROLLBACK', reasons, tick=tick, group=name)

    pinch = bool(beam and command == 'CLOSE'
                 and any(actual[side] < p0[side] for side in SIDES))
    motion = drive.finalize_motion(mechanical, plan, actual, pinch=pinch)
    motion['crossing'] = dict(
        policy='BOUNDARY_FIRST_PAUSE',
        constrained=True,
        course=COURSE_ID,
        required_width_mm=REQUIRED_WIDTH_MM,
        deduction_mm=render(deduction),
        boundary_sum_mm=render(boundary_sum),
        occupancy_window_s=render(occupancy_window),
        occupancy_kind=occupancy_kind,
        marker_id=marker['id'] if marker else None,
        min_net_width_mm=render(min_net),
        segments=segments,
    )
    ledger['segments'] = segments

    # 在途标记走满固定一秒半才计到达；半秒粒度保留。
    if occupancy_kind == 'existing':
        remaining = as_fraction(marker['remaining_seconds'])
        remaining_after = remaining - BEAT_SECONDS
        if remaining_after <= 0:
            arrival_time = as_fraction(marker['exit_time'])
            ledger['arrivals'].append(dict(
                id=marker['id'], tick=tick, arrival_time=render(arrival_time)))
            ledger['arrived_this_tick'] = 1
            ledger['arrived_total'] = int(ledger.get('arrived_total', 0)) + 1
            ledger['markers'] = []
        else:
            marker['remaining_seconds'] = render(remaining_after)
            ledger['markers'] = [marker]

    return mechanical, motion, ledger, actual


def finish_course(course, groups, old_queue):
    """汇总拍末候队/在途/到达三类人数与完成时刻，构造场景级 queue 账与摘要。"""
    initial = int(old_queue['initial'])
    waiting = int(course['waiting'])
    in_transit = 0
    arrived_total = 0
    admitted_this_tick = 0
    arrived_this_tick = 0
    arrival_times = []
    for record in groups.values():
        ledger = record.get('crossing')
        if not ledger:
            continue
        in_transit += len(ledger.get('markers', []))
        arrived_total += int(ledger.get('arrived_total', 0))
        admitted_this_tick += int(ledger.get('admitted_this_tick', 0))
        arrived_this_tick += int(ledger.get('arrived_this_tick', 0))
        arrival_times.extend(as_fraction(item['arrival_time'])
                             for item in ledger.get('arrivals', []))

    complete_seconds = None
    if waiting == 0 and in_transit == 0 and arrived_total == initial and arrival_times:
        complete_seconds = max(arrival_times)

    width_mm = sum(as_fraction(record['passage']['width_mm'])
                   for record in groups.values()
                   if record.get('passage') is not None)
    capacity = sum(int(record['passage']['capacity'])
                   for record in groups.values()
                   if record.get('passage') is not None)

    queue = dict(
        initial=initial,
        waiting_before=int(old_queue['remaining']),
        remaining=waiting,
        departed=initial - waiting,
        admitted_this_tick=admitted_this_tick,
        arrived_this_tick=arrived_this_tick,
        arrived_total=arrived_total,
        in_transit=in_transit,
        passed=arrived_total,
        width_mm=render(width_mm) if width_mm.denominator != 1 else width_mm.numerator,
        capacity=capacity,
        estimated_seconds=0 if waiting == 0 else None,
        actual_seconds=complete_seconds,
    )
    summary = dict(
        course=COURSE_ID,
        enabled=True,
        walk_seconds=render(WALK_SECONDS),
        required_width_mm=REQUIRED_WIDTH_MM,
        markers_per_group=MARKERS_PER_GROUP,
        counts=dict(initial=initial, waiting=waiting,
                    in_transit=in_transit, arrived_total=arrived_total),
        waiting=waiting,
        in_transit=in_transit,
        admitted_this_tick=admitted_this_tick,
        arrived_this_tick=arrived_this_tick,
        arrived_total=arrived_total,
        complete_seconds=render(complete_seconds) if complete_seconds is not None else None,
        groups={name: dict(
            markers=record['crossing'].get('markers', []),
            arrived_this_tick=record['crossing'].get('arrived_this_tick', 0),
            arrived_total=record['crossing'].get('arrived_total', 0))
            for name, record in groups.items() if record.get('crossing')},
    )
    return queue, summary
