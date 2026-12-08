from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from platformlab import demo, drive, egress, engine, replay, store, wave
from platformlab.__main__ import main
from platformlab.input import Conflict, InputError, dump, load

ROOT = Path(__file__).resolve().parents[1]


class LabTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='platformlab-test-')
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'test.db'
        store.init(self.db)

    def case(self, name):
        seed, *steps = demo.requests(name)
        store.apply(self.db, 'seed', seed)
        return ('step' if seed['mode'] == 'joint' else seed['mode']), steps

    def record(self, *args):
        return store.apply(self.db, *args)

    def cli(self, *args, status=0):
        output = StringIO()
        errors = StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:
                result = error.code
        self.assertEqual(result, status, output.getvalue() + errors.getvalue())
        return output.getvalue()

    def test_import_paths(self):
        for module in (wave, drive, egress, engine, store, replay, demo):
            path = Path(module.__file__).resolve()
            print(f'{module.__name__}.__file__={path}', flush=True)
            self.assertEqual(path.parent, ROOT / 'platformlab')

    def test_all_fixture_numbers_and_audits(self):
        emissions = []
        demo.run(emissions.append)
        self.assertEqual(emissions[-1], dict(ok=True, cases=13, assertions_passed=417))
        self.assertEqual(sum('audit' in item for item in emissions), 13)

    def test_cli_each_fixture_and_audit(self):
        self.assertIn('audit', self.cli('--help'))
        empty = self.db.with_name('cli.db')
        self.assertEqual(load(self.cli('init', '--db', empty))['schema_version'], 1)
        self.cli('init', '--db', empty)
        for folder in sorted(path for path in demo.FIXTURES.iterdir() if path.is_dir()):
            with self.subTest(case=folder.name):
                files = sorted(folder.glob('*.json'))
                seed = load(self.cli('seed', '--db', empty, '--file', files[0]))
                entry = 'step' if seed['mode'] == 'joint' else seed['mode']
                for file in files[1:]:
                    latest = load(self.cli(entry, '--db', empty, '--file', file))
                self.assertEqual(load(self.cli('show', '--db', empty, '--scene', folder.name)), latest)
                self.assertTrue(load(self.cli('audit', '--db', empty, '--scene', folder.name))['ok'])
        first = load(self.cli('show', '--db', empty, '--scene', 'wave-normal', '--tick', 0))
        self.assertEqual(first['revision_after'], 1)

    def test_overload_backup_group_conservation(self):
        entry, steps = self.case('overload-failure')
        for i, request in enumerate(steps):
            self.record(entry, request)
            with store.connect(self.db, readonly=True) as conn:
                state = store.restore(conn, request['scene_id'], i + 1)
            self.assertEqual(state['groups']['A']['mechanical']['isolation'], ['OVERLOAD'])
            self.assertEqual(state['groups']['A']['passage']['passed'], 0)
            self.assertEqual(state['groups']['B']['passage']['passed'], (2, 4, 2)[i])
            queue = state['queue']
            self.assertEqual(queue['remaining'] + queue['departed'], 8)
        self.assertEqual(queue['actual_seconds'], 3)

    def test_pinch_recovery_rolls_back_motion_and_queue(self):
        entry, steps = self.case('pinch-failure')
        first = self.record(entry, steps[0])
        self.assertEqual(first['groups']['A']['motion']['actual_delta_mm'], {'left':100,'right':100})

        def stop(stage):
            if stage == 'after_motion':
                raise RuntimeError('synthetic interruption')

        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            store.apply(self.db, entry, steps[1], checkpoint=stop)
        self.assertEqual(store.show(self.db, 'pinch-failure'), first)
        with store.connect(self.db, readonly=True) as conn:
            for table in ('events','waves','motions','gaps','queues','snapshots'):
                self.assertEqual(conn.execute(f'SELECT count(*) FROM {table} WHERE tick=2').fetchone()[0], 0)
            self.assertEqual(store.restore(conn, 'pinch-failure', 1)['groups']['A']['gap']['occupied_count'], 1)
        for request in steps[1:]:
            last = self.record(entry, request)
        self.assertEqual(last['queue']['actual_seconds'], 5)
        self.assertTrue(replay.audit(self.db, 'pinch-failure')['ok'])

    def test_manual_fault_release_relock_and_interrupted_witness(self):
        for case, finish in [('manual-failure', 8), ('manual-interrupted', None)]:
            entry, steps = self.case(case)
            qualified = []
            for request in steps:
                last = self.record(entry, request)
                with store.connect(self.db, readonly=True) as conn:
                    group = store.restore(conn, case, request['tick'])['groups']['A']
                if group.get('witness'):
                    qualified.append(group['witness']['count'])
                if case == 'manual-failure' and request['tick'] == 3:
                    self.assertEqual(group['passage']['candidate_width_mm'], 300)
                    self.assertEqual(group['passage']['width_mm'], 0)
            self.assertEqual(qualified, [1, 2] if finish else [1, 1, 2])
            self.assertEqual(last['queue']['actual_seconds'], finish)
            self.assertTrue(replay.audit(self.db, case)['ok'])

    def test_wave_signed_fraction_and_limits(self):
        entry, steps = self.case('wave-failure')
        states = [self.record(entry, request) for request in steps]
        load_rows = [state['groups']['A']['load'] for state in states]
        self.assertEqual([row['pressure_pa'] for row in load_rows], [100, -1, '-1/2'])
        self.assertEqual(load_rows[2]['deformation_mm'], '1/20')
        self.assertEqual(load_rows[2]['force_n'], '1/4')
        self.assertFalse(states[0]['parking']['aligned'])
        entry, steps = self.case('wave-normal')
        self.record(entry, steps[0])
        at_limit = self.record(entry, steps[1])['groups']['A']['load']
        self.assertEqual((at_limit['force_n'], at_limit['overload']), (40, False))

    def test_drive_equal_skew_and_pressure_braking(self):
        seed, *steps = demo.requests('drive-failure')
        seed['groups']['A']['right_speed'] = 120
        self.record('seed', seed)
        first = self.record('drive', steps[0])['groups']['A']
        self.assertEqual(first['motion']['skew_mm'], 80)
        self.assertEqual(first['mechanical']['isolation'], [])
        steps[1]['groups']['A'].update(command='CLOSE', pressure_pa=200, beam=True)
        stopped = self.record('drive', steps[1])['groups']['A']
        self.assertEqual(stopped['motion']['speed_mm_s'], {'left':0,'right':0})
        self.assertFalse(stopped['motion']['pinch'])
        self.assertIn('BEAM_BLOCKED', stopped['motion']['reasons'])
        self.assertEqual(stopped['mechanical']['lock'], 'FREE')

    def test_drive_gap_and_misaligned_close(self):
        entry, steps = self.case('drive-normal')
        steps[0]['stop_mm'] = -51
        blocked = self.record(entry, steps[0])['groups']['A']
        self.assertEqual(blocked['motion']['reasons'], ['MISALIGNED'])
        steps[1]['stop_mm'] = 51
        steps[1]['groups']['A'].update(pressure_pa=0, gap_clear=False)
        closed = self.record(entry, steps[1])['groups']['A']
        self.assertTrue(closed['motion']['allowed'])
        self.assertEqual(closed['motion']['reasons'], ['GAP_NOT_CLEAR'])
        self.assertEqual(self.record(entry, steps[2])['groups']['A']['mechanical']['lock'], 'ENGAGED')

    def test_egress_floor_per_group_and_alignment_recovery(self):
        entry, steps = self.case('egress-normal')
        rows = [self.record(entry, request)['queue'] for request in steps]
        self.assertEqual([r['width_mm'] for r in rows], [700, 0, 700])
        self.assertEqual([r['capacity'] for r in rows], [2, 0, 2])
        self.assertEqual([r['estimated_seconds'] for r in rows], [3, None, 2])
        self.assertEqual([r['remaining'] for r in rows], [4, 4, 2])

    def test_validation_mode_strict_types_and_late_tick(self):
        entry, steps = self.case('overload-normal')
        first = steps[0]
        for key, value in [('tick', True), ('tick', 1.0), ('stop_mm', 601), ('stop_mm', float(0))]:
            with self.subTest(key=key, value=value), self.assertRaises(InputError):
                self.record(entry, dict(first, **{key: value}))
        invalid = deepcopy(first)
        invalid['groups']['A']['pressure_pa'] = 0
        with self.assertRaisesRegex(InputError, 'INVALID_FIELDS'):
            self.record(entry, invalid)
        with self.assertRaisesRegex(InputError, 'INVALID_GROUPS'):
            self.record(entry, dict(first, groups={'A': first['groups']['A']}))
        wrong = dict(first, groups={name: dict(pulse_pa=0) for name in 'AB'})
        with self.assertRaisesRegex(InputError, 'WRONG_MODE'):
            self.record('wave', wrong)
        with self.assertRaisesRegex(InputError, 'TICK_SEQUENCE'):
            self.record(entry, dict(first, tick=2))
        self.record(entry, first)
        with self.assertRaisesRegex(InputError, 'TICK_SEQUENCE'):
            self.record(entry, dict(first, event_id='late', expected_revision=2))
        self.record(entry, steps[1])
        malformed = self.db.with_name('duplicate.json')
        malformed.write_text('{"groups":{"A":{"beam":true,"beam":false}}}')
        outcome = load(self.cli('step', '--db', self.db, '--file', malformed, status=2))
        self.assertIn('DUPLICATE_KEY', outcome['error'])

    def test_replay_after_lost_commit_reply_and_event_conflict(self):
        entry, steps = self.case('overload-normal')
        def lose_reply(stage):
            if stage == 'after_commit':
                raise RuntimeError('lost reply')
        with self.assertRaisesRegex(RuntimeError, 'lost reply'):
            store.apply(self.db, entry, steps[0], checkpoint=lose_reply)
        first = store.show(self.db, 'overload-normal')
        self.record(entry, steps[1])
        reordered = dict(reversed(list(steps[0].items())))
        self.assertEqual(self.record(entry, reordered), first)
        with self.assertRaisesRegex(Conflict, 'EVENT_CONFLICT'):
            self.record(entry, dict(steps[0], expected_revision=True))
        with self.assertRaisesRegex(Conflict, 'EVENT_CONFLICT'):
            self.record('drive', steps[0])
        with self.assertRaisesRegex(Conflict, 'SCENE_EXISTS'):
            self.record('seed', dict(next(demo.requests('overload-normal')), event_id='new-seed'))

    def test_two_connections_one_version_wins(self):
        entry, steps = self.case('overload-normal')
        start = Barrier(2)
        def attempt(key):
            start.wait(timeout=5)
            try:
                self.record(entry, dict(steps[0], event_id=key))
                return 'committed'
            except Conflict as error:
                return str(error)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, ('left', 'right')), ['committed', 'REVISION_CONFLICT'])
        self.assertEqual(replay.audit(self.db, 'overload-normal')['events'], 2)

    def test_audit_detects_first_snapshot_field_without_repair(self):
        entry, steps = self.case('manual-failure')
        for request in steps:
            self.record(entry, request)
        scene = 'manual-failure'
        with store.connect(self.db) as conn, store.transaction(conn):
            for tick in (2, 5):
                snap = store.one(conn, 'snapshots', scene, tick)
                snap['queue']['remaining'] = 88
                conn.execute('UPDATE snapshots SET data=? WHERE scene=? AND tick=?', (dump(snap), scene, tick))
        report = load(self.cli('audit', '--db', self.db, '--scene', scene, status=5))
        self.assertEqual(report, dict(ok=False, scene_id=scene, tick=2, entity='snapshots', field='data.queue.remaining'))
        self.assertEqual(store.show(self.db, scene, 2)['queue']['remaining'], 88)

    def test_audit_detects_tampered_domain_entity(self):
        entry, steps = self.case('wave-normal')
        for request in steps:
            self.record(entry, request)
        with store.connect(self.db) as conn, store.transaction(conn):
            conn.execute('UPDATE loads SET data=? WHERE tick=1', ('{}',))
        report = replay.audit(self.db, 'wave-normal')
        self.assertEqual((report['tick'], report['entity']), (1, 'loads'))

    def test_version_foreign_keys_and_clock_limit(self):
        entry, steps = self.case('wave-normal')
        with store.connect(self.db) as conn, self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO waves VALUES ('wave-normal',5,'A','{}')")
        for tick in range(1,121):
            latest = self.record(entry, dict(steps[0], tick=tick, expected_revision=tick, event_id=f't{tick}'))
        self.assertEqual(latest['revision_after'], 121)
        with self.assertRaises(InputError):
            self.record(entry, dict(steps[0], tick=121, expected_revision=121, event_id='extra'))
        with store.connect(self.db) as conn:
            conn.execute('PRAGMA user_version=99')
        with self.assertRaisesRegex(store.StorageError, 'SCHEMA_VERSION'):
            store.init(self.db)
        self.cli('show', '--db', self.db, '--scene', 'wave-normal', status=4)

    def test_seed_sync_manual_beam_and_failed_verify(self):
        seed, *steps = demo.requests('manual-normal')
        seed['groups']['A'].update(left_mm=81, locked=False)
        first = self.record('seed', seed)
        self.assertEqual(first['groups']['A']['mechanical']['isolation'], ['SYNC'])
        for tick, command, powered, beam in (
            (1, 'RELEASE', False, False), (2, 'MANUAL_CLOSE', False, True),
            (3, 'MANUAL_CLOSE', False, False), (4, 'VERIFY', True, False),
            (5, 'VERIFY', True, True), (6, 'VERIFY', True, False),
            (7, 'VERIFY', True, False),
        ):
            request = deepcopy(steps[0])
            request.update(tick=tick, expected_revision=tick, event_id=f'beam-{tick}')
            request['groups']['A'].update(command=command, powered=powered, beam=beam)
            group = self.record('step', request)['groups']['A']
            if tick == 2:
                self.assertEqual(group['motion']['reasons'], ['BEAM_BLOCKED'])
                self.assertFalse(group['motion']['pinch'])
                self.assertEqual(group['leaves']['left']['mm'], 81)
            if tick >= 4:
                self.assertEqual(group['witness']['count'], [1, 0, 1, 2][tick - 4])
        self.assertEqual(group['mechanical']['isolation'], [])
        self.assertEqual(group['mechanical']['lock'], 'ENGAGED')

    def test_fractional_width_and_completion_stays_fixed(self):
        seed, *steps = demo.requests('egress-normal')
        seed['people'] = 1
        self.record('seed', seed)
        for group in steps[0]['groups'].values():
            group['pressure_pa'] = -1
        first = self.record('egress', steps[0])
        self.assertEqual(first['groups']['A']['passage']['width_mm'], '1749/5')
        self.assertEqual(first['queue']['width_mm'], '3498/5')
        self.assertEqual(first['groups']['B']['passage']['passed'], 0)
        self.assertEqual(first['queue']['actual_seconds'], 1)
        closed = self.record('egress', steps[1])['queue']
        self.assertEqual(closed['capacity'], 0)
        self.assertEqual(closed['estimated_seconds'], 0)
        self.assertEqual(closed['actual_seconds'], 1)


class VerificationTests(LabTests):
    """Verification sheets over the offline egress bench."""

    def seed_scene(self, scene='egress-check', people=1, width=100, db=None):
        request = dict(scene_id=scene, event_id='seed-0', tick=0, expected_revision=0,
                       mode='egress', people=people,
                       groups={'A': dict(left_mm=width, right_mm=width, left_speed=200,
                                         right_speed=200, locked=False)})
        store.apply(db or self.db, 'seed', request)
        return request

    def egress(self, tick, gap, scene='egress-check', stop=0, width=100, event=None, db=None):
        request = dict(scene_id=scene, event_id=event or f'event-{tick}', tick=tick,
                       expected_revision=tick, stop_mm=stop,
                       groups={'A': dict(left_mm=width, right_mm=width, pressure_pa=0,
                                         isolated=False, gap=gap)})
        store.apply(db or self.db, 'egress', request)
        return request

    def sheet(self, name, document):
        path = self.db.with_name(name)
        path.write_text(dump(document), encoding='utf-8')
        return path

    def verified(self, sheet_path, order=None, status=0, db=None):
        args = ['audit', '--db', db or self.db, '--scene', self.scene, '--sheet', sheet_path]
        if order:
            args += ['--order', order]
        return load(self.cli(*args, status=status))

    def tampered_copy(self, source, name, tick, mutate):
        target = self.db.with_name(name)
        target.write_bytes(source.read_bytes())
        with store.connect(target) as conn, store.transaction(conn):
            request = load(conn.execute('SELECT request FROM events WHERE scene=? AND tick=?',
                                        (self.scene, tick)).fetchone()[0])
            mutate(request)
            conn.execute('UPDATE events SET request=? WHERE scene=? AND tick=?',
                         (dump(request), self.scene, tick))
        return target

    def standard_dispute(self):
        self.scene = 'egress-check'
        self.seed_scene(self.scene)
        receipt = self.record('egress', self.egress(1, True))
        self.assertIsNone(receipt['queue']['actual_seconds'])
        self.assertEqual(receipt['groups']['A']['gap']['status'], 'SUSPECT')
        self.record('egress', self.egress(2, False))
        with store.connect(self.db) as conn, store.transaction(conn):
            original = load(conn.execute('SELECT request FROM events WHERE scene=? AND tick=1',
                                         (self.scene,)).fetchone()['request'])
            original['groups']['A']['gap'] = True
            conn.execute('UPDATE events SET request=? WHERE scene=? AND tick=1',
                         (dump(original), self.scene))
        return self.tampered_copy(self.db, 'disputed.db', 1,
                                  lambda request: request['groups']['A'].update(gap=False))

    def test_verification_sheet_requires_matching_identity(self):
        self.scene = 'egress-check'
        self.seed_scene()
        self.record('egress', self.egress(1, True))
        for key, value in [('tick', 2), ('event_id', 'other'), ('expected_revision', 2),
                           ('scene_id', 'elsewhere')]:
            report = dict(scene_id='egress-check',
                          candidates={'1': {'groups': {'A': {'gap': False}, key: value}}})
            with self.subTest(key=key):
                path = self.sheet(f'bad-{key}.json', report)
                response = load(self.cli('audit', '--db', self.db, '--scene', self.scene,
                                         '--sheet', path, status=2))
                self.assertIn('INVALID_SHEET', response['error'])
        report = dict(scene_id='egress-check',
                      candidates={'1': {'groups': {'A': {'gap': False, 'unknown': 0}}}})
        path = self.sheet('bad-field.json', report)
        response = load(self.cli('audit', '--db', self.db, '--scene', self.scene,
                                 '--sheet', path, status=2))
        self.assertIn('INVALID_SHEET', response['error'])

    def test_disputed_ticks_keep_both_completions_until_hard_evidence(self):
        disputed = self.standard_dispute()
        sheet = self.sheet('remaining.json', dict(
            scene_id=self.scene,
            candidates={'1': {'groups': {'A': {'gap': True}}}},
            approved=[{'tick': 2, 'field': 'queue.remaining', 'value': 0}]))
        report = self.verified(sheet, db=disputed)
        self.assertTrue(report['ok'])
        self.assertEqual(report['report_origin'], 'DISPUTED')
        self.assertEqual(report['disputed_reports'], [1])
        self.assertEqual(report['possible_completions'], [1, 2])
        self.assertIsNone(report['completion_tick'])
        self.assertEqual(report['histories'], 2)
        self.assertEqual(report['unconfirmed'],
                         [{'tick': 1, 'field': 'groups.A.gap'}])
        # Originals-first: keep the library reports, then examine actuals.
        self.assertEqual(report['next_pull']['kind'], 'ACTUALS')
        self.assertEqual(report['next_pull']['support']['completion_tick'], 1)
        self.assertEqual(report['next_pull']['support']['actuals_ticks'], [1, 2])
        self.assertEqual(report['next_pull']['support']['reports'],
                         [[0, 'library'], [1, 'library'], [2, 'library']])
        self.assertEqual(report['next_pull']['ticks'], [1, 2])
        self.assertEqual(report['next_pull']['entity'], 'gaps')
        # Actuals-first: keep the tick-2 completion, then pull the tick-1 original.
        actuals = self.verified(sheet, order='actuals', db=disputed)
        self.assertEqual(actuals['possible_completions'], [1, 2])
        self.assertEqual(actuals['next_pull']['kind'], 'ORIGINALS')
        self.assertEqual(actuals['next_pull']['tick'], 1)
        self.assertEqual(actuals['next_pull']['support']['completion_tick'], 2)
        # Read-only: the disputed database is untouched.
        with store.connect(disputed, readonly=True) as conn:
            self.assertEqual(load(conn.execute(
                'SELECT request FROM events WHERE tick=1').fetchone()[0])
                ['groups']['A']['gap'], False)
        # Plain audit keeps its old dialect: it replays the library report and
        # reports the first ledger difference.
        plain = replay.audit(disputed, self.scene)
        self.assertFalse(plain['ok'])
        self.assertEqual((plain['tick'], plain['entity']), (1, 'events'))

    def test_contradicting_hard_evidence_reports_conflict(self):
        disputed = self.standard_dispute()
        # The instructor separately confirms that tick 1 passed one person and
        # that tick 2 records completion at 2: the archive holds both values.
        with store.connect(disputed) as conn, store.transaction(conn):
            for table in ('queues', 'snapshots'):
                data = load(conn.execute(f'SELECT data FROM {table} WHERE scene=? AND tick=1',
                                         (self.scene,)).fetchone()[0])
                queue = data if table == 'queues' else data['queue']
                queue.update(passed=1, departed=1, remaining=0, actual_seconds=1)
                conn.execute(f'UPDATE {table} SET data=? WHERE scene=? AND tick=1',
                             (dump(data), self.scene))
        sheet = self.sheet('conflict.json', dict(
            scene_id=self.scene,
            candidates={'1': {'groups': {'A': {'gap': True}}}},
            approved=[{'tick': 2, 'field': 'queue.remaining', 'value': 0},
                      {'tick': 1, 'field': 'queue.passed', 'value': 1},
                      {'tick': 2, 'field': 'queue.actual_seconds', 'value': 2}]))
        # The archive carries no pass on tick 1, so both hard requirements
        # cannot hold in one history: report the conflict, not a signed tick.
        report = self.verified(sheet, status=5, db=disputed)
        self.assertFalse(report['ok'])
        self.assertEqual(report['status'], 'EVIDENCE_CONFLICT')
        self.assertEqual(report['scene_id'], self.scene)
        self.assertEqual(report['examined'], 2)

    def test_third_tick_resolution_and_receipts_preserved(self):
        disputed = self.standard_dispute()
        sheet = self.sheet('remaining.json', dict(
            scene_id=self.scene,
            candidates={'1': {'groups': {'A': {'gap': True}}}},
            approved=[{'tick': 2, 'field': 'queue.remaining', 'value': 0}]))
        before = self.verified(sheet, db=disputed)
        self.assertEqual(before['possible_completions'], [1, 2])
        with store.connect(disputed, readonly=True) as conn:
            original = {table: [dict(row) for row in conn.execute(
                f'SELECT * FROM {table} WHERE scene=? ORDER BY tick', (self.scene,))]
                for table in ('events', 'queues', 'snapshots')}
        third = self.record('egress', self.egress(3, False, db=disputed))
        self.assertEqual(third['groups']['A']['passage']['passed'], 0)
        self.assertEqual(third['queue']['actual_seconds'], 2)
        with store.connect(disputed, readonly=True) as conn:
            for table, rows in original.items():
                current = [dict(row) for row in conn.execute(
                    f'SELECT * FROM {table} WHERE scene=? AND tick<=2 ORDER BY tick', (self.scene,))]
                self.assertEqual(current, rows)
        closed = self.sheet('closed.json', dict(
            scene_id=self.scene,
            candidates={'1': {'groups': {'A': {'gap': True}}}},
            approved=[{'tick': 2, 'field': 'queue.remaining', 'value': 0},
                      {'tick': 3, 'field': 'queue.actual_seconds', 'value': 2}]))
        report = self.verified(closed, db=disputed)
        self.assertTrue(report['ok'])
        self.assertEqual(report['histories'], 1)
        self.assertEqual(report['possible_completions'], [2])
        self.assertEqual(report['completion_tick'], 2)
        self.assertEqual(report['unconfirmed'], [])

    def test_stop_sign_uncertain_but_completion_signed(self):
        self.scene = 'egress-wide'
        self.seed_scene(self.scene, width=110)
        self.record('egress', self.egress(1, False, scene=self.scene, width=110, stop=10))
        self.record('egress', self.egress(2, False, scene=self.scene, width=110))
        sheet = self.sheet('wide.json', dict(
            scene_id=self.scene,
            candidates={'1': {'stop_mm': -10}},
            approved=[{'tick': 1, 'field': 'queue.passed', 'value': 1},
                      {'tick': 1, 'field': 'queue.actual_seconds', 'value': 1}]))
        report = self.verified(sheet)
        self.assertTrue(report['ok'])
        self.assertEqual(report['possible_completions'], [1])
        self.assertEqual(report['completion_tick'], 1)
        self.assertEqual(report['histories'], 2)
        self.assertEqual(report['report_origin'], 'DISPUTED')
        self.assertEqual(report['disputed_reports'], [1])
        self.assertEqual(report['unconfirmed'], [{'tick': 1, 'field': 'stop_mm'}])
        self.assertEqual(report['next_pull']['support']['completion_tick'], 1)
        self.assertEqual(report['next_pull']['support']['actuals_ticks'], [])
        self.assertEqual(report['next_pull']['kind'], None)

    def test_plain_audit_matches_old_dialect(self):
        entry, steps = self.case('egress-normal')
        for request in steps:
            self.record(entry, request)
        report = load(self.cli('audit', '--db', self.db, '--scene', 'egress-normal'))
        self.assertEqual(report, dict(ok=True, scene_id='egress-normal', tick=3, events=4))
        listing = self.cli('audit', '--help')
        self.assertIn('--sheet', listing)
        self.assertIn('--order', listing)
        with store.connect(self.db) as conn, store.transaction(conn):
            snap = store.one(conn, 'snapshots', 'egress-normal', 1)
            snap['queue']['remaining'] = 88
            conn.execute('UPDATE snapshots SET data=? WHERE scene=? AND tick=1',
                         (dump(snap), 'egress-normal'))
        report = load(self.cli('audit', '--db', self.db, '--scene', 'egress-normal', status=5))
        self.assertEqual(report, dict(ok=False, scene_id='egress-normal', tick=1,
                                     entity='snapshots', field='data.queue.remaining'))

    def test_sheet_approved_values_come_from_database(self):
        self.scene = 'egress-check'
        self.seed_scene()
        self.record('egress', self.egress(1, True))
        self.record('egress', self.egress(2, False))
        # An approved field works off the archive's own stored values; a
        # contradictory claimed value in the sheet must not be inserted.
        with store.connect(self.db) as conn, store.transaction(conn):
            snapshot = store.one(conn, 'snapshots', self.scene, 2)
            snapshot['queue']['remaining'] = 5
            conn.execute('UPDATE snapshots SET data=? WHERE scene=? AND tick=2',
                         (dump(snapshot), self.scene))
            queues = load(conn.execute('SELECT data FROM queues WHERE scene=? AND tick=2',
                                       (self.scene,)).fetchone()[0])
            queues['remaining'] = 5
            conn.execute('UPDATE queues SET data=? WHERE scene=? AND tick=2',
                         (dump(queues), self.scene))
        sheet = self.sheet('approved.json', dict(
            scene_id=self.scene,
            approved=[{'tick': 2, 'group': None, 'entity': 'queue',
                       'field': 'remaining', 'value': 5}]))
        report = self.verified(sheet, status=5)
        self.assertFalse(report['ok'])
        self.assertEqual(report['status'], 'EVIDENCE_CONFLICT')
        self.assertEqual([(item['tick'], item['path'], item['value'])
                          for item in report['approved']],
                         [(2, 'remaining', 5)])

    def test_group_paths_review_only_and_invalid_candidate(self):
        self.scene = 'egress-check'
        self.seed_scene()
        self.record('egress', self.egress(1, False))
        with store.connect(self.db, readonly=True) as conn:
            archived = store.restore(conn, self.scene, 1)
        capacity = archived['groups']['A']['passage']['capacity']
        status = archived['groups']['A']['gap']['status']
        report = self.verified(self.sheet('group.json', dict(
            scene_id=self.scene,
            approved=[{'tick': 1, 'field': 'groups.A.passage.capacity', 'value': capacity},
                      {'tick': 1, 'group': 'A', 'entity': 'gap', 'field': 'status',
                       'value': status}])))['approved']
        self.assertEqual([(item['group'], item['entity'], item['path'], item['value'])
                          for item in report],
                         [('A', 'passage', 'capacity', capacity),
                          ('A', 'gap', 'status', status)])
        # Review entries never count as evidence and cannot change a sign-off.
        reviewed = self.verified(self.sheet('review.json', dict(
            scene_id=self.scene,
            review=[{'tick': 1, 'field': 'queue.passed', 'note': 'needs a look'}])))
        self.assertEqual(reviewed['review'],
                         [{'tick': 1, 'field': 'queue.passed', 'evidence': False}])
        self.assertEqual(reviewed['approved'], [])
        # A candidate that fails the original report validation is rejected.
        bad = self.sheet('bad-value.json', dict(
            scene_id=self.scene,
            candidates={'1': {'groups': {'A': {'gap': 'yes'}}}}))
        response = load(self.cli('audit', '--db', self.db, '--scene', self.scene,
                                 '--sheet', bad, status=2))
        self.assertIn('INVALID_FIELD', response['error'])

    def test_verification_rejects_non_egress_and_foreign_scenes(self):
        entry, steps = self.case('egress-normal')
        for request in steps:
            self.record(entry, request)
        wrong = self.sheet('wrong-scene.json', dict(scene_id='egress-failure', approved=[]))
        response = load(self.cli('audit', '--db', self.db, '--scene', 'egress-normal',
                                 '--sheet', wrong, status=2))
        self.assertIn('INVALID_SHEET', response['error'])
        empty = self.sheet('empty.json', dict(approved=[]))
        other = self.db.with_name('other.db')
        store.init(other)
        seed = next(demo.requests('wave-normal'))
        store.apply(other, 'seed', seed)
        response = load(self.cli('audit', '--db', other, '--scene', 'wave-normal',
                                 '--sheet', empty, status=2))
        self.assertIn('WRONG_MODE', response['error'])
