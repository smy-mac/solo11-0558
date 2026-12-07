from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from platformlab import lock_window, store
from platformlab.__main__ import main
from platformlab.input import Conflict, InputError, load

SCENE = 'lock-drill'


def seed(scene=SCENE, people=10, position=100, speed=100, groups=('A', 'B')):
    return {
        'scene_id': scene, 'event_id': 'event-0', 'tick': 0, 'expected_revision': 0,
        'mode': 'joint', 'people': people,
        'groups': {name: dict(left_mm=position, right_mm=position,
                              left_speed=speed, right_speed=speed, locked=False)
                   for name in groups},
    }


def spec(commands, pulse_pa=0, powered=True, beam=False, gap=False):
    return dict(pulse_pa=pulse_pa, powered=powered, beam=beam, gap=gap,
                commands=list(commands))


def standard_sheet(event='win-1', scene=SCENE, candidates=(2, 4), min_evacuated=6,
                   a_commands=None):
    if a_commands is None:
        a_commands = [['CLOSE', 'OPEN'], ['HOLD', 'CLOSE'],
                      ['OPEN', 'CLOSE'], ['HOLD']]
    return {
        'scene_id': scene, 'event_id': event, 'expected_revision': 1, 'tick': 0,
        'horizon': 4, 'min_evacuated': min_evacuated,
        'inspection_ticks': list(candidates),
        'ticks': [dict(stop_mm=0, groups={'A': spec(a_commands[i]),
                                          'B': spec(['HOLD'])})
                  for i in range(4)],
    }


def step(tick, revision, a_command, *, scene=SCENE, event=None, pulse_a=0,
         powered=True, beam=False, gap=False, stop_mm=0, b_command='HOLD'):
    return {
        'scene_id': scene, 'event_id': event or f'event-{tick}', 'tick': tick,
        'expected_revision': revision, 'stop_mm': stop_mm,
        'groups': {
            'A': dict(command=a_command, pulse_pa=pulse_a, powered=powered,
                      beam=beam, gap=gap),
            'B': dict(command=b_command, pulse_pa=0, powered=True,
                      beam=False, gap=False),
        },
    }


def booking(event, *, inspection_tick=None, preference='earliest', tick=0,
            revision=1, scene=SCENE):
    request = dict(scene_id=scene, event_id=event, expected_revision=revision,
                   tick=tick, preference=preference)
    if inspection_tick is not None:
        request['inspection_tick'] = inspection_tick
    return request


class LockWindowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='platformlab-window-')
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'window.db'
        store.init(self.db)
        store.apply(self.db, 'seed', seed())

    def query(self, sheet_request=None):
        return store.apply_window(self.db, sheet_request or standard_sheet())

    def book(self, event='book-1', **kwargs):
        return store.apply_book(self.db, booking(event, **kwargs))

    def cli(self, *args, status=0):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:
                result = error.code
        self.assertEqual(result, status, output.getvalue() + errors.getvalue())
        return output.getvalue()

    def write(self, name, payload):
        path = self.db.with_name(name)
        path.write_text(__import__('json').dumps(payload), encoding='utf-8')
        return path

    def test_query_returns_two_pareto_arrangements_with_expected_flows(self):
        receipt = self.query()
        self.assertTrue(receipt['ok'])
        self.assertEqual([row['inspection_tick'] for row in receipt['arrangements']], [2, 4])
        self.assertEqual([row['per_tick_passed'] for row in receipt['arrangements']],
                         [[1, 1, 2, 2], [3, 2, 1, 1]])
        self.assertEqual([row['evacuated'] for row in receipt['arrangements']], [6, 7])
        self.assertEqual([row['remaining'] for row in receipt['arrangements']], [4, 3])
        self.assertTrue(all(row['bookable'] for row in receipt['arrangements']))
        # 同一检查拍只报一条，且两张票各在一个维度占优、都在 options 里
        self.assertEqual(len(receipt['options']), 2)
        self.assertEqual([row['inspection_tick'] for row in receipt['options']], [2, 4])
        self.assertTrue(receipt['options'][0]['default'])
        self.assertFalse(receipt['options'][1]['default'])
        self.assertEqual(receipt['default_inspection_tick'], 2)
        self.assertTrue(receipt['bookable'])
        # 检查拍 A 门路线必须是 HOLD
        for row in receipt['arrangements']:
            self.assertEqual(row['route']['A'][row['inspection_tick'] - 1], 'HOLD')

    def test_default_prefers_earliest_and_flow_prefers_throughput(self):
        self.query()
        early = self.book('book-early')
        self.assertEqual(early['inspection_tick'], 2)
        self.assertEqual(early['preference'], 'earliest')
        # 明确改选第 4 拍
        with store.connect(self.db) as conn:
            conn.execute('DELETE FROM window_bookings')
        late = self.book('book-flow', inspection_tick=4, preference='flow')
        self.assertEqual(late['inspection_tick'], 4)
        # 纯偏好默认
        with store.connect(self.db) as conn:
            conn.execute('DELETE FROM window_bookings')
        flow = self.book('book-flow-default', preference='flow')
        self.assertEqual(flow['inspection_tick'], 4)

    def test_restricted_sheet_has_no_bookable_walk(self):
        # 候选只剩第 4 拍，且第 2 拍 A 门只有 HOLD
        restricted = standard_sheet(
            event='win-restricted', candidates=(4,),
            a_commands=[['CLOSE', 'OPEN'], ['HOLD'], ['OPEN', 'CLOSE'], ['HOLD']])
        receipt = store.apply_window(self.db, restricted)
        self.assertFalse(receipt['bookable'])
        self.assertEqual(receipt['options'], [])
        self.assertIsNone(receipt['default_inspection_tick'])
        # 锁况走法仍存在，只是表末多撤离不足 6 人
        self.assertEqual(len(receipt['arrangements']), 1)
        arrangement = receipt['arrangements'][0]
        self.assertEqual(arrangement['inspection_tick'], 4)
        self.assertFalse(arrangement['bookable'])
        self.assertLess(arrangement['evacuated'], 6)
        with self.assertRaisesRegex(InputError, 'WINDOW_NO_BOOKABLE_PLAN'):
            self.book('book-impossible')
        with self.assertRaisesRegex(InputError, 'WINDOW_TICK_NOT_AVAILABLE'):
            self.book('book-tick-2', inspection_tick=2)

    def test_book_tick_two_runs_full_horizon_and_settles(self):
        self.query()
        booked = self.book()
        self.assertEqual(booked['status'], 'booked')
        first = store.apply(self.db, 'step', step(1, 1, 'CLOSE', event='tick-1'))
        # 首拍实绩：A 入锁，B 过一人，候队余 9
        self.assertEqual(first['groups']['A']['mechanical']['lock'], 'ENGAGED')
        self.assertEqual(first['groups']['B']['passage']['passed'], 1)
        self.assertEqual(first['queue']['remaining'], 9)
        # 检查拍 100 Pa：锁钩无法保持，整笔退回
        with self.assertRaisesRegex(InputError, 'WINDOW_LOCK_NOT_HELD'):
            store.apply(self.db, 'step',
                        step(2, 2, 'HOLD', pulse_a=100, event='tick-2-bad'))
        self.assertEqual(store.show(self.db, SCENE)['tick'], 1)
        self.assertEqual(store.show(self.db, SCENE)['queue']['remaining'], 9)
        with store.connect(self.db) as conn:
            self.assertEqual(store.window_booking(conn, SCENE)['status'], 'booked')
        # 原修订把激励改回零，继续办完
        second = store.apply(self.db, 'step', step(2, 2, 'HOLD', event='tick-2'))
        self.assertEqual(second['groups']['A']['mechanical']['lock'], 'ENGAGED')
        third = store.apply(self.db, 'step', step(3, 3, 'OPEN', event='tick-3'))
        self.assertEqual(third['queue']['remaining'], 6)
        fourth = store.apply(self.db, 'step', step(4, 4, 'HOLD', event='tick-4'))
        self.assertEqual(fourth['queue']['remaining'], 4)
        self.assertEqual(10 - fourth['queue']['remaining'], 6)
        with store.connect(self.db) as conn:
            settled = store.window_booking(conn, SCENE)
        self.assertEqual(settled['status'], 'completed')
        # 结清后恢复普通报拍：单外指令不再被窗口拦截
        after = store.apply(self.db, 'step', step(5, 5, 'VERIFY', event='tick-5'))
        self.assertEqual(after['tick'], 5)

    def test_book_tick_four_rejects_first_close_then_continues(self):
        self.query()
        self.book(inspection_tick=4)
        # 首拍改报 CLOSE：本拍合法入锁、B 过一人，但续跑表末最多再多撤离 4 人
        with self.assertRaisesRegex(InputError, 'WINDOW_HEADCOUNT_UNREACHABLE'):
            store.apply(self.db, 'step', step(1, 1, 'CLOSE', event='tick-1-bad'))
        self.assertEqual(store.show(self.db, SCENE)['tick'], 0)
        self.assertEqual(store.show(self.db, SCENE)['queue']['remaining'], 10)
        with store.connect(self.db) as conn:
            self.assertEqual(store.window_booking(conn, SCENE)['status'], 'booked')
        # 试算上限本身：首拍 CLOSE 之后，剩余三拍最多再走 3 人
        closed_state = None
        with TemporaryDirectory() as tmp:
            other = Path(tmp) / 'probe.db'
            store.init(other)
            store.apply(other, 'seed', seed())
            closed_state = store.apply(other, 'step', step(1, 1, 'CLOSE', event='tick-1'))
        future = lock_window.best_route(closed_state, standard_sheet()['ticks'],
                                        inspection_pos=4, start_i=1, base_tick=1)
        self.assertEqual(future['evacuated'], 3)
        # 改报 OPEN 才能继续，按路线办完
        first = store.apply(self.db, 'step', step(1, 1, 'OPEN', event='tick-1'))
        self.assertEqual(first['queue']['remaining'], 7)
        second = store.apply(self.db, 'step', step(2, 2, 'CLOSE', event='tick-2'))
        self.assertEqual(second['queue']['remaining'], 5)
        third = store.apply(self.db, 'step', step(3, 3, 'CLOSE', event='tick-3'))
        self.assertEqual(third['queue']['remaining'], 4)
        fourth = store.apply(self.db, 'step', step(4, 4, 'HOLD', event='tick-4'))
        self.assertEqual(fourth['queue']['remaining'], 3)
        self.assertEqual(fourth['groups']['A']['mechanical']['lock'], 'ENGAGED')
        with store.connect(self.db) as conn:
            self.assertEqual(store.window_booking(conn, SCENE)['status'], 'completed')

    def test_unlisted_command_and_inspection_hold_are_enforced(self):
        self.query()
        self.book()
        with self.assertRaisesRegex(InputError, 'WINDOW_COMMAND_NOT_LISTED'):
            store.apply(self.db, 'step', step(1, 1, 'VERIFY', event='bad-command'))
        self.assertEqual(store.show(self.db, SCENE)['tick'], 0)
        # 合法首拍
        store.apply(self.db, 'step', step(1, 1, 'CLOSE', event='tick-1'))
        # 检查拍改报单内的非 HOLD 指令
        with self.assertRaisesRegex(InputError, 'WINDOW_HOLD_REQUIRED'):
            store.apply(self.db, 'step', step(2, 2, 'CLOSE', event='bad-hold'))
        self.assertEqual(store.show(self.db, SCENE)['tick'], 1)

    def test_measured_samples_replace_forecast_without_moving_inspection(self):
        self.query()
        self.book(inspection_tick=4)
        # 首拍用实测环境样本替代预报（数值不同但等价条件：仍对齐、载荷合格）
        measured = step(1, 1, 'OPEN', pulse_a=0, stop_mm=0, event='measured-1')
        measured['groups']['A']['beam'] = False
        receipt = store.apply(self.db, 'step', measured)
        self.assertEqual(receipt['parking']['stop_mm'], 0)
        self.assertEqual(receipt['groups']['A']['load']['pulse_pa'], 0)
        self.assertEqual(receipt['queue']['remaining'], 7)
        # 检查拍仍固定在场景第 4 拍，不会因为改报挪期
        with store.connect(self.db) as conn:
            active = store.window_booking(conn, SCENE)
        self.assertEqual(active['scene_inspection_tick'], 4)
        self.assertEqual(active['status'], 'booked')

    def test_rejections_keep_queue_and_booking_after_reopen(self):
        self.query()
        self.book()
        store.apply(self.db, 'step', step(1, 1, 'CLOSE', event='tick-1'))
        with self.assertRaises(InputError):
            store.apply(self.db, 'step',
                        step(2, 2, 'HOLD', pulse_a=100, event='tick-2-bad'))
        # 关库重开：另起连接读同一文件，实绩与订票都还在
        with store.connect(self.db, readonly=True) as conn:
            self.assertEqual(conn.execute('SELECT tick FROM scenes').fetchone()['tick'], 1)
            active = store.window_booking(conn, SCENE)
        self.assertEqual(active['base_tick'], 0)
        self.assertEqual(active['inspection_tick'], 2)
        self.assertEqual(active['status'], 'booked')
        snapshot = store.show(self.db, SCENE)
        self.assertEqual(snapshot['queue']['remaining'], 9)
        self.assertEqual(snapshot['groups']['A']['mechanical']['lock'], 'ENGAGED')

    def test_window_and_book_are_idempotent_and_conflict_checked(self):
        first = self.query()
        second = self.query()
        self.assertEqual(first, second)
        booked = self.book()
        self.assertEqual(self.book(), booked)
        # 同 event_id 改内容 -> EVENT_CONFLICT
        altered = standard_sheet()
        altered['min_evacuated'] = 5
        with self.assertRaises(Conflict):
            store.apply_window(self.db, altered)
        # 不同 event_id 的新查单合法，不受旧单内容影响
        another = standard_sheet(event='win-other', min_evacuated=5)
        other_receipt = store.apply_window(self.db, another)
        self.assertEqual(other_receipt['min_evacuated'], 5)
        # 已有活动订票时再订 -> WINDOW_ALREADY_BOOKED
        with self.assertRaisesRegex(Conflict, 'WINDOW_ALREADY_BOOKED'):
            self.book('book-other', inspection_tick=4)
        # 时钟/版本不符
        late = standard_sheet(event='win-late')
        late['tick'] = 1
        with self.assertRaises(Conflict):
            store.apply_window(self.db, late)
        wrong_rev = standard_sheet(event='win-rev')
        wrong_rev['expected_revision'] = 99
        with self.assertRaises(Conflict):
            store.apply_window(self.db, wrong_rev)

    def test_sheet_validation_rejects_bad_shapes(self):
        good = standard_sheet()
        bad_cases = [
            dict(good, horizon=1),
            dict(good, horizon=9),
            dict(good, inspection_ticks=[1]),
            dict(good, inspection_ticks=[2, 2]),
            dict(good, min_evacuated=-1),
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(InputError):
                    store.apply_window(self.db, case)
        missing = deepcopy(good)
        del missing['ticks'][0]['groups']['A']['beam']
        with self.assertRaisesRegex(InputError, 'INVALID_FIELDS'):
            store.apply_window(self.db, missing)
        too_many = deepcopy(good)
        too_many['ticks'][0]['groups']['A']['commands'] = ['HOLD', 'OPEN', 'CLOSE', 'VERIFY']
        with self.assertRaisesRegex(InputError, 'INVALID_FIELD'):
            store.apply_window(self.db, too_many)
        unknown_command = deepcopy(good)
        unknown_command['ticks'][0]['groups']['A']['commands'] = ['FLY']
        with self.assertRaisesRegex(InputError, 'INVALID_FIELD'):
            store.apply_window(self.db, unknown_command)
        wrong_groups = deepcopy(good)
        del wrong_groups['ticks'][0]['groups']['B']
        with self.assertRaisesRegex(InputError, 'INVALID_GROUPS'):
            store.apply_window(self.db, wrong_groups)

    def test_booking_without_sheet_and_stale_sheet_are_rejected(self):
        fresh_db = self.db.with_name('fresh.db')
        store.init(fresh_db)
        store.apply(fresh_db, 'seed', seed(scene='lonely'))
        with self.assertRaisesRegex(InputError, 'WINDOW_SHEET_NOT_FOUND'):
            store.apply_book(fresh_db, booking('b', scene='lonely'))
        # 查单后先推进一拍，旧单即过期
        self.query()
        self.book()
        store.apply(self.db, 'step', step(1, 1, 'CLOSE', event='tick-1'))
        stale = booking('late-book', inspection_tick=4, tick=1, revision=2)
        with self.assertRaisesRegex(InputError, 'WINDOW_SHEET_STALE'):
            store.apply_book(self.db, stale)

    def test_pareto_and_select_default_rules(self):
        options = [
            dict(inspection_tick=2, evacuated=6),
            dict(inspection_tick=4, evacuated=7),
            dict(inspection_tick=3, evacuated=5),   # 被第 2 拍比下去
            dict(inspection_tick=4, evacuated=6),   # 被第 2 拍比下去
            dict(inspection_tick=2, evacuated=6),   # 完全并列，不互斥
        ]
        kept = lock_window.pareto_options(options)
        self.assertEqual([(row['inspection_tick'], row['evacuated']) for row in kept],
                         [(2, 6), (2, 6), (4, 7)])
        self.assertEqual(
            lock_window.select_default(kept, 'earliest')['inspection_tick'], 2)
        self.assertEqual(
            lock_window.select_default(kept, 'flow')['inspection_tick'], 4)

    def test_cli_window_book_and_step_branch(self):
        seed_file = self.write('seed.json', seed())
        self.cli('seed', '--db', self.db, '--file', seed_file)
        window_file = self.write('window.json', standard_sheet())
        receipt = load(self.cli('window', '--db', self.db, '--file', window_file))
        self.assertEqual(receipt['default_inspection_tick'], 2)
        book_file = self.write('book.json', booking('book-cli'))
        booked = load(self.cli('book', '--db', self.db, '--file', book_file))
        self.assertEqual(booked['inspection_tick'], 2)
        # 非法报拍经 CLI 退回，退出码 2
        bad_file = self.write('bad.json', step(1, 1, 'VERIFY', event='bad'))
        rejected = load(self.cli('step', '--db', self.db, '--file', bad_file, status=2))
        self.assertIn('WINDOW_COMMAND_NOT_LISTED', rejected['error'])
        good_file = self.write('good.json', step(1, 1, 'CLOSE', event='tick-1'))
        accepted = load(self.cli('step', '--db', self.db, '--file', good_file))
        self.assertEqual(accepted['groups']['A']['mechanical']['lock'], 'ENGAGED')
        self.assertEqual(accepted['queue']['remaining'], 9)

    def test_unbooked_legacy_scene_still_reports_and_audits(self):
        from platformlab import demo as demo_module, replay
        # 用既有夹具走完整旧流程：窗口表对老场景完全透明
        seed_request, *frames = demo_module.requests('overload-normal')
        legacy_db = self.db.with_name('legacy.db')
        store.init(legacy_db)
        store.apply(legacy_db, 'seed', seed_request)
        entry = 'step' if seed_request['mode'] == 'joint' else seed_request['mode']
        last = None
        for request in frames:
            last = store.apply(legacy_db, entry, request)
        self.assertEqual(last['tick'], len(frames))
        report = replay.audit(legacy_db, seed_request['scene_id'])
        self.assertTrue(report['ok'])
        # 从未查单订票的场景读不到窗口记录
        with store.connect(legacy_db, readonly=True) as conn:
            self.assertIsNone(store.window_booking(conn, seed_request['scene_id']))


if __name__ == '__main__':
    unittest.main()
