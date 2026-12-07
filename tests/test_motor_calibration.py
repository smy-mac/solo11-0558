"""仓内标准库测试：换电机后的试车单标定、默认推荐、step 装机与联合续办。

覆盖任务中的两条短记录、残缺首拍推荐、100 Pa 装机失锁退回、零激励装机、
原额定 (100,180) 与均衡 (140,140) 两条 OPEN 续办路径，以及回执、历史账、
同事件重送和 audit 对装机的认得。查询走 ``python -m platformlab calibrate``
公开入口（进程内 main 与子进程各一次），装机走普通 ``step``。
"""

import json
import random
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from platformlab import motor_calibration as mc, store
from platformlab.__main__ import main
from platformlab.input import load

ROOT = Path(__file__).resolve().parents[1]
SHEET_DIR = ROOT / 'tests' / 'data' / 'motor-calibration'


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def seed_request(scene, *, people=5, left_speed=100, right_speed=180,
                 left_mm=0, right_mm=0, locked=True):
    return dict(scene_id=scene, event_id='seed-0', tick=0, expected_revision=0,
                mode='joint', people=people,
                groups={'A': dict(left_mm=left_mm, right_mm=right_mm,
                                  left_speed=left_speed, right_speed=right_speed,
                                  locked=locked)})


def install_step(scene, revision, tick, event_id, pair, sheet, *,
                 pulse_pa=0, command='HOLD'):
    return dict(scene_id=scene, event_id=event_id, expected_revision=revision,
                tick=tick, stop_mm=0,
                groups={'A': dict(command=command, pulse_pa=pulse_pa, powered=True,
                                  beam=False, gap=False)},
                motor_install=dict(group='A', left_speed=pair[0], right_speed=pair[1],
                                   sheet=sheet))


def open_step(scene, revision, tick, event_id):
    return dict(scene_id=scene, event_id=event_id, expected_revision=revision,
                tick=tick, stop_mm=0,
                groups={'A': dict(command='OPEN', pulse_pa=0, powered=True,
                                  beam=False, gap=False)})


class MotorCalibrationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix='motor-cal-test-')
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def cli(self, *args, status=0):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:  # argparse usage errors
                result = error.code
        self.assertEqual(result, status, output.getvalue() + errors.getvalue())
        return load(output.getvalue())

    def subprocess_cli(self, *args, status=0):
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'platformlab', *map(str, args)],
            cwd=ROOT, capture_output=True, text=True, timeout=240)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return load(proc.stdout)

    def assert_scene_at_seed(self, db, scene):
        head = store.show(db, scene)
        self.assertEqual((head['tick'], head['revision_after']), (0, 1))
        with store.connect(db, readonly=True) as conn:
            row = conn.execute('SELECT revision, tick FROM scenes WHERE id=?', (scene,)).fetchone()
            self.assertEqual(tuple(row), (1, 0))
            self.assertEqual(conn.execute(
                'SELECT COUNT(*) FROM events WHERE scene=?', (scene,)).fetchone()[0], 1)


class CalibrationQueryTests(MotorCalibrationTestCase):
    def test_two_short_records_and_recovered_first_beat(self):
        contradictory = mc.load_sheet(SHEET_DIR / 'record-open-contradictory.json')
        beam_lost = mc.load_sheet(SHEET_DIR / 'record-close-beam-lost.json')
        beam_clear = mc.load_sheet(SHEET_DIR / 'record-close-beam-clear.json')
        partial = mc.load_sheet(SHEET_DIR / 'record-open-first-beat.json')

        # 第一份完整单：280 且无 SYNC 把首拍压到 l+r=280、|l-r|<=80；
        # 同样条件再走一拍不触顶，总和只能是 560，与报 500 矛盾 -> 无解。
        result = mc.calibrate(contradictory)
        self.assertEqual(result['pair_count'], 0)
        self.assertIsNone(result['recommended'])
        self.assertFalse(mc.pair_qualified(contradictory, 140, 140))
        cli_result = self.cli('calibrate', '--file', SHEET_DIR / 'record-open-contradictory.json')
        self.assertEqual(cli_result['pair_count'], 0)
        self.assertIsNone(cli_result['recommended'])
        fresh = self.subprocess_cli('motor-calibrate',
                                    '--file', SHEET_DIR / 'record-open-contradictory.json')
        self.assertEqual(fresh['pair_count'], 0)

        # 第二份：首拍光束缺测，(100,100) 取“遮挡”分支反弹到 (200,200)，
        # 次拍关到 (100,100)，总开度 200 -> 合格。
        verdict = mc.evaluate_pair(beam_lost, 100, 100, want_trace=True)
        self.assertTrue(verdict['qualified'])
        self.assertEqual(verdict['beam_choice'], {0: True})
        first, second = verdict['trace']
        self.assertTrue(first['beam'])
        self.assertEqual(first['actual_mm'], {'left': 200, 'right': 200})
        self.assertIn('PINCH', first['reasons'])
        self.assertEqual(second['actual_mm'], {'left': 100, 'right': 100})
        self.assertEqual(second['total_mm'], 200)
        counted = mc.calibrate(beam_lost)
        self.assertEqual(counted['pair_count'], 199)
        self.assertEqual(set(mc.enumerate_pairs(beam_lost)),
                         {(left, 200 - left) for left in range(1, 200)})
        pair_cli = self.cli('calibrate', '--file', SHEET_DIR / 'record-close-beam-lost.json',
                            '--left', 100, '--right', 100)
        self.assertTrue(pair_cli['qualified'])
        self.assertEqual(pair_cli['beam_assignment'], {'1': True})
        pair_fresh = self.subprocess_cli('calibrate',
                                        '--file', SHEET_DIR / 'record-close-beam-lost.json',
                                        '--left', 100, '--right', 100)
        self.assertTrue(pair_fresh['qualified'])
        # 独立模块入口 python -m platformlab.motor_calibration 同样可用。
        standalone = subprocess.run(
            [sys.executable, '-B', '-m', 'platformlab.motor_calibration',
             '--file', str(SHEET_DIR / 'record-close-beam-lost.json'),
             '--left', '100', '--right', '100'],
            cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(standalone.returncode, 0, standalone.stderr)
        self.assertTrue(load(standalone.stdout)['qualified'])

        # 把首拍光束补记为无遮挡后，(100,100) 首拍直接关到 (0,0) 并入锁，
        # 次拍仍为 0，达不到 200 -> 排除；整张单也无任何对可解释。
        self.assertFalse(mc.pair_qualified(beam_clear, 100, 100))
        self.assertEqual(mc.calibrate(beam_clear)['pair_count'], 0)
        cleared_cli = self.cli('calibrate', '--file', SHEET_DIR / 'record-close-beam-clear.json',
                               '--left', 100, '--right', 100)
        self.assertFalse(cleared_cli['qualified'])

        # 只找回第一份单的首拍：81 对；(100,180) 与 (140,140) 都符合仅存读数。
        partial_result = mc.calibrate(partial)
        self.assertEqual(partial_result['pair_count'], 81)
        self.assertTrue(mc.pair_qualified(partial, 100, 180))
        self.assertTrue(mc.pair_qualified(partial, 180, 100))  # 差恰为 80 不锁 SYNC
        self.assertTrue(mc.pair_qualified(partial, 140, 140))
        self.assertFalse(mc.pair_qualified(partial, 100, 100))
        recommended = partial_result['recommended']
        self.assertEqual((recommended['left'], recommended['right']), (100, 180))
        self.assertEqual(recommended['basis'], mc.BASIS_ORIGINAL_RATING)
        partial_cli = self.cli('calibrate', '--file', SHEET_DIR / 'record-open-first-beat.json',
                               '--list')
        self.assertEqual(partial_cli['pair_count'], 81)
        self.assertIn([100, 180], partial_cli['pairs'])
        self.assertIn([140, 140], partial_cli['pairs'])
        self.assertEqual((partial_cli['recommended']['left'],
                          partial_cli['recommended']['right']), (100, 180))
        # 没有原额定证据时，同一套规则的兜底推荐是左右最均衡的 (140,140)。
        balanced_sheet = mc.parse_sheet({k: v for k, v in partial.items()
                                         if k not in ('original_left_speed',
                                                       'original_right_speed')})
        balanced_rec = mc.recommend(mc.enumerate_pairs(balanced_sheet), balanced_sheet)
        self.assertEqual((balanced_rec['left'], balanced_rec['right']), (140, 140))
        self.assertEqual(balanced_rec['basis'], mc.BASIS_BALANCED)

    def test_sheet_limits_and_pair_argument(self):
        five_missing = dict(
            sheet_id='five-missing-beam', left_mm=0, right_mm=0, locked=True,
            beats=[dict(stop_mm=0, pressure_pa=0, powered=True, command='HOLD',
                        beam=None, gap_clear=True, total_mm=None, sync=None)
                   for _ in range(5)])
        bad_path = self.work / 'five-missing.json'
        write_json(bad_path, five_missing)
        rejected = self.cli('calibrate', '--file', bad_path, status=2)
        self.assertIn('TOO_MANY_MISSING_BEAM', rejected['error'])
        with self.assertRaises(mc.SheetError):
            mc.parse_sheet(five_missing)
        # 只给一侧速度是参数错误。
        self.cli('calibrate', '--file', SHEET_DIR / 'record-open-first-beat.json',
                 '--left', 100, status=2)
        # 越界速度拒绝。
        self.cli('calibrate', '--file', SHEET_DIR / 'record-open-first-beat.json',
                 '--left', 0, '--right', 180, status=2)
        self.cli('calibrate', '--file', SHEET_DIR / 'record-open-first-beat.json',
                 '--left', 601, '--right', 180, status=2)

    def test_fast_enumerator_matches_drive_physics(self):
        # 360k 扫对使用的整数镜像必须与直接驱动 platformlab.drive 的见证轨迹一致。
        random.seed(424207)
        commands = ['HOLD', 'OPEN', 'CLOSE', 'RELEASE', 'MANUAL_OPEN',
                    'MANUAL_CLOSE', 'VERIFY']
        for trial in range(12):
            count = random.randint(1, 8)
            missing = random.sample(range(count), min(2, count))
            raw = dict(sheet_id=f'parity-{trial}',
                       left_mm=random.randint(0, 600), right_mm=random.randint(0, 600),
                       locked=random.choice([True, False]), beats=[])
            for index in range(count):
                raw['beats'].append(dict(
                    stop_mm=random.choice([0, 0, -50, 50, -51, 51, -200]),
                    pressure_pa=random.choice([0, 0, 80, 81, 100, 200, -100]),
                    powered=random.choice([True, True, False]),
                    command=random.choice(commands),
                    beam=None if index in missing else random.choice([True, False]),
                    gap_clear=random.choice([True, True, False]),
                    total_mm=random.choice([None, None, 0, 100, 280, 500]),
                    sync=random.choice([None, None, True, False])))
            sheet = mc.parse_sheet(raw)
            for _ in range(3):
                left, right = random.randint(1, 600), random.randint(1, 600)
                fast = mc.fast_pair_feasible(sheet, left, right)
                authoritative = mc.evaluate_pair(sheet, left, right)['qualified']
                self.assertEqual(fast, authoritative,
                                 msg=f'parity mismatch trial={trial} pair={left},{right}')


class MotorInstallPathTests(MotorCalibrationTestCase):
    def run_install_path(self, scene, pair):
        """100 Pa 失锁退回 -> 零激励装机 -> 重送/冲突 -> 关库重开两拍 OPEN。"""
        db = self.work / f'{scene}.db'
        store.init(db)
        sheet = mc.load_sheet(SHEET_DIR / 'record-open-first-beat.json')

        seed_path = self.work / f'{scene}-seed.json'
        write_json(seed_path, seed_request(scene))
        seed_receipt = self.cli('seed', '--db', db, '--file', seed_path)
        self.assertEqual(seed_receipt['revision_after'], 1)

        # 先拿 100 Pa 激励报装机 HOLD：载荷 50 N 使已入锁锁钩失效，整拍退回。
        fail_path = self.work / f'{scene}-install-100.json'
        write_json(fail_path, install_step(scene, 1, 1, 'install-pressure-100',
                                           (100, 180), sheet, pulse_pa=100))
        rejected = self.cli('step', '--db', db, '--file', fail_path, status=2)
        self.assertFalse(rejected['ok'])
        self.assertEqual(rejected['code'], 'INSTALL_END_CONDITIONS_FAILED')
        self.assertIn('LOCK_HOLD_LOST', rejected['reasons'])
        self.assertIn('LOCK_FAULT', rejected['detail'])
        self.assertIn('OVERLOAD', rejected['detail'])
        self.assert_scene_at_seed(db, scene)
        seed_state = store.show(db, scene, 0)
        self.assertEqual(seed_state['queue']['remaining'], 5)
        self.assertEqual(seed_state['groups']['A']['mechanical']['lock'], 'ENGAGED')
        self.assertEqual(seed_state['groups']['A']['mechanical']['isolation'], [])

        # 沿用原修订（expected_revision 仍为 1）改报零激励，选中速度对装机。
        ok_path = self.work / f'{scene}-install-ok.json'
        write_json(ok_path, install_step(scene, 1, 1, 'install-ok', pair, sheet, pulse_pa=0))
        receipt = self.cli('step', '--db', db, '--file', ok_path)
        self.assertEqual(receipt['tick'], 1)
        self.assertEqual(receipt['revision_after'], 2)
        group = receipt['groups']['A']
        self.assertEqual(group['leaves']['left']['rated_mm_s'], pair[0])
        self.assertEqual(group['leaves']['right']['rated_mm_s'], pair[1])
        self.assertEqual(group['mechanical']['lock'], 'ENGAGED')
        self.assertEqual(group['mechanical']['phase'], 'AUTO')
        self.assertEqual(group['mechanical']['powered'], True)
        self.assertEqual(group['mechanical']['isolation'], [])
        attestation = receipt['motor_install']
        self.assertEqual(attestation['kind'], 'MOTOR_INSTALL')
        self.assertEqual(attestation['group'], 'A')
        self.assertEqual((attestation['left_speed'], attestation['right_speed']), pair)
        self.assertEqual(attestation['sheet_id'], 'record-open-first-beat-recovered')
        self.assertEqual(attestation['sheet_digest'], mc.sheet_digest(sheet))
        self.assertTrue(attestation['qualified'])
        self.assertEqual(attestation['qualified_pair_count'], 81)
        self.assertEqual(attestation['policy'], mc.POLICY_ORIGINAL_FIRST)
        self.assertEqual((attestation['recommended']['left'],
                          attestation['recommended']['right']), (100, 180))

        # 同事件同报文重送 -> 原回执；同事件异报文 -> EVENT_CONFLICT。
        self.assertEqual(self.cli('step', '--db', db, '--file', ok_path), receipt)
        conflict_path = self.work / f'{scene}-install-conflict.json'
        write_json(conflict_path, install_step(scene, 1, 1, 'install-ok', pair, sheet,
                                                pulse_pa=1))
        conflict = self.cli('step', '--db', db, '--file', conflict_path, status=3)
        self.assertIn('EVENT_CONFLICT', conflict['error'])

        # 关库重开：两个全新子进程各自打开同一数据库，连续两拍 OPEN。
        open1_path = self.work / f'{scene}-open-1.json'
        open2_path = self.work / f'{scene}-open-2.json'
        write_json(open1_path, open_step(scene, 2, 2, 'open-1'))
        write_json(open2_path, open_step(scene, 3, 3, 'open-2'))
        open1 = self.subprocess_cli('step', '--db', db, '--file', open1_path)
        open2 = self.subprocess_cli('step', '--db', db, '--file', open2_path)

        # 历史查询与 audit 从公开入口认得这次装机。
        history = self.subprocess_cli('show', '--db', db, '--scene', scene, '--tick', '1')
        self.assertEqual(history['motor_install']['left_speed'], pair[0])
        self.assertEqual(history['motor_install']['right_speed'], pair[1])
        audit = self.subprocess_cli('audit', '--db', db, '--scene', scene)
        self.assertTrue(audit['ok'], audit)
        self.assertEqual(audit['events'], 4)
        audit_in_proc = self.cli('audit', '--db', db, '--scene', scene)
        self.assertTrue(audit_in_proc['ok'])

        # 账本可回查采用的试车单原文与速度对。
        with store.connect(db, readonly=True) as conn:
            row = conn.execute(
                'SELECT request, receipt FROM events WHERE scene=? AND tick=1',
                (scene,)).fetchone()
            stored_request = load(row['request'])
            self.assertEqual(stored_request['motor_install']['left_speed'], pair[0])
            self.assertEqual(stored_request['motor_install']['right_speed'], pair[1])
            self.assertEqual(stored_request['motor_install']['sheet']
                             ['beats'][0]['total_mm'], 280)
            stored_receipt = load(row['receipt'])
            self.assertEqual(stored_receipt['motor_install']['sheet_digest'],
                             mc.sheet_digest(sheet))
        return dict(db=db, receipt=receipt, open1=open1, open2=open2, audit=audit)

    def test_original_ratings_path_100_180_latches_sync_and_keeps_four(self):
        out = self.run_install_path('motor-path-original', (100, 180))
        first = out['open1']['groups']['A']
        second = out['open2']['groups']['A']
        # 第一拍 OPEN：(100,180)，差恰 80 不锁 SYNC；总宽 280 -> 容量 1，过一人。
        self.assertEqual(first['leaves']['left']['mm'], 100)
        self.assertEqual(first['leaves']['right']['mm'], 180)
        self.assertEqual(first['motion']['actual_delta_mm'], {'left': 100, 'right': 180})
        self.assertEqual(first['mechanical']['isolation'], [])
        self.assertEqual(first['passage']['candidate_width_mm'], 280)
        self.assertEqual(first['passage']['width_mm'], 280)
        self.assertEqual(first['passage']['capacity'], 1)
        self.assertEqual(first['passage']['passed'], 1)
        self.assertEqual(out['open1']['queue']['remaining'], 4)
        self.assertEqual(out['open1']['queue']['departed'], 1)
        # 第二拍 OPEN：到 (200,360)，差 160 锁存 SYNC，通行归零，仍剩四人。
        self.assertEqual(second['leaves']['left']['mm'], 200)
        self.assertEqual(second['leaves']['right']['mm'], 360)
        self.assertEqual(second['motion']['skew_mm'], 160)
        self.assertEqual(second['mechanical']['isolation'], ['SYNC'])
        self.assertIn('SYNC_LATCHED', second['motion']['reasons'])
        self.assertEqual(second['passage']['width_mm'], 0)
        self.assertEqual(second['passage']['capacity'], 0)
        self.assertIn('ISOLATED', second['passage']['reasons'])
        self.assertEqual(second['passage']['passed'], 0)
        self.assertEqual(out['open2']['queue']['remaining'], 4)
        self.assertEqual(out['open2']['queue']['departed'], 1)
        self.assertEqual(out['open2']['queue']['actual_seconds'], None)

    def test_balanced_pair_explicit_selection_passes_two_more_and_leaves_two(self):
        out = self.run_install_path('motor-path-balanced', (140, 140))
        attestation = out['receipt']['motor_install']
        # 默认推荐仍是原额定 (100,180)；教员显式选装了另一对合格的均衡速度。
        self.assertEqual((attestation['left_speed'], attestation['right_speed']), (140, 140))
        self.assertEqual((attestation['recommended']['left'],
                          attestation['recommended']['right']), (100, 180))
        first = out['open1']['groups']['A']
        second = out['open2']['groups']['A']
        # 第一拍 (140,140)：总宽同样 280，过一人，剩四人。
        self.assertEqual(first['leaves']['left']['mm'], 140)
        self.assertEqual(first['leaves']['right']['mm'], 140)
        self.assertEqual(first['passage']['capacity'], 1)
        self.assertEqual(first['passage']['passed'], 1)
        self.assertEqual(out['open1']['queue']['remaining'], 4)
        # 第二拍 (280,280)：无隔离，宽 560 容量 2，再过两人，剩两人。
        self.assertEqual(second['leaves']['left']['mm'], 280)
        self.assertEqual(second['leaves']['right']['mm'], 280)
        self.assertEqual(second['motion']['skew_mm'], 0)
        self.assertEqual(second['mechanical']['isolation'], [])
        self.assertEqual(second['passage']['width_mm'], 560)
        self.assertEqual(second['passage']['capacity'], 2)
        self.assertEqual(second['passage']['passed'], 2)
        self.assertEqual(out['open2']['queue']['remaining'], 2)
        self.assertEqual(out['open2']['queue']['departed'], 3)
        # 候队尚未清空（还剩两人），实际用时仍为 null。
        self.assertIsNone(out['open2']['queue']['actual_seconds'])


class MotorInstallGateTests(MotorCalibrationTestCase):
    def seed_scene(self, db, scene, **seed_kwargs):
        path = self.work / f'{scene}-seed.json'
        write_json(path, seed_request(scene, **seed_kwargs))
        self.assertEqual(self.cli('seed', '--db', db, '--file', path)['revision_after'], 1)
        return path

    def install_file(self, scene, event_id, pair, sheet, **kwargs):
        path = self.work / f'{scene}-{event_id}.json'
        write_json(path, install_step(scene, 1, 1, event_id, pair, sheet, **kwargs))
        return path

    def test_each_failed_condition_rolls_back_the_whole_beat(self):
        db = self.work / 'gates.db'
        store.init(db)
        partial = mc.load_sheet(SHEET_DIR / 'record-open-first-beat.json')
        contradictory = mc.load_sheet(SHEET_DIR / 'record-open-contradictory.json')

        # 试车单核对不通过：选中的对不在可装集合。
        scene = 'motor-gate-pair'
        self.seed_scene(db, scene)
        path = self.install_file(scene, 'bad-pair', (140, 140), contradictory)
        rejected = self.cli('step', '--db', db, '--file', path, status=2)
        self.assertEqual(rejected['code'], 'CALIBRATION_PAIR_NOT_QUALIFIED')
        self.assert_scene_at_seed(db, scene)

        # 实际装机条件：目标组当拍不是 HOLD。
        scene = 'motor-gate-hold'
        self.seed_scene(db, scene)
        path = self.install_file(scene, 'bad-command', (100, 180), partial, command='OPEN')
        rejected = self.cli('step', '--db', db, '--file', path, status=2)
        self.assertEqual(rejected['code'], 'INSTALL_HOLD_REQUIRED')
        self.assert_scene_at_seed(db, scene)

        # 拍始条件不满足：种子就未入锁且两扇各开 100 mm。
        scene = 'motor-gate-start'
        self.seed_scene(db, scene, left_mm=100, right_mm=100, locked=False)
        path = self.install_file(scene, 'bad-start', (100, 180), partial)
        rejected = self.cli('step', '--db', db, '--file', path, status=2)
        self.assertEqual(rejected['code'], 'INSTALL_START_CONDITIONS_FAILED')
        self.assertIn('LOCK_FREE', rejected['detail'])
        self.assertIn('LEAVES_OPEN', rejected['detail'])
        state = store.show(db, scene, 0)
        self.assertEqual(state['groups']['A']['mechanical']['lock'], 'FREE')
        self.assertEqual(state['groups']['A']['leaves']['left']['mm'], 100)

        # 附件本身格式非法（速度越界）：参数错误，同样不落任何拍。
        scene = 'motor-gate-malformed'
        self.seed_scene(db, scene)
        path = self.install_file(scene, 'bad-speed', (601, 180), partial)
        rejected = self.cli('step', '--db', db, '--file', path, status=2)
        self.assertIn('INVALID_FIELD', rejected['error'])
        self.assert_scene_at_seed(db, scene)

        # 普通 step 报文（不带装机块）照旧办理。
        scene = 'motor-plain-step'
        self.seed_scene(db, scene)
        plain = self.work / f'{scene}-open.json'
        write_json(plain, open_step(scene, 1, 1, 'plain-open'))
        receipt = self.cli('step', '--db', db, '--file', plain)
        self.assertEqual(receipt['revision_after'], 2)
        self.assertNotIn('motor_install', receipt)
        self.assertTrue(self.cli('audit', '--db', db, '--scene', scene)['ok'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
