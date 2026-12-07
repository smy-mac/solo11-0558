"""屏蔽门演练讲义的核定、发布与查阅。

讲义只公开经核定的条件与读数，掩住指定门组在受保护拍的压差方向。
每次发布前，都要在同一份讲义历次已经公开的条件与读数之上重新核定：
必须同时找得到两条从种子拍走到最后一个已公开拍次的合法联合轨迹，
分别在受保护拍给出严格正、严格负的压差，否则整笔申请退回，不留部分记录。
"""

from contextlib import contextmanager
from copy import deepcopy
from fractions import Fraction

from . import engine
from .input import InputError, dump, load as json_load, validate_id
from .store import connect, transaction

HANDOUT_TABLES = (
    '''CREATE TABLE handouts(handout_id TEXT PRIMARY KEY, source_scene TEXT NOT NULL,
       protect_group TEXT NOT NULL, protect_tick INTEGER NOT NULL, document TEXT NOT NULL)''',
    '''CREATE TABLE handout_issues(handout_id TEXT, issue INTEGER NOT NULL,
       document TEXT NOT NULL, PRIMARY KEY(handout_id,issue),
       FOREIGN KEY(handout_id) REFERENCES handouts(handout_id))''',
)
MAX_CANDIDATES = 4
MAX_CANDIDATE_TABLES = 8


class HandoutError(InputError):
    pass


@contextmanager
def _handout_db(path):
    with connect(path) as conn:
        yield conn


def _ensure_tables(conn):
    existing = {row['name'] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table'")}
    if 'handouts' in existing:
        if 'handout_issues' not in existing:
            raise HandoutError('SCHEMA_VERSION')
        return
    for statement in HANDOUT_TABLES:
        conn.execute(statement)


def _expect(data, keys, label):
    if not isinstance(data, dict) or set(data) != set(keys):
        raise HandoutError(f'INVALID_FIELDS expected {", ".join(sorted(keys))} ({label})')


def _int_in(value, low, high, label):
    if type(value) is not int or value < low or value > high:
        raise HandoutError(f'INVALID_FIELD {label}')
    return value


def _parse_ticks(value, label, allow_empty):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise HandoutError(f'INVALID_FIELD {label}')
    ticks = []
    for item in value:
        ticks.append(_int_in(item, 1, 120, label))
    if len(set(ticks)) != len(ticks):
        raise HandoutError(f'INVALID_FIELD {label}')
    return ticks


def _parse_excitation(node):
    if not isinstance(node, dict):
        raise HandoutError('INVALID_FIELDS excitation')
    if set(node) == {'exact_pa'}:
        return dict(exact_pa=_int_in(node['exact_pa'], -1000, 1000, 'exact_pa'))
    if set(node) == {'candidate_pa'}:
        values = node['candidate_pa']
        if (not isinstance(values, list) or not 2 <= len(values) <= MAX_CANDIDATES
                or any(type(v) is not int or not -1000 <= v <= 1000 for v in values)
                or len(set(values)) != len(values)):
            raise HandoutError('INVALID_FIELD candidate_pa')
        return dict(candidate_pa=sorted(values))
    raise HandoutError('INVALID_FIELDS excitation')


def _fraction(value, label):
    if type(value) is int:
        return Fraction(value)
    if type(value) is not str:
        raise HandoutError(f'INVALID_FIELD {label}')
    try:
        result = Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise HandoutError(f'INVALID_FIELD {label}') from error
    if result < 0:
        raise HandoutError(f'INVALID_FIELD {label}')
    return result


def _width_policy(request):
    """返回 ('auto', None) | ('withhold', None) | ('exact', {tick: Fraction})。"""
    mode = request.get('width_policy', 'auto')
    if mode not in ('auto', 'withhold', 'exact'):
        raise HandoutError('INVALID_FIELD width_policy')
    if mode != 'exact':
        if 'widths' in request:
            raise HandoutError('INVALID_FIELDS widths')
        return mode, None
    raw = request.get('widths')
    if not isinstance(raw, dict) or not raw:
        raise HandoutError('INVALID_FIELDS widths')
    widths = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.isdigit():
            raise HandoutError('INVALID_FIELD widths')
        widths[int(key)] = _fraction(value, f'widths.{key}')
    return mode, widths


def _validate_open(request):
    keys = {'handout_id', 'source_scene', 'protect_group', 'protect_tick',
            'ticks', 'excitation', 'width_policy'}
    optional = {'widths'} if request.get('width_policy') == 'exact' else set()
    _expect(request, keys | optional, 'open')
    validate_id(request['handout_id'])
    validate_id(request['source_scene'])
    if request['protect_group'] not in ('A', 'B'):
        raise HandoutError('INVALID_FIELD protect_group')
    protect_tick = _int_in(request['protect_tick'], 1, 120, 'protect_tick')
    ticks = _parse_ticks(request['ticks'], 'ticks', False)
    if ticks != list(range(1, len(ticks) + 1)):
        raise HandoutError('TICK_SEQUENCE')
    excitation = request['excitation']
    if not isinstance(excitation, dict) or set(excitation) != set(map(str, ticks)):
        raise HandoutError('INVALID_FIELDS excitation')
    parsed = {}
    table_count = 0
    group = request['protect_group']
    for tick in ticks:
        node = excitation[str(tick)]
        if not isinstance(node, dict) or set(node) != {group}:
            raise HandoutError('INVALID_GROUPS')
        disclosure = _parse_excitation(node[group])
        if 'candidate_pa' in disclosure:
            table_count += 1
        parsed[tick] = disclosure
    if table_count > MAX_CANDIDATE_TABLES:
        raise HandoutError('CANDIDATE_TABLE_LIMIT')
    policy, widths = _width_policy(request)
    if widths is not None and any(tick not in ticks for tick in widths):
        raise HandoutError('INVALID_FIELD widths')
    return dict(kind='open', handout_id=request['handout_id'], source_scene=request['source_scene'],
                protect_group=group, protect_tick=protect_tick,
                ticks=ticks, excitation=parsed, width_policy=policy, requested_widths=widths)


def _validate_append(request, document):
    keys = {'handout_id', 'ticks', 'excitation', 'width_policy'}
    optional = {'widths'} if request.get('width_policy') == 'exact' else set()
    _expect(request, keys | optional, 'append')
    validate_id(request['handout_id'])
    group = document['protection']['group']
    head = document['head_tick']
    new_ticks = _parse_ticks(request['ticks'], 'ticks', True)
    if new_ticks and new_ticks != list(range(head + 1, head + 1 + len(new_ticks))):
        raise HandoutError('TICK_SEQUENCE')
    excitation = request['excitation']
    if not isinstance(excitation, dict):
        raise HandoutError('INVALID_FIELDS excitation')
    parsed = {}
    extra_tables = 0
    for key, node in excitation.items():
        if not key.isdigit():
            raise HandoutError('INVALID_FIELDS excitation')
        tick = int(key)
        if tick not in new_ticks:
            raise HandoutError('INVALID_FIELDS excitation')
        if not isinstance(node, dict) or set(node) != {group}:
            raise HandoutError('INVALID_GROUPS')
        disclosure = _parse_excitation(node[group])
        if 'candidate_pa' in disclosure:
            extra_tables += 1
        parsed[tick] = disclosure
    if set(parsed) != set(new_ticks):
        raise HandoutError('INVALID_FIELDS excitation')
    used = sum(1 for tick in document['conditions']
               if 'candidate_pa' in document['conditions'][tick]['groups'][group]['excitation'])
    if used + extra_tables > MAX_CANDIDATE_TABLES:
        raise HandoutError('CANDIDATE_TABLE_LIMIT')
    policy, widths = _width_policy(request)
    if widths is not None and any(tick > head + len(new_ticks) for tick in widths):
        raise HandoutError('INVALID_FIELD widths')
    if not new_ticks and (not widths or policy != 'exact'):
        raise HandoutError('HANDOUT_EMPTY_ISSUE')
    return dict(kind='append', handout_id=request['handout_id'], ticks=new_ticks,
                excitation=parsed, width_policy=policy, requested_widths=widths)


def _normalize(document):
    """数据库 JSON 往返后把字符串拍号键还原为整数、宽度还原为 Fraction。"""
    document['head_tick'] = int(document['head_tick'])
    document['protection']['tick'] = int(document['protection']['tick'])
    conditions = {}
    for key, value in document['conditions'].items():
        conditions[int(key)] = value
    document['conditions'] = conditions
    readings = {}
    for key, rows in document['readings'].items():
        tick = int(key)
        for row in rows.values():
            if row['width_mm'] is not None:
                row['width_mm'] = Fraction(row['width_mm'])
        readings[tick] = rows
    document['readings'] = readings
    for item in document['issues']:
        item['issue'] = int(item['issue'])
        item['ticks'] = [int(tick) for tick in item['ticks']]
    return document


def _scene_requests(conn, scene):
    row = conn.execute('SELECT mode FROM scenes WHERE id=?', (scene,)).fetchone()
    if row is None:
        raise HandoutError('SCENE_NOT_FOUND')
    if row['mode'] != 'joint':
        raise HandoutError('WRONG_MODE')
    return {event['tick']: json_load(event['request'])
            for event in conn.execute('SELECT tick,request FROM events WHERE scene=? ORDER BY tick',
                                      (scene,))}


def _truth(conn, scene, tick, group):
    row = conn.execute('SELECT data FROM snapshots WHERE scene=? AND tick=?',
                       (scene, tick)).fetchone()
    if row is None:
        raise HandoutError('SNAPSHOT_NOT_FOUND')
    passage = json_load(row['data'])['groups'][group]['passage']
    return dict(passed=passage['passed'], width=Fraction(passage['width_mm']))


def _candidate_values(disclosure, truth_pulse):
    if 'exact_pa' in disclosure:
        if disclosure['exact_pa'] != truth_pulse:
            raise HandoutError('EXACT_PULSE_MISMATCH')
        return (truth_pulse,)
    values = tuple(disclosure['candidate_pa'])
    if truth_pulse not in values:
        raise HandoutError('CANDIDATE_TRUTH_MISSING')
    return values


def feasible(requests, conditions, readings, group, protect_tick, head):
    """判断公开内容是否同时留有严格正、严格负两条从种子走到 head 的合法轨迹。"""
    seed_request = requests[0]
    groups = sorted(seed_request['groups'])
    if group not in groups:
        raise HandoutError('INVALID_FIELD protect_group')
    signs = set()

    def walk(tick, state, protected_sign):
        if signs == {1, -1}:
            return
        if tick == protect_tick + 1:
            pressure = state['groups'][group]['load']['pressure_pa']
            protected_sign = 1 if pressure > 0 else -1 if pressure < 0 else 0
        if tick > head:
            if protected_sign in (1, -1):
                signs.add(protected_sign)
            return
        request = requests[tick]
        options = {}
        for name in groups:
            truth_pulse = request['groups'][name]['pulse_pa']
            options[name] = (_candidate_values(conditions[tick]['groups'][name]['excitation'],
                                               truth_pulse)
                             if name == group else (truth_pulse,))
        chosen = {}

        def expand(index):
            if signs == {1, -1}:
                return
            if index == len(groups):
                simulated = deepcopy(request)
                for name in groups:
                    simulated['groups'][name]['pulse_pa'] = chosen[name]
                next_state = engine.advance(state, 'joint', simulated)
                for name in groups:
                    passage = next_state['groups'][name]['passage']
                    public = readings[tick][name]
                    if passage['passed'] != public['passed']:
                        return
                    if public['width_mm'] is not None and Fraction(passage['width_mm']) != public['width_mm']:
                        return
                walk(tick + 1, next_state, protected_sign)
                return
            name = groups[index]
            for value in options[name]:
                chosen[name] = value
                expand(index + 1)
                if signs == {1, -1}:
                    return

        expand(0)

    walk(1, engine.seed(seed_request), 0)
    return signs == {1, -1}


def _seed_conditions(seed_request):
    return dict(
        people=seed_request['people'],
        groups={name: dict(left_mm=sample['left_mm'], right_mm=sample['right_mm'],
                           left_speed=sample['left_speed'], right_speed=sample['right_speed'],
                           locked=sample['locked'])
                for name, sample in sorted(seed_request['groups'].items())},
    )


def _build_conditions(requests, ticks, excitation, group):
    conditions = {}
    for tick in ticks:
        request = requests[tick]
        groups = {}
        for name in sorted(request['groups']):
            disclosure = excitation[tick] if name == group else dict(
                exact_pa=request['groups'][name]['pulse_pa'])
            groups[name] = dict(
                command=request['groups'][name]['command'],
                powered=request['groups'][name]['powered'],
                beam=request['groups'][name]['beam'],
                gap=request['groups'][name]['gap'],
                excitation=disclosure,
            )
        conditions[tick] = dict(stop_mm=request['stop_mm'], groups=groups)
    return conditions


def _public_document(document):
    """讲义输出只带公开条件与准发读数，不带任何原始报文或内部推演数据。"""
    return dict(
        handout_id=document['handout_id'],
        source_scene=document['source_scene'],
        protection=dict(group=document['protection']['group'],
                        tick=document['protection']['tick']),
        head_tick=document['head_tick'],
        seed_conditions=document['seed_conditions'],
        conditions=document['conditions'],
        readings=document['readings'],
        issues=document['issues'],
    )


def _issue(conn, plan, existing=None):
    scene = plan['source_scene'] if existing is None else existing['source_scene']
    requests = _scene_requests(conn, scene)
    scene_head = conn.execute('SELECT tick FROM scenes WHERE id=?', (scene,)).fetchone()['tick']
    if existing is None:
        group = plan['protect_group']
        protect_tick = plan['protect_tick']
        if protect_tick not in plan['ticks']:
            raise HandoutError('PROTECTED_TICK_NOT_OPEN')
        conditions = _build_conditions(requests, plan['ticks'], plan['excitation'], group)
        readings = {}
        issue_no = 1
    else:
        group = existing['protection']['group']
        protect_tick = existing['protection']['tick']
        if any(tick > scene_head for tick in plan['ticks']):
            raise HandoutError('TICK_SEQUENCE')
        conditions = dict(existing['conditions'])
        conditions.update(_build_conditions(requests, plan['ticks'], plan['excitation'], group))
        readings = {tick: {name: dict(row) for name, row in rows.items()}
                    for tick, rows in existing['readings'].items()}
        issue_no = existing['issues'][-1]['issue'] + 1
    head = max(conditions)

    # 每拍至少发布实过人数，人数必须照实从账上快照交出。
    candidate_readings = {tick: {} for tick in conditions}
    candidate_readings.update(readings)
    for tick in conditions:
        if tick in readings:
            continue
        for name in sorted(requests[tick]['groups']):
            truth = _truth(conn, scene, tick, name)
            candidate_readings[tick][name] = dict(passed=truth['passed'], width_mm=None)

    # 先核人数：人数连同已公开条件若已确定受保护方向，整笔退回。
    if not feasible(requests, conditions, candidate_readings, group, protect_tick, head):
        raise HandoutError('HANDOUT_DIRECTION_REVEALED')

    # 净宽发布策略。auto 是稳定默认依据：按拍次、门组的固定顺序逐张尝试把账上
    # 精确宽度加入发布集，每次都重新核定两条正负轨迹，放得下才发、放不下暂缓；
    # 结果随提交固定，重复查阅不会重新选择精度。
    policy = plan['width_policy']
    requested = plan['requested_widths'] or {}
    if policy == 'exact':
        for tick, width in requested.items():
            if tick not in conditions:
                raise HandoutError('INVALID_FIELD widths')
            for name in sorted(requests[tick]['groups']):
                truth = _truth(conn, scene, tick, name)
                if width != truth['width']:
                    raise HandoutError('WIDTH_NOT_LEDGER_VALUE')
                candidate_readings[tick].setdefault(
                    name, dict(passed=truth['passed'], width_mm=None))
                candidate_readings[tick][name]['width_mm'] = width
        if not feasible(requests, conditions, candidate_readings, group, protect_tick, head):
            raise HandoutError('HANDOUT_DIRECTION_REVEALED')
    elif policy == 'auto':
        for tick in sorted(conditions):
            for name in sorted(requests[tick]['groups']):
                truth = _truth(conn, scene, tick, name)
                trial = {t: {g: dict(row) for g, row in rows.items()}
                         for t, rows in candidate_readings.items()}
                trial[tick][name]['width_mm'] = truth['width']
                if feasible(requests, conditions, trial, group, protect_tick, head):
                    candidate_readings = trial
        # withhold：净宽全部暂缓，只交人数。

    head_tick = max(conditions)
    if existing is None:
        document = dict(
            handout_id=plan['handout_id'], source_scene=scene,
            protection=dict(group=group, tick=protect_tick),
            head_tick=head_tick,
            seed_conditions=_seed_conditions(requests[0]),
            conditions=conditions, readings=candidate_readings,
            issues=[dict(issue=1, ticks=plan['ticks'], width_policy=policy,
                         reissued_widths=[])],
        )
        conn.execute('INSERT INTO handouts VALUES (?,?,?,?,?)',
                     (document['handout_id'], scene, group, protect_tick, dump(document)))
        conn.execute('INSERT INTO handout_issues VALUES (?,?,?)',
                     (document['handout_id'], 1, dump(_public_document(document))))
    else:
        document = existing
        document['head_tick'] = head_tick
        document['conditions'] = conditions
        document['readings'] = candidate_readings
        document['issues'].append(dict(
            issue=issue_no, ticks=plan['ticks'], width_policy=policy,
            reissued_widths=sorted(requested)))
        conn.execute('UPDATE handouts SET document=? WHERE handout_id=?',
                     (dump(document), document['handout_id']))
        conn.execute('INSERT INTO handout_issues VALUES (?,?,?)',
                     (document['handout_id'], issue_no, dump(_public_document(document))))
    return _public_document(document)


def issue(path, request):
    with _handout_db(path) as conn, transaction(conn):
        _ensure_tables(conn)
        handout_id = request.get('handout_id') if isinstance(request, dict) else None
        row = (conn.execute('SELECT document FROM handouts WHERE handout_id=?', (handout_id,))
               .fetchone() if handout_id is not None else None)
        if row is None:
            plan = _validate_open(request)
            if conn.execute('SELECT 1 FROM handouts WHERE handout_id=?',
                            (plan['handout_id'],)).fetchone():
                raise HandoutError('HANDOUT_EXISTS')
            return _issue(conn, plan)
        return _issue(conn, _validate_append(request, _normalize(json_load(row['document']))),
                      _normalize(json_load(row['document'])))


def show(path, handout_id):
    validate_id(handout_id)
    with _handout_db(path) as conn, transaction(conn, immediate=False):
        existing = {row['name'] for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'")}
        if 'handouts' not in existing:
            raise HandoutError('HANDOUT_NOT_FOUND')
        row = conn.execute('SELECT document FROM handouts WHERE handout_id=?',
                           (handout_id,)).fetchone()
        if row is None:
            raise HandoutError('HANDOUT_NOT_FOUND')
        return _public_document(_normalize(json_load(row['document'])))
