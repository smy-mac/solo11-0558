from collections import Counter

from .input import InputError, load, validate_id

SIGN_FIELDS = ('scene_id', 'event_id', 'tick', 'group', 'name')


def load_roster(conn, scene):
    rows = conn.execute('SELECT name,groups FROM rosters WHERE scene=? ORDER BY position', (scene,)).fetchall()
    if not rows:
        return None
    return {row['name']: frozenset(load(row['groups'])) for row in rows}


def load_signatures(conn, scene):
    rows = conn.execute('SELECT tick,group_id,name,event_id FROM rollcalls WHERE scene=? '
                        'ORDER BY tick,group_id,name', (scene,)).fetchall()
    return [dict(tick=row['tick'], group=row['group_id'], name=row['name'], event_id=row['event_id'])
            for row in rows]


def load_passages(conn, scene):
    passages = Counter()
    for row in conn.execute('SELECT tick,group_id,data FROM passages WHERE scene=?', (scene,)):
        passages[(row['tick'], row['group_id'])] = load(row['data'])['passed']
    return passages


def door_groups(conn, scene):
    rows = conn.execute('SELECT group_id FROM door_groups WHERE scene=? ORDER BY group_id', (scene,))
    return [row['group_id'] for row in rows]


def ledger_balanced(roster, passages, signatures):
    used = Counter()
    signed = set()
    for signature in signatures:
        name, group = signature['name'], signature['group']
        if name in signed or group not in roster.get(name, ()):
            return False
        signed.add(name)
        key = (signature['tick'], group)
        used[key] += 1
        if used[key] > passages.get(key, 0):
            return False
    open_slots = Counter()
    for key, passed in passages.items():
        if passed > used.get(key, 0):
            open_slots[key[1]] += passed - used.get(key, 0)
    remaining = [allowed for name, allowed in roster.items() if name not in signed]
    groups = sorted({group for allowed in roster.values() for group in allowed} | set(open_slots))
    # Hall's condition: every subset of door groups must have enough eligible people
    # left to cover its unsigned slots. Exact here because a scene has at most A and B.
    for mask in range(1, 1 << len(groups)):
        subset = {groups[index] for index in range(len(groups)) if mask & 1 << index}
        demand = sum(open_slots[group] for group in subset)
        supply = sum(1 for allowed in remaining if allowed & subset)
        if demand > supply:
            return False
    return True


def rostered(conn, scene):
    row = conn.execute('SELECT tick FROM scenes WHERE id=?', (scene,)).fetchone()
    if row is None:
        raise InputError('SCENE_NOT_FOUND')
    roster = load_roster(conn, scene)
    if roster is None:
        raise InputError('ROSTER_NOT_FOUND')
    return row['tick'], roster


def verify(conn, scene, state, tick):
    roster = load_roster(conn, scene)
    if roster is None:
        return
    passages = load_passages(conn, scene)
    for name, group in state['groups'].items():
        passage = group['passage']
        if passage is not None:
            passages[(tick, name)] = passage['passed']
    if not ledger_balanced(roster, passages, load_signatures(conn, scene)):
        raise InputError('ROLLCALL_IMBALANCE')


def feasible_names(roster, passages, signatures, tick, group):
    used = Counter((signature['tick'], signature['group']) for signature in signatures)
    if tick is None:
        room = [key for key in sorted(passages) if key[1] == group and used[key] < passages[key]]
        if not room:
            return []
        tick = room[0][0]
    elif used[(tick, group)] >= passages.get((tick, group), 0):
        return []
    signed = {signature['name'] for signature in signatures}
    names = []
    for name, allowed in roster.items():
        if name in signed or group not in allowed:
            continue
        probe = [*signatures, dict(tick=tick, group=group, name=name)]
        if ledger_balanced(roster, passages, probe):
            names.append(name)
    return names


def recommend(roster, candidates):
    if not candidates:
        return None
    position = {name: index for index, name in enumerate(roster)}
    return min(candidates, key=lambda name: (len(roster[name]), position[name]))


def sheet(conn, scene, tick, group):
    validate_id(group)
    if type(tick) is not int or not 1 <= tick <= 120:
        raise InputError('TICK_SEQUENCE')
    current, roster = rostered(conn, scene)
    if tick > current:
        raise InputError('TICK_SEQUENCE')
    if group not in door_groups(conn, scene):
        raise InputError('ROLLCALL_GROUP')
    signatures = load_signatures(conn, scene)
    passages = load_passages(conn, scene)
    candidates = feasible_names(roster, passages, signatures, tick, group)
    recommendation = recommend(roster, candidates)
    after = {}
    if recommendation is not None:
        extended = [*signatures, dict(tick=tick, group=group, name=recommendation)]
        for other in door_groups(conn, scene):
            names = feasible_names(roster, passages, extended, None, other)
            if names:
                after[other] = names
    return dict(scene_id=scene, tick=tick, group=group,
                signed=[dict(tick=row['tick'], group=row['group'], name=row['name'],
                             event_id=row['event_id']) for row in signatures],
                candidates=candidates, recommendation=recommendation, after=after)


def sign(conn, scene, event, request):
    if set(request) != set(SIGN_FIELDS):
        raise InputError(f'INVALID_FIELDS expected {", ".join(sorted(SIGN_FIELDS))}')
    validate_id(request['group'])
    tick, group, name = request['tick'], request['group'], request['name']
    if type(tick) is not int or not 1 <= tick <= 120:
        raise InputError('TICK_SEQUENCE')
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise InputError('ROLLCALL_NAME')
    current, roster = rostered(conn, scene)
    if tick > current:
        raise InputError('TICK_SEQUENCE')
    if group not in door_groups(conn, scene):
        raise InputError('ROLLCALL_GROUP')
    if name not in roster:
        raise InputError('ROLLCALL_NAME')
    signatures = load_signatures(conn, scene)
    if any(signature['name'] == name for signature in signatures):
        raise InputError('ROLLCALL_USED')
    passages = load_passages(conn, scene)
    used = sum(1 for signature in signatures
               if signature['tick'] == tick and signature['group'] == group)
    if used >= passages.get((tick, group), 0):
        raise InputError('ROLLCALL_SLOT')
    signatures.append(dict(tick=tick, group=group, name=name, event_id=event))
    if not ledger_balanced(roster, passages, signatures):
        raise InputError('ROLLCALL_IMBALANCE')
    signed = [dict(tick=row['tick'], group=row['group'], name=row['name'])
              for row in sorted(signatures, key=lambda row: (row['tick'], row['group'], row['name']))]
    return dict(scene_id=scene, event_id=event, tick=tick, group=group, name=name, signed=signed)
