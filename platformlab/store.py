from contextlib import contextmanager
import sqlite3
from urllib.parse import quote
from pathlib import Path

from . import engine, rollcall
from .input import Conflict, InputError, dump, load, validate, validate_id


SCHEMA_VERSION = 1
GROUP_TABLES = dict(waves='wave', loads='load', mechanics='mechanical', motions='motion',
                    witnesses='witness', gaps='gap', passages='passage', samples='sample')
GROUP_FK = '''FOREIGN KEY(scene, tick) REFERENCES events(scene, tick),
              FOREIGN KEY(scene, group_id) REFERENCES door_groups(scene, group_id)'''
SCHEMA = (
    'CREATE TABLE scenes(id TEXT PRIMARY KEY, mode TEXT NOT NULL, tick INTEGER NOT NULL, revision INTEGER NOT NULL)',
    '''CREATE TABLE events(scene TEXT REFERENCES scenes(id), tick INTEGER, event_id TEXT NOT NULL,
       entry TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
       PRIMARY KEY(scene,tick), UNIQUE(scene,event_id))''',
    '''CREATE TABLE door_groups(scene TEXT REFERENCES scenes(id), group_id TEXT,
       PRIMARY KEY(scene,group_id))''',
    f'''CREATE TABLE leaves(scene TEXT, tick INTEGER, group_id TEXT, side TEXT, data TEXT NOT NULL,
        PRIMARY KEY(scene,tick,group_id,side), {GROUP_FK})''',
    *(f'''CREATE TABLE {table}(scene TEXT, tick INTEGER, group_id TEXT, data TEXT NOT NULL,
          PRIMARY KEY(scene,tick,group_id), {GROUP_FK})''' for table in GROUP_TABLES),
    *(f'''CREATE TABLE {table}(scene TEXT, tick INTEGER, data TEXT NOT NULL,
          PRIMARY KEY(scene,tick), FOREIGN KEY(scene,tick) REFERENCES events(scene,tick))'''
      for table in ('parking', 'queues', 'snapshots')),
    '''CREATE TABLE rosters(scene TEXT REFERENCES scenes(id), name TEXT, position INTEGER NOT NULL,
       groups TEXT NOT NULL, PRIMARY KEY(scene, name))''',
    '''CREATE TABLE rollcalls(scene TEXT REFERENCES scenes(id), event_id TEXT, tick INTEGER NOT NULL,
       group_id TEXT NOT NULL, name TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
       PRIMARY KEY(scene, event_id), UNIQUE(scene, name))''',
)
ENSURE = tuple(statement.replace('CREATE TABLE', 'CREATE TABLE IF NOT EXISTS') for statement in SCHEMA)
TABLES = ('scenes', 'events', 'door_groups', 'leaves', *GROUP_TABLES, 'parking', 'queues', 'snapshots')


class StorageError(ValueError):
    pass


@contextmanager
def connect(path, *, initialize=False, readonly=False):
    mode = 'rwc' if initialize else 'ro' if readonly else 'rw'
    uri = f'file:{quote(str(Path(path).resolve()))}?mode={mode}'
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys = ON')
        if not initialize and version(conn) != SCHEMA_VERSION:
            raise StorageError('SCHEMA_VERSION')
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn, *, immediate=True):
    conn.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def version(conn):
    return conn.execute('PRAGMA user_version').fetchone()[0]


def init(path):
    with connect(path, initialize=True) as conn, transaction(conn):
        current = version(conn)
        if current == SCHEMA_VERSION:
            for statement in ENSURE:
                conn.execute(statement)
            return
        if current != 0 or conn.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
            raise StorageError('SCHEMA_VERSION')
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')


def one(conn, table, scene, tick):
    row = conn.execute(f'SELECT data FROM {table} WHERE scene=? AND tick=?', (scene, tick)).fetchone()
    return load(row['data']) if row else None


def restore(conn, scene, tick):
    names = conn.execute('SELECT group_id FROM door_groups WHERE scene=? ORDER BY group_id', (scene,))
    groups = {row['group_id']: dict(leaves={}) for row in names}
    for table, field in GROUP_TABLES.items():
        rows = conn.execute(f'SELECT group_id,data FROM {table} WHERE scene=? AND tick=?', (scene, tick))
        for row in rows:
            groups[row['group_id']][field] = load(row['data'])
    for row in conn.execute('SELECT group_id,side,data FROM leaves WHERE scene=? AND tick=?', (scene, tick)):
        groups[row['group_id']]['leaves'][row['side']] = load(row['data'])
    return dict(groups=groups, queue=one(conn, 'queues', scene, tick), parking=one(conn, 'parking', scene, tick))


def persist(conn, scene, tick, state, snapshot, checkpoint):
    for name, group in state['groups'].items():
        for side, data in group['leaves'].items():
            conn.execute('INSERT INTO leaves VALUES (?,?,?,?,?)', (scene, tick, name, side, dump(data)))
        for table, field in GROUP_TABLES.items():
            data = group[field]
            if data is not None:
                conn.execute(f'INSERT INTO {table} VALUES (?,?,?,?)', (scene, tick, name, dump(data)))
                if table == 'motions' and checkpoint:
                    checkpoint('after_motion')
    for table, data in (('parking', state['parking']), ('queues', state['queue']), ('snapshots', snapshot)):
        if data is not None:
            conn.execute(f'INSERT INTO {table} VALUES (?,?,?)', (scene, tick, dump(data)))


def apply(path, entry, request, *, checkpoint=None):
    if not isinstance(request, dict):
        raise InputError('INVALID_FIELDS')
    for key in ('scene_id', 'event_id'):
        validate_id(request.get(key))
    payload = dump(request)
    scene, event = request['scene_id'], request['event_id']
    with connect(path) as conn:
        with transaction(conn):
            prior = conn.execute('SELECT entry,request,receipt FROM events WHERE scene=? AND event_id=?',
                                 (scene, event)).fetchone()
            if prior:
                if prior['entry'] != entry or prior['request'] != payload:
                    raise Conflict('EVENT_CONFLICT')
                return load(prior['receipt'])
            mode = validate(entry, request)
            expected, tick = request['expected_revision'], request['tick']
            current = conn.execute('SELECT * FROM scenes WHERE id=?', (scene,)).fetchone()
            if entry == 'seed':
                if current:
                    raise Conflict('SCENE_EXISTS')
                state = engine.seed(request)
                conn.execute('INSERT INTO scenes VALUES (?,?,?,?)', (scene, mode, tick, 1))
                conn.executemany('INSERT INTO door_groups VALUES (?,?)', ((scene, g) for g in state['groups']))
                for position, item in enumerate(state.get('roster', [])):
                    conn.execute('INSERT INTO rosters VALUES (?,?,?,?)',
                                 (scene, item['name'], position, dump(item['groups'])))
            else:
                if current is None:
                    raise InputError('SCENE_NOT_FOUND')
                if current['mode'] != mode:
                    raise InputError('WRONG_MODE')
                if expected != current['revision']:
                    raise Conflict('REVISION_CONFLICT')
                if tick != current['tick'] + 1:
                    raise InputError('TICK_SEQUENCE')
                old = restore(conn, scene, current['tick'])
                if old['groups'].keys() != request['groups'].keys():
                    raise InputError('INVALID_GROUPS')
                state = engine.advance(old, mode, request)
                rollcall.verify(conn, scene, state, tick)
                conn.execute('UPDATE scenes SET tick=?, revision=? WHERE id=?', (tick, expected + 1, scene))
            snapshot = dict(**state, scene_id=scene, mode=mode, event_id=event, tick=tick,
                            revision_before=expected, revision_after=expected + 1)
            receipt = dump(snapshot)
            conn.execute('INSERT INTO events VALUES (?,?,?,?,?,?)', (scene, tick, event, entry, payload, receipt))
            persist(conn, scene, tick, state, snapshot, checkpoint)
            if checkpoint:
                checkpoint('before_commit')
        if checkpoint:
            checkpoint('after_commit')
    return load(receipt)


def sign(path, request):
    if not isinstance(request, dict):
        raise InputError('INVALID_FIELDS')
    for key in ('scene_id', 'event_id'):
        validate_id(request.get(key))
    payload = dump(request)
    scene, event = request['scene_id'], request['event_id']
    with connect(path) as conn:
        with transaction(conn):
            prior = conn.execute('SELECT request,receipt FROM rollcalls WHERE scene=? AND event_id=?',
                                 (scene, event)).fetchone()
            if prior:
                if prior['request'] != payload:
                    raise Conflict('EVENT_CONFLICT')
                return load(prior['receipt'])
            result = rollcall.sign(conn, scene, event, request)
            conn.execute('INSERT INTO rollcalls VALUES (?,?,?,?,?,?,?)',
                         (scene, event, request['tick'], request['group'], request['name'],
                          payload, dump(result)))
            return result


def sheet(path, scene, tick, group):
    validate_id(scene)
    with connect(path, readonly=True) as conn, transaction(conn, immediate=False):
        return rollcall.sheet(conn, scene, tick, group)


def show(path, scene, tick=None):
    validate_id(scene)
    if tick is not None and (type(tick) is not int or not 0 <= tick <= 120):
        raise InputError('TICK_SEQUENCE')
    with connect(path, readonly=True) as conn, transaction(conn, immediate=False):
        if tick is None:
            row = conn.execute('SELECT tick FROM scenes WHERE id=?', (scene,)).fetchone()
            if not row:
                raise InputError('SCENE_NOT_FOUND')
            tick = row['tick']
        snapshot = one(conn, 'snapshots', scene, tick)
        if snapshot is None:
            raise InputError('SNAPSHOT_NOT_FOUND')
        return snapshot
