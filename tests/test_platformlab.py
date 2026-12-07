from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from platformlab import demo, drive, egress, engine, replay, rollcall, store, wave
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
        for module in (wave, drive, egress, engine, rollcall, store, replay, demo):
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


class RollcallTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='platformlab-rollcall-')
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.db = self.dir / 'test.db'
        store.init(self.db)
        self.count = 0

    def cli(self, *args, status=0):
        output = StringIO()
        errors = StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:
                result = error.code
        self.assertEqual(result, status, output.getvalue() + errors.getvalue())
        return load(output.getvalue())

    def apply(self, command, request, status=0):
        self.count += 1
        file = self.dir / f'request-{self.count}.json'
        file.write_text(dump(request), encoding='utf-8')
        return self.cli(command, '--db', self.db, '--file', file, status=status)

    def seed_roster(self, scene, people, roster, status=0):
        seed = dict(scene_id=scene, event_id=f'{scene}-seed', tick=0, expected_revision=0,
                    mode='egress', people=people,
                    groups={name: dict(left_mm=0, right_mm=0, left_speed=200, right_speed=200,
                                       locked=True) for name in 'AB'},
                    roster=roster)
        return self.apply('seed', seed, status=status)

    def report(self, scene, tick, revision, status=0, event=None, **overrides):
        sample = dict(left_mm=100, right_mm=100, pressure_pa=0, isolated=False, gap=False)
        request = dict(scene_id=scene, event_id=event or f'{scene}-tick-{tick}-r{revision}',
                       tick=tick, expected_revision=revision, stop_mm=0,
                       groups={name: dict(sample, **overrides.get(name, {})) for name in 'AB'})
        return self.apply('egress', request, status=status)

    def sign(self, scene, event, tick, group, name, status=0):
        request = dict(scene_id=scene, event_id=event, tick=tick, group=group, name=name)
        return self.apply('sign', request, status=status)

    def sheet(self, scene, tick, group, status=0):
        return self.cli('rollcall', '--db', self.db, '--scene', scene,
                        '--tick', tick, '--group', group, status=status)

    def test_two_students_query_then_sign(self):
        roster = [dict(name='小周', groups=['A', 'B']), dict(name='小许', groups=['A'])]
        seed = self.seed_roster('roll-two', 2, roster)
        self.assertEqual(seed['roster'], roster)
        first = self.report('roll-two', 1, 1)
        self.assertEqual(first['groups']['A']['passage']['passed'], 1)
        self.assertEqual(first['groups']['B']['passage']['passed'], 1)
        sheet = self.sheet('roll-two', 1, 'A')
        self.assertEqual(sheet['signed'], [])
        self.assertEqual(sheet['candidates'], ['小许'])
        self.assertEqual(sheet['recommendation'], '小许')
        self.assertEqual(sheet['after'], {'B': ['小周']})
        rejected = self.sign('roll-two', 'sign-zhou-a', 1, 'A', '小周', status=2)
        self.assertEqual(rejected['error'], 'ROLLCALL_IMBALANCE')
        # 退回不占名字和名额,查询也不占名额
        self.assertEqual(self.sheet('roll-two', 1, 'A')['candidates'], ['小许'])
        self.assertEqual(self.sheet('roll-two', 1, 'A')['signed'], [])
        signed = self.sign('roll-two', 'sign-xu-a', 1, 'A', '小许')
        self.assertEqual(signed['signed'], [dict(tick=1, group='A', name='小许')])
        self.assertEqual(self.sign('roll-two', 'sign-xu-a', 1, 'A', '小许'), signed)
        conflict = self.sign('roll-two', 'sign-xu-a', 1, 'B', '小许', status=3)
        self.assertEqual(conflict['error'], 'EVENT_CONFLICT')
        second = self.sign('roll-two', 'sign-zhou-b', 1, 'B', '小周')
        self.assertEqual([row['name'] for row in second['signed']], ['小许', '小周'])
        used = self.sign('roll-two', 'sign-zhou-again', 1, 'A', '小周', status=2)
        self.assertEqual(used['error'], 'ROLLCALL_USED')
        unknown = self.sign('roll-two', 'sign-nobody', 1, 'A', '小李', status=2)
        self.assertEqual(unknown['error'], 'ROLLCALL_NAME')
        wrong_group = self.sign('roll-two', 'sign-c', 1, 'C', '小许', status=2)
        self.assertEqual(wrong_group['error'], 'ROLLCALL_GROUP')
        late = self.sign('roll-two', 'sign-late', 2, 'A', '小许', status=2)
        self.assertEqual(late['error'], 'TICK_SEQUENCE')
        sheet = self.sheet('roll-two', 1, 'B')
        self.assertEqual([row['event_id'] for row in sheet['signed']], ['sign-xu-a', 'sign-zhou-b'])
        self.assertEqual(sheet['candidates'], [])
        self.assertIsNone(sheet['recommendation'])
        self.assertTrue(self.cli('audit', '--db', self.db, '--scene', 'roll-two')['ok'])

    def test_single_student_report_rejected_at_report_time(self):
        self.seed_roster('roll-one', 1, [dict(name='小郑', groups=['B'])])
        rejected = self.report('roll-one', 1, 1, status=2)
        self.assertEqual(rejected['error'], 'ROLLCALL_IMBALANCE')
        current = self.cli('show', '--db', self.db, '--scene', 'roll-one')
        self.assertEqual((current['tick'], current['revision_after']), (0, 1))
        self.assertEqual(current['queue']['remaining'], 1)
        # 退回未留痕:同一事件号可在原修订改报
        accepted = self.report('roll-one', 1, 1, A=dict(isolated=True))
        self.assertEqual(accepted['groups']['A']['passage']['passed'], 0)
        self.assertEqual(accepted['groups']['B']['passage']['passed'], 1)
        self.assertEqual(accepted['queue']['remaining'], 0)
        sheet = self.sheet('roll-one', 1, 'B')
        self.assertEqual(sheet['candidates'], ['小郑'])
        self.sign('roll-one', 'sign-zheng-b', 1, 'B', '小郑')
        self.assertTrue(self.cli('audit', '--db', self.db, '--scene', 'roll-one')['ok'])

    def test_three_students_recommendation_and_handover(self):
        roster = [dict(name='小周', groups=['A', 'B']), dict(name='小唐', groups=['A', 'B']),
                  dict(name='小许', groups=['A'])]
        for scene in ('roll-zhou', 'roll-xu'):
            self.seed_roster(scene, 3, roster)
            self.report(scene, 1, 1)
        sheet = self.sheet('roll-zhou', 1, 'A')
        self.assertEqual(sheet['candidates'], ['小周', '小唐', '小许'])
        self.assertEqual(sheet['recommendation'], '小许')
        self.assertEqual(sheet['after'], {'B': ['小周', '小唐']})
        # 场景一:教员明确选择沿报名顺序的小周
        self.sign('roll-zhou', 'roll-zhou-sign-1', 1, 'A', '小周')
        rejected = self.report('roll-zhou', 2, 2, status=2, A=dict(isolated=True))
        self.assertEqual(rejected['error'], 'ROLLCALL_IMBALANCE')
        current = self.cli('show', '--db', self.db, '--scene', 'roll-zhou')
        self.assertEqual(current['tick'], 1)
        self.assertEqual(current['queue']['remaining'], 1)
        self.assertEqual(current['groups']['A']['passage']['passed'], 1)
        self.assertEqual(current['groups']['B']['passage']['passed'], 1)
        sheet = self.sheet('roll-zhou', 1, 'A')
        self.assertEqual([row['name'] for row in sheet['signed']], ['小周'])
        accepted = self.report('roll-zhou', 2, 2, B=dict(isolated=True))
        self.assertEqual(accepted['groups']['A']['passage']['passed'], 1)
        self.assertEqual(accepted['queue']['remaining'], 0)
        # 场景二:签推荐的小许,原 B 门第二拍应接受
        self.sign('roll-xu', 'roll-xu-sign-1', 1, 'A', '小许')
        accepted = self.report('roll-xu', 2, 2, A=dict(isolated=True))
        self.assertEqual(accepted['groups']['B']['passage']['passed'], 1)
        self.assertEqual(accepted['queue']['remaining'], 0)
        self.sign('roll-xu', 'roll-xu-sign-2', 1, 'B', '小周')
        used = self.sign('roll-xu', 'roll-xu-sign-3', 2, 'B', '小周', status=2)
        self.assertEqual(used['error'], 'ROLLCALL_USED')
        full = self.sign('roll-xu', 'roll-xu-sign-4', 1, 'A', '小唐', status=2)
        self.assertEqual(full['error'], 'ROLLCALL_SLOT')
        done = self.sign('roll-xu', 'roll-xu-sign-5', 2, 'B', '小唐')
        self.assertEqual([row['name'] for row in done['signed']], ['小许', '小周', '小唐'])
        self.assertEqual(self.sign('roll-xu', 'roll-xu-sign-5', 2, 'B', '小唐'), done)
        conflict = self.sign('roll-xu', 'roll-xu-sign-5', 1, 'B', '小唐', status=3)
        self.assertEqual(conflict['error'], 'EVENT_CONFLICT')
        for scene in ('roll-zhou', 'roll-xu'):
            self.assertTrue(self.cli('audit', '--db', self.db, '--scene', scene)['ok'])

    def test_roster_validation_and_rosterless_scene(self):
        plain = dict(scene_id='plain', event_id='plain-seed', tick=0, expected_revision=0,
                     mode='egress', people=1,
                     groups={name: dict(left_mm=0, right_mm=0, left_speed=200, right_speed=200,
                                        locked=True) for name in 'AB'})
        self.apply('seed', plain)
        reported = self.report('plain', 1, 1)
        self.assertEqual(reported['groups']['A']['passage']['passed'], 1)
        missing = self.sign('plain', 'plain-sign', 1, 'A', '小周', status=2)
        self.assertEqual(missing['error'], 'ROSTER_NOT_FOUND')
        absent = self.sheet('plain', 1, 'A', status=2)
        self.assertEqual(absent['error'], 'ROSTER_NOT_FOUND')
        self.assertTrue(self.cli('audit', '--db', self.db, '--scene', 'plain')['ok'])
        bad_size = dict(plain, scene_id='bad-size', event_id='bad-size-seed',
                        roster=[dict(name='小周', groups=['A']), dict(name='小许', groups=['A'])])
        self.assertEqual(self.apply('seed', bad_size, status=2)['error'], 'ROSTER_SIZE')
        bad_mode = dict(plain, scene_id='bad-mode', event_id='bad-mode-seed',
                        mode='drive', people=0, roster=[])
        self.assertEqual(self.apply('seed', bad_mode, status=2)['error'], 'ROSTER_MODE')
        bad_name = dict(plain, scene_id='bad-name', event_id='bad-name-seed', people=2,
                        roster=[dict(name='小周', groups=['A']), dict(name='小周', groups=['B'])])
        self.assertEqual(self.apply('seed', bad_name, status=2)['error'], 'ROSTER_NAME')
        bad_groups = dict(plain, scene_id='bad-groups', event_id='bad-groups-seed',
                          roster=[dict(name='小周', groups=['C'])])
        self.assertEqual(self.apply('seed', bad_groups, status=2)['error'], 'ROSTER_GROUPS')
