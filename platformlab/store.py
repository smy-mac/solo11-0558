from contextlib import contextmanager
import sqlite3
from urllib.parse import quote
from pathlib import Path

from . import engine, lock_window
from .input import Conflict, InputError, dump, load, validate, validate_id


SCHEMA_VERSION = 1
GROUP_TABLES = dict(waves='wave', loads='load', mechanics='mechanical', motions='motion',
                    witnesses='witness', gaps='gap', passages='passage', samples='sample')
GROUP_FK = '''FOREIGN KEY(scene, tick) REFERENCES events(scene, tick),
              FOREIGN KEY(scene, group_id) REFERENCES door_groups(scene, group_id)'''
WINDOW_TABLES = (
    '''CREATE TABLE window_sheets(scene TEXT, event_id TEXT, tick INTEGER, data TEXT NOT NULL,
       PRIMARY KEY(scene,event_id))''',
    '''CREATE TABLE window_bookings(scene TEXT PRIMARY KEY, event_id TEXT, data TEXT NOT NULL)''',
)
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
)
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
            return
        if current != 0 or conn.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
            raise StorageError('SCHEMA_VERSION')
        for statement in SCHEMA:
            conn.execute(statement)
        for statement in WINDOW_TABLES:
            conn.execute(statement)
        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')


def ensure_window_tables(conn):
    if not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='window_sheets'").fetchone():
        for statement in WINDOW_TABLES:
            conn.execute(statement)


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
                booking_status = None
                if current:
                    raise Conflict('SCENE_EXISTS')
                state = engine.seed(request)
                conn.execute('INSERT INTO scenes VALUES (?,?,?,?)', (scene, mode, tick, 1))
                conn.executemany('INSERT INTO door_groups VALUES (?,?)', ((scene, g) for g in state['groups']))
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
                booking_status = None
                if entry == 'step':
                    ensure_window_tables(conn)
                    booking = window_booking(conn, scene)
                    if booking is not None and booking['status'] == 'booked':
                        booking_status = lock_window.check_step(booking, request, state)
                conn.execute('UPDATE scenes SET tick=?, revision=? WHERE id=?', (tick, expected + 1, scene))
            snapshot = dict(**state, scene_id=scene, mode=mode, event_id=event, tick=tick,
                            revision_before=expected, revision_after=expected + 1)
            receipt = dump(snapshot)
            conn.execute('INSERT INTO events VALUES (?,?,?,?,?,?)', (scene, tick, event, entry, payload, receipt))
            persist(conn, scene, tick, state, snapshot, checkpoint)
            if booking_status is not None:
                booking['status'] = booking_status
                conn.execute('UPDATE window_bookings SET data=? WHERE scene=?',
                             (dump(booking), scene))
            if checkpoint:
                checkpoint('before_commit')
        if checkpoint:
            checkpoint('after_commit')
    return load(receipt)


def _scene_row(conn, scene):
    current = conn.execute('SELECT * FROM scenes WHERE id=?', (scene,)).fetchone()
    if current is None:
        raise InputError('SCENE_NOT_FOUND')
    return current


def window_booking(conn, scene):
    ensure_window_tables(conn)
    row = conn.execute('SELECT data FROM window_bookings WHERE scene=?', (scene,)).fetchone()
    return load(row['data']) if row else None


def window_sheet(conn, scene, event_id):
    ensure_window_tables(conn)
    row = conn.execute('SELECT data FROM window_sheets WHERE scene=? AND event_id=?',
                       (scene, event_id)).fetchone()
    return load(row['data']) if row else None


def apply_window(path, request):
    if not isinstance(request, dict):
        raise InputError('INVALID_FIELDS')
    validate_id(request.get('scene_id'))
    validate_id(request.get('event_id'))
    scene, event = request['scene_id'], request['event_id']
    with connect(path) as conn:
        with transaction(conn):
            ensure_window_tables(conn)
            prior = conn.execute(
                'SELECT data FROM window_sheets WHERE scene=? AND event_id=?',
                (scene, event)).fetchone()
            if prior:
                stored = load(prior['data'])
                if stored['sheet'] != request:
                    raise Conflict('EVENT_CONFLICT')
                return stored['receipt']
            current = _scene_row(conn, scene)
            if current['mode'] != 'joint':
                raise InputError('WRONG_MODE')
            if request['tick'] != current['tick'] or request['expected_revision'] != current['revision']:
                raise Conflict('REVISION_CONFLICT')
            lock_window.validate_sheet(request, _group_ids(conn, scene))
            state = restore(conn, scene, current['tick'])
            receipt = lock_window.run_query(state, request, current['tick'],
                                            request.get('preference', 'earliest'))
            conn.execute('INSERT INTO window_sheets VALUES (?,?,?,?)',
                         (scene, event, current['tick'],
                          dump(dict(sheet=request, receipt=receipt))))
    return receipt


def apply_book(path, request):
    if not isinstance(request, dict):
        raise InputError('INVALID_FIELDS')
    lock_window.validate_booking(request)
    scene, event = request['scene_id'], request['event_id']
    with connect(path) as conn:
        with transaction(conn):
            ensure_window_tables(conn)
            prior = conn.execute(
                'SELECT data FROM window_bookings WHERE scene=? AND event_id=?',
                (scene, event)).fetchone()
            if prior:
                stored = load(prior['data'])
                if stored.get('preference') != request.get('preference', 'earliest'):
                    raise Conflict('EVENT_CONFLICT')
                if 'inspection_tick' in request and \
                        stored['inspection_tick'] != request['inspection_tick']:
                    raise Conflict('EVENT_CONFLICT')
                return dict(ok=True, entry='book',
                            **{key: value for key, value in stored.items() if key != 'sheet'})
            current = _scene_row(conn, scene)
            if current['mode'] != 'joint':
                raise InputError('WRONG_MODE')
            if request['tick'] != current['tick'] or request['expected_revision'] != current['revision']:
                raise Conflict('REVISION_CONFLICT')
            latest_row = conn.execute(
                'SELECT data FROM window_sheets WHERE scene=? ORDER BY rowid DESC LIMIT 1',
                (scene,)).fetchone()
            if latest_row is None:
                raise InputError('WINDOW_SHEET_NOT_FOUND')
            stored = load(latest_row['data'])
            receipt, sheet = stored['receipt'], stored['sheet']
            if receipt['tick'] != current['tick']:
                raise InputError('WINDOW_SHEET_STALE')
            existing = window_booking(conn, scene)
            if existing is not None and existing['status'] == 'booked':
                raise Conflict('WINDOW_ALREADY_BOOKED')
            preference = request.get('preference', 'earliest')
            if 'inspection_tick' in request:
                matches = [item for item in receipt['options']
                           if item['inspection_tick'] == request['inspection_tick']]
                if not matches:
                    raise InputError('WINDOW_TICK_NOT_AVAILABLE')
                arrangement = matches[0]
            else:
                if not receipt['options']:
                    raise InputError('WINDOW_NO_BOOKABLE_PLAN')
                chosen = lock_window.select_default(receipt['options'], preference)
                arrangement = next(item for item in receipt['options']
                                   if item['inspection_tick'] == chosen['inspection_tick'])
            booking = lock_window.booking_data(sheet, arrangement, current['tick'], preference)
            booking['event_id'] = event
            conn.execute('INSERT OR REPLACE INTO window_bookings VALUES (?,?,?)',
                         (scene, event, dump(booking)))
    return dict(ok=True, entry='book', **{key: value for key, value in booking.items()
                                          if key != 'sheet'})


def _group_ids(conn, scene):
    return [row['group_id'] for row in
            conn.execute('SELECT group_id FROM door_groups WHERE scene=? ORDER BY group_id', (scene,))]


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
