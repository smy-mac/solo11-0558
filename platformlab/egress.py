def gap_update(old, occupied):
    b = min(2, old['occupied_count'] + 1) if occupied else 0
    c = 0 if occupied else min(2, old['clear_count'] + 1)
    latched = b == 2 or (old['latched'] and c < 2)
    return dict(occupied=occupied, occupied_count=b, clear_count=c, latched=latched,
                status='LATCHED' if latched else 'SUSPECT' if occupied else 'CLEAR')


def passage(positions, pressure, parking, state, gap, beam):
    candidate = max(0, sum(positions.values()) - 2 * pressure['deformation_mm']
                    - abs(parking['stop_mm']))
    checks = (
        (not parking['aligned'], 'MISALIGNED'),
        (bool(state['isolation']), 'ISOLATED'),
        (gap['status'] != 'CLEAR', 'GAP_NOT_CLEAR'),
        (beam, 'BEAM_BLOCKED'),
        (state['lock'] != 'FREE', 'LOCK_NOT_FREE'),
        (state['phase'] == 'RECOVERY', 'RECOVERY_REQUIRED'),
        (not state['powered'] and state['phase'] != 'MANUAL', 'MANUAL_REQUIRED'),
    )
    reasons = [code for blocked, code in checks if blocked]
    width = 0 if reasons else candidate
    return dict(candidate_width_mm=candidate, width_mm=width, capacity=width // 200,
                reasons=reasons)


def allocate(queue, passages, tick):
    waiting = remaining = queue['remaining']
    capacity = sum(row['capacity'] for row in passages.values())
    for row in passages.values():
        row['passed'] = min(remaining, row['capacity'])
        remaining -= row['passed']
    finished = queue['actual_seconds']
    if finished is None and remaining == 0:
        finished = tick
    return dict(initial=queue['initial'], waiting_before=waiting, remaining=remaining,
                departed=queue['initial'] - remaining, passed=waiting - remaining,
                width_mm=sum(row['width_mm'] for row in passages.values()), capacity=capacity,
                estimated_seconds=(waiting + capacity - 1) // capacity if capacity else
                None if waiting else 0, actual_seconds=finished)
