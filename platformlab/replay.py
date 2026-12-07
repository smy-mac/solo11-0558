from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from . import store
from .input import Conflict, InputError, load, validate_id


def difference(actual, expected, field):
    if type(actual) is not type(expected):
        return field
    if isinstance(actual, dict):
        for key in sorted(actual.keys() | expected.keys()):
            location = f'{field}.{key}' if field else key
            if key not in actual or key not in expected:
                return location
            found = difference(actual[key], expected[key], location)
            if found:
                return found
    elif actual != expected:
        return field
    return None


def ledger(conn, scene, table):
    primary = sorted((row['pk'], row['name']) for row in conn.execute(f'PRAGMA table_info({table})') if row['pk'])
    owner = 'id' if table == 'scenes' else 'scene'
    result = {}
    for row in conn.execute(f'SELECT * FROM {table} WHERE {owner}=?', (scene,)):
        data = dict(row)
        for field in ('data', 'request', 'receipt'):
            if field in data:
                raw = data[field]
                try:
                    data[field] = load(raw)
                except (InputError, TypeError, ValueError):
                    data[field] = raw
        result[tuple(row[name] for _, name in primary)] = data
    return result


def invariants(snapshot, previous):
    queue = snapshot['queue']
    if queue['initial'] != queue['departed'] + queue['remaining']:
        return 'queues', 'remaining'
    crossing_groups = [group for group in snapshot['groups'].values() if group.get('crossing')]
    if crossing_groups:
        waiting = queue['remaining']
        in_transit = sum(len(group['crossing'].get('markers', []))
                         for group in crossing_groups)
        arrived = sum(int(group['crossing'].get('arrived_total', 0))
                      for group in crossing_groups)
        if queue['initial'] != waiting + in_transit + arrived:
            return 'crossings', 'conservation'
        if queue['departed'] != in_transit + arrived:
            return 'crossings', 'departed'
        for name, group in snapshot['groups'].items():
            ledger = group['crossing']
            if len(ledger.get('markers', [])) > ledger.get('capacity_markers', 1):
                return 'crossings', f'{name}.capacity'
            mech = group['mechanical']
            if mech['lock'] == 'ENGAGED' and any(leaf['mm'] for leaf in group['leaves'].values()):
                return 'leaves', f'{name}.mm'
            if mech['isolation'] and group['passage'] and (
                    group['passage'].get('passed') or group['passage'].get('capacity')):
                return 'passages', f'{name}.passed'
        return None
    passages = [group['passage'] for group in snapshot['groups'].values() if group['passage'] is not None]
    if passages and (queue['passed'] != sum(row['passed'] for row in passages)
                     or queue['waiting_before'] - queue['passed'] != queue['remaining']
                     or previous['remaining'] != queue['waiting_before']):
        return 'queues', 'passed'
    for name, group in snapshot['groups'].items():
        mech = group['mechanical']
        if mech['lock'] == 'ENGAGED' and any(leaf['mm'] for leaf in group['leaves'].values()):
            return 'leaves', f'{name}.mm'
        if mech['isolation'] and group['passage'] and (group['passage']['passed'] or group['passage']['capacity']):
            return 'passages', f'{name}.passed'
    return None


def audit(path, scene):
    validate_id(scene)
    with store.connect(path, readonly=True) as source, store.transaction(source, immediate=False):
        head = source.execute('SELECT tick FROM scenes WHERE id=?', (scene,)).fetchone()
        events = list(source.execute('SELECT * FROM events WHERE scene=? ORDER BY tick', (scene,)))
        if not head and not events:
            raise InputError('SCENE_NOT_FOUND')
        return compare(source, scene, events, head['tick'] if head else 0)


def compare(source, scene, events, last_tick):
    discrepancies = []
    with TemporaryDirectory(prefix='platformlab-replay-') as tmp:
        path = Path(tmp) / 'replay.db'
        store.init(path)
        for row in events:
            try:
                req = load(row['request'])
                if row['entry'] not in ('seed', 'step', 'drive', 'wave', 'egress') or req['scene_id'] != scene:
                    raise InputError('INVALID_EVENT')
                store.apply(path, row['entry'], req)
            except (InputError, Conflict, sqlite3.Error, KeyError, TypeError, ValueError):
                discrepancies.append((row['tick'], 'events', 'request'))
                break
        with store.connect(path, readonly=True) as replay:
            for table in store.TABLES:
                actual, expected = (ledger(conn, scene, table) for conn in (source, replay))
                for key in actual.keys() | expected.keys():
                    row = actual.get(key, expected.get(key))
                    tick = row.get('tick', 0)
                    if table == 'scenes':
                        tick = max(actual.get(key, row)['tick'], expected.get(key, row)['tick'])
                    # Later rows have no replay counterpart once an invalid event stops replay.
                    if discrepancies and tick > min(item[0] for item in discrepancies) and key not in expected:
                        continue
                    field = difference(actual.get(key), expected.get(key), '')
                    if actual.get(key) != expected.get(key) or field:
                        discrepancies.append((tick, table, field or 'row'))
        previous = None
        for tick in range(len(events)):
            if discrepancies and tick >= min(item[0] for item in discrepancies):
                break
            try:
                snap = store.one(source, 'snapshots', scene, tick)
                broken = invariants(snap, previous)
                if broken:
                    discrepancies.append((tick, *broken))
                previous = snap['queue']
            except (KeyError, TypeError, InputError):
                discrepancies.append((tick, 'snapshots', 'data'))
    if discrepancies:
        tick, entity, field = min(discrepancies)
        return dict(ok=False, scene_id=scene, tick=tick, entity=entity, field=field)
    return dict(ok=True, scene_id=scene, tick=last_tick, events=len(events))
