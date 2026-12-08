from copy import deepcopy
from itertools import product
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from . import store
from .input import Conflict, InputError, dump, load, validate, validate_id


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


# ---- Verification sheets (disputed archives) ----
#
# A sheet is a local JSON document supplied by the instructor alongside a
# disputed archive.  It names candidate reports for disputed ticks and the
# archived fields that have already been checked against an original document.
# Approved locations are looked up in (and valued from) the archive database;
# nothing in the sheet is treated as a value by itself.

IDENTITY = ('scene_id', 'event_id', 'tick', 'expected_revision')
FIELD_PATH = ('tick', 'group', 'entity', 'field', 'value', 'note')
REPORT_FIELDS = {'stop_mm'}
ENTITIES = ('queue', 'gap', 'passage')


def _sheet_error(code):
    raise InputError(f'INVALID_SHEET {code}')


def _is_tick(value):
    return type(value) is int and 0 <= value <= 120


def normalize_sheet(document, scene):
    if not isinstance(document, dict):
        _sheet_error('document')
    if document.get('scene_id', scene) != scene:
        _sheet_error('scene_id')
    candidates = document.get('candidates', document.get('reports', {}))
    if not isinstance(candidates, dict):
        _sheet_error('candidates')
    approved = document.get('approved', document.get('approved_fields', []))
    review = document.get('review', document.get('review_fields', []))
    if not isinstance(approved, list) or not isinstance(review, list):
        _sheet_error('approved')
    normalized = {}
    for key, candidate in candidates.items():
        try:
            tick = int(key)
        except (TypeError, ValueError):
            _sheet_error('candidate.tick')
        if not _is_tick(tick) or tick < 1 or str(tick) != str(key):
            _sheet_error('candidate.tick')
        if tick in normalized:
            _sheet_error('candidate.duplicate')
        if not isinstance(candidate, dict):
            _sheet_error('candidate.document')
        normalized[tick] = candidate
    for entry in (*approved, *review):
        if not isinstance(entry, dict) or 'tick' not in entry or 'field' not in entry:
            _sheet_error('field')
        if not _is_tick(entry['tick']) or entry['tick'] < 1:
            _sheet_error('field.tick')
        if not isinstance(entry['field'], str) or not entry['field']:
            _sheet_error('field.name')
        for key in entry:
            if key not in FIELD_PATH:
                _sheet_error(f'field.{key}')
    return dict(scene_id=scene, candidates=normalized,
                approved=list(approved), review=list(review), library=None)


def candidate_request(base, candidate):
    """Apply a candidate's business values on top of the registered report."""
    result = deepcopy(base)
    for key, value in candidate.items():
        if key in IDENTITY:
            if value != base[key]:
                _sheet_error(f'candidate.{key}')
        elif key == 'groups':
            if not isinstance(value, dict):
                _sheet_error('candidate.groups')
            if set(value) != set(base['groups']):
                _sheet_error('candidate.groups')
            for name, fields in value.items():
                if not isinstance(fields, dict) or not set(fields) <= set(base['groups'][name]):
                    _sheet_error('candidate.fields')
                for field in fields:
                    if field not in base['groups'][name]:
                        _sheet_error(f'candidate.{field}')
                result['groups'][name].update(deepcopy(fields))
        elif key in REPORT_FIELDS:
            result[key] = value
        else:
            _sheet_error(f'candidate.{key}')
    return result


def _location(entry):
    """Return (entity, group, path) for an approved/review location."""
    path = entry['field']
    group = entry.get('group')
    if 'entity' in entry:
        entity = entry['entity']
    elif path.split('.')[0] == 'groups' or (path.split('.')[0] in ('A', 'B')
                                            and path.count('.') >= 2):
        parts = path.split('.')
        prefix = 2 if parts[0] == 'groups' else 1
        if len(parts) < prefix + 2:
            _sheet_error('field.location')
        if group is not None and group != parts[prefix - 1]:
            _sheet_error('field.group')
        group = parts[prefix - 1]
        entity, path = parts[prefix], '.'.join(parts[prefix + 1:])
    elif '.' in path:
        # e.g. 'gap.status' or 'passage.passed' with group given separately.
        entity, path = path.split('.', 1)
    else:
        # A bare queue field is unambiguous; group fields need an entity.
        entity = 'queue'
    if entity not in ENTITIES:
        _sheet_error('field.entity')
    if entity == 'queue':
        if group is not None:
            _sheet_error('field.group')
    elif not isinstance(group, str) or not group:
        _sheet_error('field.group')
    if not path:
        _sheet_error('field.name')
    return entity, group, path


def _lookup(data, entity, group, path):
    if entity == 'queue':
        value = data['queue']
    else:
        group_data = data['groups'].get(group)
        if group_data is None:
            _sheet_error('field.group')
        value = group_data[entity]
    try:
        for part in path.split('.'):
            value = value[part]
    except (KeyError, TypeError):
        _sheet_error(f'field.{path}')
    return value


def approved_values(source, scene, sheet):
    """Read every approved value from the archive itself."""
    result = []
    for entry in sheet['approved']:
        entity, group, path = _location(entry)
        archived = store.restore(source, scene, entry['tick'])
        if archived is None:
            _sheet_error('field.tick')
        result.append(dict(tick=entry['tick'], entity=entity, group=group, path=path,
                           value=_lookup(archived, entity, group, path)))
    return result


def replay_match(path, entry, request):
    try:
        receipt = store.apply(path, entry, request)
    except (InputError, Conflict, sqlite3.Error, KeyError, TypeError, ValueError):
        return None
    return receipt


def _replay_lookup(receipt, item):
    if item['entity'] == 'queue':
        value = receipt['queue']
    else:
        value = receipt['groups'][item['group']][item['entity']]
    for part in item['path'].split('.'):
        value = value[part]
    return value


def _history(scene, events, effective, choices, location, index):
    """Replay one report combination from the seed to the archive's last tick."""
    path = Path(location) / f'combo-{index}.db'
    store.init(path)
    receipts = {}
    for row in events:
        tick = row['tick']
        slot = effective[tick]
        request = slot['candidate'] if (tick in choices and slot['candidate']) else slot['library']
        receipt = replay_match(path, row['entry'], request)
        if receipt is None:
            return None
        receipts[row['tick']] = receipt
    return dict(receipts=receipts, choices=set(choices))


def verify(path, scene, sheet, order='originals'):
    validate_id(scene)
    if order not in ('originals', 'actuals'):
        raise InputError('INVALID_ORDER')
    sheet = normalize_sheet(sheet, scene)
    if len(sheet['candidates']) > 8:
        _sheet_error('candidate.count')
    with store.connect(path, readonly=True) as source, store.transaction(source, immediate=False):
        head = source.execute('SELECT tick, mode FROM scenes WHERE id=?', (scene,)).fetchone()
        events = [dict(row) for row in source.execute(
            'SELECT * FROM events WHERE scene=? ORDER BY tick', (scene,))]
        if not head and not events:
            raise InputError('SCENE_NOT_FOUND')
        if not head or not events or events[0]['tick'] != 0 or events[0]['entry'] != 'seed':
            raise InputError('INVALID_ARCHIVE')
        seed_request = load(events[0]['request'])
        if head['mode'] != 'egress' or seed_request.get('mode') != 'egress':
            raise InputError('WRONG_MODE')
        last_tick = head['tick']
        ticks = [row['tick'] for row in events]
        if ticks != list(range(last_tick + 1)):
            raise InputError('INVALID_ARCHIVE')
        for row in events:
            request = load(row['request'])
            if request['scene_id'] != scene:
                raise InputError('INVALID_ARCHIVE')
            entry = 'seed' if row['tick'] == 0 else 'egress'
            if row['entry'] != entry:
                raise InputError('WRONG_MODE')
        for tick in sheet['candidates']:
            if tick > last_tick:
                _sheet_error('candidate.tick')
        approved = approved_values(source, scene, sheet)
        archived = {tick: store.one(source, 'snapshots', scene, tick) for tick in ticks}
        effective = {}
        sheet['library'] = {}
        for row in events:
            request = load(row['request'])
            candidate = sheet['candidates'].get(row['tick'])
            replacement = candidate_request(request, candidate) if candidate else None
            validate(row['entry'], request)
            if replacement is not None:
                validate(row['entry'], replacement)
                sheet['library'][row['tick']] = request
            effective[row['tick']] = dict(library=request, candidate=replacement)

    candidate_ticks = sorted(sheet['candidates'])
    histories = []
    with TemporaryDirectory(prefix='platformlab-verify-') as tmp:
        for index, selection in enumerate(product((False, True), repeat=len(candidate_ticks))):
            choices = {tick for tick, chosen in zip(candidate_ticks, selection) if chosen}
            history = _history(scene, events, effective, choices, tmp, index)
            if history is None:
                continue
            receipts = history['receipts']
            if not all(_replay_lookup(receipts[item['tick']], item) == item['value']
                       for item in approved):
                continue
            diverged = [tick for tick in ticks if tick and
                        difference(receipts[tick], archived[tick], '')]
            history['diverged'] = diverged
            history['queue'] = receipts[last_tick]['queue']
            history['substitutions'] = len(choices)
            histories.append(history)
    if not histories:
        return dict(ok=False, scene_id=scene, status='EVIDENCE_CONFLICT', tick=last_tick,
                    approved=approved, examined=2 ** len(candidate_ticks))
    return summarize(scene, last_tick, sheet, approved, histories, archived, order)


COMPONENT_TABLES = {'gap': 'gaps', 'passage': 'passages', 'leaves': 'leaves',
                    'mechanic': 'mechanics', 'mechanical': 'mechanics', 'load': 'loads',
                    'motion': 'motions', 'witness': 'witnesses', 'sample': 'samples',
                    'wave': 'waves', 'queue': 'queues', 'parking': 'parking'}


def _first_entity(receipt, archived):
    """Name the ledger table behind the first snapshot difference."""
    path = difference(receipt, archived, '') or ''
    parts = path.split('.')
    if not path:
        return 'snapshots'
    if parts[0] == 'groups':
        for part in parts[1:]:
            if part in COMPONENT_TABLES:
                return COMPONENT_TABLES[part]
        return 'groups'
    return COMPONENT_TABLES.get(parts[0], parts[0])


def _pull_plan(order, sheet, histories, archived):
    """Choose the one document class the archive-room should pull next.

    The supporting history is always a qualified (hard-evidence) one.  The
    plan names what still needs checking; it never treats that history's
    contested report as approved fact.
    """
    def first(history):
        return min(history['diverged']) if history['diverged'] else 121

    if order == 'originals':
        # Preserve the registered originals: prefer the history that keeps
        # them, then report the actuals ticks that disagree with that history.
        chosen = min(histories, key=lambda h: (h['substitutions'], first(h), len(h['diverged'])))
        if chosen['substitutions']:
            # No qualified history keeps every registered report; produce the
            # first substituted report from the archive-room's originals.
            pull = dict(kind='ORIGINALS', tick=min(chosen['choices']), entity='events', field='request')
        elif chosen['diverged']:
            tick = min(chosen['diverged'])
            pull = dict(kind='ACTUALS', tick=tick,
                        entity=_first_entity(chosen['receipts'][tick], archived[tick]), field=None)
        else:
            pull = dict(kind=None, tick=None, entity=None, field=None)
    else:
        # Preserve the bound actuals: pick the history needing the fewest
        # distinct actuals ticks reviewed (derived rows of one tick count
        # once), then pull the original report it still had to substitute.
        chosen = min(histories, key=lambda h: (len(h['diverged']), h['substitutions'], first(h)))
        if chosen['diverged']:
            tick = min(chosen['diverged'])
            pull = dict(kind='ACTUALS', tick=tick,
                        entity=_first_entity(chosen['receipts'][tick], archived[tick]), field=None)
        elif chosen['choices']:
            pull = dict(kind='ORIGINALS', tick=min(chosen['choices']), entity='events', field='request')
        else:
            pull = dict(kind=None, tick=None, entity=None, field=None)
    queue = chosen['queue']
    reports = [[tick, 'candidate' if tick in chosen['choices'] else 'library']
               for tick in sorted(chosen['receipts'])]
    return dict(
        order=order,
        kind=pull['kind'],
        tick=pull['tick'],
        ticks=sorted(chosen['diverged']) if order == 'originals' else (
            [pull['tick']] if pull['tick'] is not None else []),
        entity=pull['entity'],
        field=pull['field'],
        support=dict(
            completion_tick=queue['actual_seconds'],
            remaining=queue['remaining'],
            substitutions=chosen['substitutions'],
            reports=reports,
            actuals_ticks=sorted(chosen['diverged']),
            report_ticks=sorted(chosen['choices']),
        ),
    )


def _business_fields(base, candidate):
    """Report-level fields a candidate changes relative to its library original."""
    result = []
    for key, value in candidate.items():
        if key in IDENTITY:
            continue
        if key == 'groups':
            for name, fields in value.items():
                for field, item in fields.items():
                    if base['groups'][name][field] != item:
                        result.append(f'groups.{name}.{field}')
        elif base.get(key) != value:
            result.append(key)
    return sorted(result)


def _unconfirmed(sheet, histories):
    """Candidate fields still impossible to pin even though a completion is signed."""
    result = []
    for tick in sorted(sheet['candidates']):
        selected = {tick in history['choices'] for history in histories}
        if len(selected) == 2:
            base = sheet['library'][tick]
            for field in _business_fields(base, sheet['candidates'][tick]):
                result.append(dict(tick=tick, field=field))
    return result


def summarize(scene, last_tick, sheet, approved, histories, archived, order):
    completions = sorted({h['queue']['actual_seconds'] for h in histories
                          if h['queue']['actual_seconds'] is not None})
    unfinished = any(h['queue']['actual_seconds'] is None for h in histories)
    disputed = bool(sheet['candidates'])
    return dict(
        ok=True,
        scene_id=scene,
        status='VERIFIED',
        tick=last_tick,
        approved=approved,
        review=[dict(tick=entry['tick'], field=entry['field'], evidence=False)
                for entry in sheet['review']],
        histories=len(histories),
        report_origin='DISPUTED' if disputed else 'LIBRARY',
        disputed_reports=sorted(sheet['candidates']),
        unconfirmed=_unconfirmed(sheet, histories) if disputed else [],
        possible_completions=completions,
        still_waiting=unfinished,
        completion_tick=completions[0] if len(completions) == 1 and not unfinished else None,
        next_pull=_pull_plan(order, sheet, histories, archived),
    )
