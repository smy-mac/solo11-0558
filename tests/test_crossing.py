"""跨拍通行课目（platformlab.crossing）的报拍与查账覆盖。

所有用例都在临时目录的 SQLite 库上办理，请求经 ``store.apply``（``step``
入口的同一内核）与 ``platformlab.__main__.main``（CLI 报拍/查账入口）
两条路径提交，并由 ``replay.audit`` 重放实际提交的课目事件。
"""

from copy import deepcopy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from platformlab import crossing, demo, replay, store
from platformlab.__main__ import main
from platformlab.crossing import CrossingBlocked
from platformlab.input import InputError, load

ROOT = Path(__file__).resolve().parents[1]


def canonical_seed(scene='crossing-case', people=1, groups=None):
    groups = groups or {'A': dict(left_mm=200, right_mm=200,
                                  left_speed=300, right_speed=300, locked=False)}
    return dict(scene_id=scene, event_id=f'{scene}-seed', tick=0,
                expected_revision=0, mode='joint', people=people,
                crossing=True, groups=deepcopy(groups))


def hold_beat(scene, tick, revision, event_id, stop_mm=0):
    return dict(scene_id=scene, event_id=event_id, tick=tick,
                expected_revision=revision, stop_mm=stop_mm,
                groups={'A': dict(command='HOLD', pulse_pa=0, powered=True,
                                  beam=False, gap=False)})


def close_beat(scene, tick, revision, event_id, *, stop_mm=0, pulse_pa=0,
               command='CLOSE'):
    return dict(scene_id=scene, event_id=event_id, tick=tick,
                expected_revision=revision, stop_mm=stop_mm,
                groups={'A': dict(command=command, pulse_pa=pulse_pa,
                                  powered=True, beam=False, gap=False)})


def segment_map(receipt):
    return receipt['groups']['A']['motion']['crossing']['segments']


class CrossingCourseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='platformlab-crossing-')
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.db = self.tmp / 'crossing.db'
        store.init(self.db)

    def apply(self, request, entry='step'):
        return store.apply(self.db, entry, request)

    def cli(self, *args, status=0):
        output, errors = StringIO(), StringIO()
        import contextlib
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:
                result = error.code
        self.assertEqual(result, status, output.getvalue() + errors.getvalue())
        return load(output.getvalue())

    def fixture_sequence(self, name):
        requests = list(demo.requests(name))
        seed, steps = requests[0], requests[1:]
        self.apply(seed, 'seed')
        receipts = [self.apply(request) for request in steps]
        return seed, steps, receipts

    def assert_conservation(self, receipt, initial):
        queue = receipt['queue']
        transit = sum(len(group['crossing']['markers'])
                      for group in receipt['groups'].values() if group.get('crossing'))
        arrived = sum(group['crossing']['arrived_total']
                      for group in receipt['groups'].values() if group.get('crossing'))
        self.assertEqual((queue['remaining'], transit, arrived),
                         (queue['remaining'], transit, arrived))
        self.assertEqual(initial, queue['remaining'] + transit + arrived)
        self.assertEqual(queue['departed'], transit + arrived)
        return transit, arrived

    # ---- 首拍 HOLD：进门即离队，走满一秒半，拍末尚需半秒 -----------------

    def test_first_hold_admits_one_marker_with_half_second_left(self):
        requests = list(demo.requests('crossing-clear'))
        self.apply(requests[0], 'seed')
        first = self.apply(requests[1])  # 仅首拍 HOLD
        self.assertEqual(first['tick'], 1)
        self.assertEqual(first['revision_before'], 1)
        self.assertEqual(first['revision_after'], 2)

        queue = first['queue']
        self.assertEqual(queue['initial'], 1)
        self.assertEqual(queue['waiting_before'], 1)
        self.assertEqual(queue['remaining'], 0)          # 候队为零
        self.assertEqual(queue['departed'], 1)         # 新人立刻离开候队
        self.assertEqual(queue['in_transit'], 1)
        self.assertEqual(queue['admitted_this_tick'], 1)
        self.assertEqual(queue['arrived_this_tick'], 0)  # 实际到达为零
        self.assertEqual(queue['arrived_total'], 0)
        self.assertIsNone(queue['actual_seconds'])

        ledger = first['groups']['A']['crossing']
        self.assertEqual(ledger['arrived_this_tick'], 0)
        self.assertEqual(ledger['arrived_total'], 0)
        self.assertEqual(len(ledger['markers']), 1)
        marker = ledger['markers'][0]
        self.assertEqual(marker['id'], 'M1')
        self.assertEqual(marker['entered_tick'], 1)
        self.assertEqual(marker['enter_time'], 0)
        self.assertEqual(marker['walk_seconds'], '3/2')
        self.assertEqual(marker['remaining_seconds'], '1/2')  # 尚需半秒
        self.assertEqual(marker['exit_time'], '3/2')

        self.assertEqual(first['groups']['A']['leaves']['left']['mm'], 200)
        self.assertEqual(first['groups']['A']['leaves']['right']['mm'], 200)
        self.assertEqual(first['groups']['A']['mechanical']['lock'], 'FREE')
        self.assertEqual(first['groups']['A']['motion']['reasons'], [])
        self.assert_conservation(first, 1)
        self.assertEqual(first['crossing']['counts'],
                         dict(initial=1, waiting=0, in_transit=1, arrived_total=0))

        # 查账入口按拍取回同一份入洞回执。
        self.assertEqual(store.show(self.db, 'crossing-clear', 1), first)
        audit = replay.audit(self.db, 'crossing-clear')
        self.assertEqual(audit, dict(ok=True, scene_id='crossing-clear', tick=1, events=2))

    # ---- 零激励 CLOSE：边界先行，守住 300 mm 到半秒，剩余半秒闭合入锁 -----

    def test_zero_pressure_boundary_policy_closes_and_locks_at_tick_two(self):
        _, steps, receipts = self.fixture_sequence('crossing-clear')
        second = receipts[1]  # tick 2 CLOSE pulse 0

        group = second['groups']['A']
        self.assertEqual(group['leaves']['left']['mm'], 0)
        self.assertEqual(group['leaves']['right']['mm'], 0)
        self.assertEqual(group['mechanical']['lock'], 'ENGAGED')  # 拍末闭合入锁
        self.assertEqual(group['motion']['speed_mm_s'], {'left': 300, 'right': 300})
        self.assertEqual(group['motion']['reasons'], [])
        self.assertIsNone(group['witness'])  # 正常电动关门当拍入锁，不产生复核见证

        ledger = group['crossing']
        self.assertEqual(ledger['arrived_this_tick'], 1)
        self.assertEqual(ledger['arrived_total'], 1)
        self.assertEqual(ledger['markers'], [])
        self.assertEqual(ledger['arrivals'],
                         [dict(id='M1', tick=2, arrival_time='3/2')])
        self.assertEqual(second['queue']['actual_seconds'], '3/2')  # 完成时刻保留半秒
        self.assert_conservation(second, 1)
        self.assertEqual(second['crossing']['complete_seconds'], '3/2')

        segments = segment_map(second)
        self.assertEqual([(s['kind'], s['phase']) for s in segments],
                         [('move', 'occupied'), ('hold', 'occupied'),
                          ('move', 'after_exit')])
        move_to_boundary, yield_segment, continue_close = segments
        self.assertEqual((move_to_boundary['start_s'], move_to_boundary['end_s'],
                          move_to_boundary['duration_s']), (0, '1/6', '1/6'))
        self.assertEqual(move_to_boundary['from_mm'], {'left': 200, 'right': 200})
        self.assertEqual(move_to_boundary['to_mm'], {'left': 150, 'right': 150})
        self.assertEqual(move_to_boundary['delta_mm'], {'left': -50, 'right': -50})
        self.assertEqual(move_to_boundary['speed_mm_s'], {'left': 300, 'right': 300})

        self.assertEqual(yield_segment['start_s'], '1/6')
        self.assertEqual(yield_segment['end_s'], '1/2')
        self.assertEqual(yield_segment['duration_s'], '1/3')
        self.assertEqual(yield_segment['reason'], 'CROSSING_CLEARANCE_BOUNDARY')
        self.assertEqual(yield_segment['to_mm'], {'left': 150, 'right': 150})

        self.assertEqual((continue_close['start_s'], continue_close['end_s'],
                          continue_close['duration_s']), ('1/2', 1, '1/2'))
        self.assertEqual(continue_close['from_mm'], {'left': 150, 'right': 150})
        self.assertEqual(continue_close['to_mm'], {'left': 0, 'right': 0})
        self.assertEqual(continue_close['delta_mm'], {'left': -150, 'right': -150})

        course_motion = group['motion']['crossing']
        self.assertEqual(course_motion['policy'], 'BOUNDARY_FIRST_PAUSE')
        self.assertEqual(course_motion['required_width_mm'], 300)
        self.assertEqual(course_motion['deduction_mm'], 0)
        self.assertEqual(course_motion['boundary_sum_mm'], 300)
        self.assertEqual(course_motion['occupancy_window_s'], '1/2')
        self.assertEqual(course_motion['min_net_width_mm'], 300)  # 恰好 300 通过

        self.assertTrue(replay.audit(self.db, 'crossing-clear')['ok'])
        audit_cli = self.cli('audit', '--db', self.db, '--scene', 'crossing-clear')
        self.assertTrue(audit_cli['ok'])
        show = self.cli('show', '--db', self.db, '--scene', 'crossing-clear')
        self.assertEqual(show, second)

    # ---- 51 mm 停车偏差整拍退回；原修订重报 20 Pa 对齐 CLOSE -------------

    def test_misaligned_beat_rolls_back_and_retry_with_original_revision(self):
        scene = 'crossing-rollback'
        first = self.apply(canonical_seed(scene), 'seed')
        self.assertEqual(first['revision_after'], 1)
        beat1 = hold_beat(scene, 1, 1, f'{scene}-e1')
        first_receipt = self.apply(beat1)
        self.assertEqual(first_receipt['groups']['A']['crossing']['markers'][0]
                         ['remaining_seconds'], '1/2')

        bad2 = close_beat(scene, 2, 2, f'{scene}-e2-bad', stop_mm=51, pulse_pa=0)
        bad_file = self.tmp / 'bad2.json'
        bad_file.write_text(json.dumps(bad2), encoding='utf-8')
        blocked_cli = self.cli('step', '--db', self.db, '--file', bad_file, status=2)
        self.assertFalse(blocked_cli['ok'])
        self.assertEqual(blocked_cli['status'], 2)
        self.assertIn('CROSSING_UNSAFE_ROLLBACK', blocked_cli['error'])
        self.assertIn('MISALIGNED', blocked_cli['error'])

        with self.assertRaises(CrossingBlocked) as raised:
            self.apply(deepcopy(bad2))
        self.assertEqual(raised.exception.tick, 2)
        self.assertIn('MISALIGNED', raised.exception.reasons)

        # 退回后场景仍停在已生效的首拍：版本、拍号、原回执、在途剩余都保留。
        head = store.show(self.db, scene)
        self.assertEqual((head['tick'], head['revision_after']), (1, 2))
        self.assertEqual(store.show(self.db, scene, 1), first_receipt)
        with store.connect(self.db, readonly=True) as conn:
            self.assertEqual(conn.execute(
                'SELECT count(*) FROM events WHERE scene=?', (scene,)).fetchone()[0], 2)
            for table in ('events', 'crossings', 'motions', 'queues', 'snapshots',
                          'parking'):
                self.assertEqual(
                    conn.execute(f'SELECT count(*) FROM {table} WHERE scene=? AND tick=2',
                                 (scene,)).fetchone()[0], 0, msg=table)
            restored = store.restore(conn, scene, 1)
        marker = restored['groups']['A']['crossing']['markers'][0]
        self.assertEqual(marker['remaining_seconds'], '1/2')
        self.assertEqual(restored['queue']['remaining'], 0)

        # 用原修订（expected_revision=2）重报对齐的 20 Pa CLOSE。
        good2 = close_beat(scene, 2, 2, f'{scene}-e2-good', stop_mm=0, pulse_pa=20)
        r2 = self.apply(good2)
        group = r2['groups']['A']
        self.assertEqual(group['load']['pressure_pa'], 20)
        self.assertEqual(group['load']['deformation_mm'], 2)      # 单侧 2 mm
        self.assertEqual(group['motion']['speed_mm_s'], {'left': 280, 'right': 280})

        segs = segment_map(r2)
        move_boundary, yield_seg, continue_close = segs
        self.assertEqual((move_boundary['end_s'], move_boundary['duration_s']),
                         ('6/35', '6/35'))
        self.assertEqual(move_boundary['to_mm'], {'left': 152, 'right': 152})
        self.assertEqual(move_boundary['delta_mm'], {'left': -48, 'right': -48})
        self.assertEqual(yield_seg['start_s'], '6/35')
        self.assertEqual(yield_seg['end_s'], '1/2')
        self.assertEqual(yield_seg['duration_s'], '23/70')
        self.assertEqual(yield_seg['to_mm'], {'left': 152, 'right': 152})
        self.assertEqual(continue_close['to_mm'], {'left': 12, 'right': 12})
        self.assertEqual(continue_close['delta_mm'], {'left': -140, 'right': -140})

        self.assertEqual(group['leaves']['left']['mm'], 12)   # 拍末各剩 12 mm
        self.assertEqual(group['leaves']['right']['mm'], 12)
        self.assertEqual(group['mechanical']['lock'], 'FREE')  # 拍末不得入锁
        self.assertIn('LEAVES_OPEN', group['motion']['reasons'])
        self.assertEqual(group['crossing']['arrived_this_tick'], 1)
        self.assertEqual(group['crossing']['arrived_total'], 1)
        self.assertEqual(group['crossing']['arrivals'][0]['arrival_time'], '3/2')
        self.assertEqual(r2['queue']['actual_seconds'], '3/2')
        self.assert_conservation(r2, 1)

        # 第三拍零激励 CLOSE：正常闭合入锁，到达与完成时刻保持原值。
        beat3 = close_beat(scene, 3, 3, f'{scene}-e3', pulse_pa=0)
        r3 = self.apply(beat3)
        g3 = r3['groups']['A']
        self.assertEqual(g3['leaves']['left']['mm'], 0)
        self.assertEqual(g3['leaves']['right']['mm'], 0)
        self.assertEqual(g3['mechanical']['lock'], 'ENGAGED')
        self.assertEqual(g3['motion']['reasons'], [])
        self.assertEqual(g3['crossing']['arrived_total'], 1)
        self.assertEqual(len(g3['crossing']['arrivals']), 1)
        self.assertEqual(r3['queue']['actual_seconds'], '3/2')
        self.assertEqual(r3['queue']['arrived_total'], 1)
        self.assert_conservation(r3, 1)

        audit = replay.audit(self.db, scene)
        self.assertEqual(audit, dict(ok=True, scene_id=scene, tick=3, events=4))
        audit_cli = self.cli('audit', '--db', self.db, '--scene', scene)
        self.assertTrue(audit_cli['ok'])

    # ---- 重送首拍只取回当时的入洞回执，不重复受理 -------------------------

    def test_resend_first_beat_returns_entry_receipt_without_duplicate_marker(self):
        _, steps, receipts = self.fixture_sequence('crossing-clear')
        first_request = steps[0]
        first_receipt = receipts[0]
        resent = self.apply(deepcopy(first_request))
        self.assertEqual(resent, first_receipt)

        via_cli_file = self.tmp / 'resend-01.json'
        via_cli_file.write_text(json.dumps(first_request), encoding='utf-8')
        cli_receipt = self.cli('step', '--db', self.db, '--file', via_cli_file)
        self.assertEqual(cli_receipt, first_receipt)

        current = store.show(self.db, 'crossing-clear', 1)
        ledger = current['groups']['A']['crossing']
        self.assertEqual(len(ledger['markers']), 1)
        self.assertEqual(ledger['seq'], 1)
        self.assertEqual(ledger['admitted_this_tick'], 1)
        self.assertTrue(replay.audit(self.db, 'crossing-clear')['ok'])

    # ---- A、B 两组按顺序受理，每组同一时刻只容一个标记 -------------------

    def test_ab_groups_admit_in_order_and_both_arrive_at_one_and_half(self):
        groups = {
            'A': dict(left_mm=200, right_mm=200, left_speed=300, right_speed=300,
                      locked=False),
            'B': dict(left_mm=200, right_mm=200, left_speed=300, right_speed=300,
                      locked=False),
        }
        scene = 'crossing-ab'
        self.apply(canonical_seed(scene, people=2, groups=groups), 'seed')
        beat1 = dict(scene_id=scene, event_id=f'{scene}-hold', tick=1,
                     expected_revision=1, stop_mm=0,
                     groups={name: dict(command='HOLD', pulse_pa=0, powered=True,
                                        beam=False, gap=False) for name in 'AB'})
        r1 = self.apply(beat1)
        self.assertEqual(r1['queue']['remaining'], 0)
        self.assertEqual(r1['queue']['in_transit'], 2)
        for name in 'AB':
            ledger = r1['groups'][name]['crossing']
            self.assertEqual(len(ledger['markers']), 1)
            self.assertEqual(ledger['markers'][0]['remaining_seconds'], '1/2')
        self.assert_conservation(r1, 2)

        beat2 = dict(scene_id=scene, event_id=f'{scene}-close', tick=2,
                     expected_revision=2, stop_mm=0,
                     groups={name: dict(command='CLOSE', pulse_pa=0, powered=True,
                                        beam=False, gap=False) for name in 'AB'})
        r2 = self.apply(beat2)
        for name in 'AB':
            group = r2['groups'][name]
            self.assertEqual(group['leaves']['left']['mm'], 0)
            self.assertEqual(group['leaves']['right']['mm'], 0)
            self.assertEqual(group['mechanical']['lock'], 'ENGAGED')
            self.assertEqual(group['crossing']['arrived_total'], 1)
        self.assertEqual(r2['queue']['arrived_total'], 2)
        self.assertEqual(r2['queue']['actual_seconds'], '3/2')
        self.assert_conservation(r2, 2)
        self.assertTrue(replay.audit(self.db, scene)['ok'])

    # ---- 建场开关严格：未开启照旧；独立台不得携带课目开关 -----------------

    def test_course_switch_is_explicit_joint_only(self):
        # 旧联合夹具不带 crossing：组账没有 crossing，走原容量出流。
        seed, *steps = demo.requests('pinch-normal')
        self.apply(seed, 'seed')
        receipt = self.apply(steps[0])
        self.assertIsNone(receipt['groups']['A']['crossing'])
        self.assertNotIn('crossing', receipt)
        with store.connect(self.db, readonly=True) as conn:
            self.assertEqual(conn.execute(
                'SELECT count(*) FROM crossings').fetchone()[0], 0)

        # drive 独立台携带 crossing=true 被拒（WRONG 类输入错误，CLI 状态 2）。
        drive_seed = load((ROOT / 'fixtures' / 'drive-normal' / '00.json').read_text())
        drive_seed.update(scene_id='crossing-forbidden', event_id='bad-crossing-seed',
                          crossing=True)
        forbidden = self.tmp / 'forbidden.json'
        forbidden.write_text(json.dumps(drive_seed), encoding='utf-8')
        outcome = self.cli('seed', '--db', self.db, '--file', forbidden, status=2)
        self.assertIn('CROSSING_JOINT_ONLY', outcome['error'])
        with self.assertRaises(InputError):
            self.apply(deepcopy(drive_seed), 'seed')

        # 开关必须是布尔。
        bad_type = canonical_seed('crossing-bad-type')
        bad_type['crossing'] = 'true'
        with self.assertRaisesRegex(InputError, 'INVALID_FIELD crossing'):
            self.apply(bad_type, 'seed')

    # ---- 模拟器边界单元：恰好 300 通过、非对称速度也收敛到边界 --------------

    def test_simulator_equality_and_asymmetric_caps(self):
        from fractions import Fraction
        actual, segments, occupied_end, min_net = crossing.simulate_closing(
            {'left': 200, 'right': 200}, {'left': 300, 'right': 300},
            Fraction(1, 2), 300, Fraction(0))
        self.assertEqual((actual['left'], actual['right']), (Fraction(0), Fraction(0)))
        self.assertEqual(min_net, Fraction(300))
        self.assertEqual(segments[0]['to_mm'], {'left': Fraction(150),
                                                'right': Fraction(150)})

        # 单侧速度较慢时，事件驱动仍在占用末点把合计压到边界附近且不越界。
        actual, segments, occupied_end, min_net = crossing.simulate_closing(
            {'left': 200, 'right': 200}, {'left': 100, 'right': 300},
            Fraction(1, 2), 300, Fraction(0))
        self.assertGreaterEqual(min_net, Fraction(300))
        for segment in segments:
            if segment['kind'] == 'move' and segment['phase'] == 'occupied':
                width = sum(segment['to_mm'].values())
                self.assertGreaterEqual(width, Fraction(300) - Fraction(10)**-9)


if __name__ == '__main__':
    unittest.main()
