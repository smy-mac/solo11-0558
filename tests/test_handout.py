from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from platformlab import handout, store
from platformlab.__main__ import main
from platformlab.input import InputError, load


def joint_scene(scene, second_pulse):
    """题目指定的联合场景：只有 A 门、三人候队、门扇各开 105 mm、未入锁。"""
    return [
        {"scene_id": scene, "event_id": "event-0", "tick": 0, "expected_revision": 0,
         "mode": "joint", "people": 3,
         "groups": {"A": {"left_mm": 105, "right_mm": 105, "left_speed": 145,
                          "right_speed": 145, "locked": False}}},
        {"scene_id": scene, "event_id": "event-1", "tick": 1, "expected_revision": 1,
         "stop_mm": 0,
         "groups": {"A": {"command": "HOLD", "pulse_pa": 10, "powered": True,
                          "beam": False, "gap": False}}},
        {"scene_id": scene, "event_id": "event-2", "tick": 2, "expected_revision": 2,
         "stop_mm": 0,
         "groups": {"A": {"command": "HOLD", "pulse_pa": second_pulse, "powered": True,
                          "beam": False, "gap": False}}},
    ]


CANDIDATES_T1 = {"1": {"A": {"candidate_pa": [-42, -10, 10, 42]}}}


class HandoutTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='platformlab-handout-')
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.db = self.dir / 'lab.db'
        self.run_cli('init', '--db', self.db)
        self.scene = self.ingest_joint('joint-handout', 8)

    def write(self, name, payload):
        path = self.dir / name
        path.write_text(__import__('json').dumps(payload))
        return path

    def run_cli(self, *args, status=0):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                result = main(list(map(str, args)))
            except SystemExit as error:
                result = error.code
        text = output.getvalue()
        self.assertEqual(result, status, text + errors.getvalue())
        return load(text) if text else None

    def ingest_joint(self, scene, second_pulse):
        requests = joint_scene(scene, second_pulse)
        files = [self.write(f'{scene}-{i}.json', request) for i, request in enumerate(requests)]
        self.run_cli('seed', '--db', self.db, '--file', files[0])
        for file in files[1:]:
            self.run_cli('step', '--db', self.db, '--file', file)
        return scene

    def open_request(self, handout_id, policy, widths=None):
        request = {"handout_id": handout_id, "source_scene": self.scene,
                   "protect_group": "A", "protect_tick": 1, "ticks": [1],
                   "excitation": CANDIDATES_T1, "width_policy": policy}
        if widths is not None:
            request['widths'] = widths
        return request

    def append_request(self, handout_id, second_pulse, policy, ticks=(2,), widths=None):
        request = {"handout_id": handout_id, "ticks": list(ticks),
                   "excitation": {str(t): {"A": {"exact_pa": second_pulse}} for t in ticks},
                   "width_policy": policy}
        if widths is not None:
            request['widths'] = widths
        return request

    def issue(self, payload, status=0):
        return self.run_cli('handout-issue', '--db', self.db,
                            '--file', self.write('request.json', payload), status=status)

    def show(self, handout_id, status=0):
        return self.run_cli('handout-show', '--db', self.db, '--handout', handout_id,
                            status=status)

    def test_first_issue_people_only_and_auto_width_both_keep_both_signs(self):
        people = self.issue(self.open_request('h-people', 'withhold'))
        self.assertEqual(people['readings']['1']['A']['passed'], 1)
        self.assertIsNone(people['readings']['1']['A']['width_mm'])
        self.assertEqual(people['protection'], {'group': 'A', 'tick': 1})
        self.assertEqual(people['conditions']['1']['groups']['A']['excitation'],
                         {'candidate_pa': [-42, -10, 10, 42]})

        auto = self.issue(self.open_request('h-auto', 'auto'))
        self.assertEqual(auto['readings']['1']['A'], {'passed': 1, 'width_mm': 208})

        explicit = self.issue(self.open_request('h-explicit', 'exact', {'1': 208}))
        self.assertEqual(explicit['readings']['1']['A']['width_mm'], 208)

        # 公开内容与源场景实绩逐项核对。
        truth1 = self.run_cli('show', '--db', self.db, '--scene', self.scene, '--tick', 1)
        for document in (people, auto, explicit):
            self.assertEqual(document['readings']['1']['A']['passed'],
                             truth1['groups']['A']['passage']['passed'])
            self.assertEqual(document['seed_conditions']['people'], 3)
            self.assertEqual(document['seed_conditions']['groups']['A']['left_mm'], 105)
            # 讲义不带原始报文、波形或内部推演数据。
            self.assertNotIn('load', document)
            self.assertNotIn('wave', document)
            self.assertNotIn('sample', document)

        # 内部核定：首张人数版四条候选都解释得通；含 208 mm 后只剩 ±10 两条。
        for handout_id, expected in (('h-people', {-42, -10, 10, 42}),
                                     ('h-auto', {-10, 10}),
                                     ('h-explicit', {-10, 10})):
            surviving = self.surviving_pulses(handout_id)
            self.assertEqual(surviving, expected)
            self.assertTrue({-10, 10} <= surviving)

    def surviving_pulses(self, handout_id):
        document = handout.show(self.db, handout_id)
        with store.connect(self.db, readonly=True) as conn:
            requests = handout._scene_requests(conn, document['source_scene'])
        result = set()
        for pulse in (-42, -10, 10, 42):
            simulated = dict(requests[1])
            simulated['groups'] = {'A': dict(simulated['groups']['A'], pulse_pa=pulse)}
            from platformlab import engine
            state = engine.advance(engine.seed(requests[0]), 'joint', simulated)
            row = state['groups']['A']['passage']
            public = document['readings'][1]['A']
            if row['passed'] != public['passed']:
                continue
            if public['width_mm'] is not None and Fraction(row['width_mm']) != public['width_mm']:
                continue
            result.add(pulse)
        return result

    def test_reopen_then_second_tick_accept_reject_and_no_revocation(self):
        self.issue(self.open_request('h-people', 'withhold'))
        self.issue(self.open_request('h-width', 'exact', {'1': 208}))

        # 关库重开：另起连接继续办理，已固定的公开条件不变。
        before = self.show('h-width')
        self.assertEqual(before['head_tick'], 1)

        accepted = self.issue(self.append_request('h-people', 8, 'exact',
                                                  widths={'2': '1037/5'}))
        self.assertEqual(accepted['head_tick'], 2)
        self.assertEqual(accepted['readings']['2']['A'],
                         {'passed': 1, 'width_mm': '1037/5'})
        truth2 = self.run_cli('show', '--db', self.db, '--scene', self.scene, '--tick', 2)
        self.assertEqual(accepted['readings']['2']['A']['passed'],
                         truth2['groups']['A']['passage']['passed'])
        self.assertEqual(Fraction(accepted['readings']['2']['A']['width_mm']),
                         Fraction(truth2['groups']['A']['passage']['width_mm']))

        # 10 与 −42 Pa 分别接出第二拍 13 与 −13 Pa，两条轨迹仍一正一负。
        joined = self.surviving_two_tick('h-people')
        self.assertEqual({(p1, p2) for p1, p2, _ in joined},
                         {(10, 13), (-42, -13)})

        # 已刊 208 mm 的讲义：第二拍人数加 1037/5 整笔退回（−10 接 3 Pa、1047/5 mm）。
        rejected = self.issue(self.append_request('h-width', 8, 'exact',
                                                  widths={'2': '1037/5'}), status=2)
        self.assertEqual(rejected['error'], 'HANDOUT_DIRECTION_REVEALED')

        # 失败不留部分记录：查到的仍是原首张，不能撤回宽度换第二张。
        unchanged = self.show('h-width')
        self.assertEqual(unchanged['head_tick'], 1)
        self.assertEqual(len(unchanged['issues']), 1)
        self.assertEqual(unchanged['readings']['1']['A']['width_mm'], 208)
        with store.connect(self.db, readonly=True) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM handout_issues WHERE handout_id='h-width'").fetchone()[0], 1)

        # 只申请第二拍实过人数可以发布。
        people_only = self.issue(self.append_request('h-width', 8, 'withhold'))
        self.assertEqual(people_only['readings']['2']['A'], {'passed': 1, 'width_mm': None})

        # 随后单独补发第二拍精确净宽仍须退回。
        again = self.issue({"handout_id": "h-width", "ticks": [], "excitation": {},
                            "width_policy": "exact", "widths": {"2": "1037/5"}}, status=2)
        self.assertEqual(again['error'], 'HANDOUT_DIRECTION_REVEALED')
        self.assertEqual(self.show('h-width')['readings']['2']['A']['width_mm'], None)

        # 用账上并不存在的宽度（1047/5 是 −10→3 Pa 轨迹的值，非本场景实绩）
        # 先按非账上精确值拒绝，绝不进入发布集。
        other = self.issue({"handout_id": "h-width", "ticks": [], "excitation": {},
                            "width_policy": "exact", "widths": {"2": "1047/5"}}, status=2)
        self.assertEqual(other['error'], 'WIDTH_NOT_LEDGER_VALUE')

    def surviving_two_tick(self, handout_id):
        from platformlab import engine
        document = handout.show(self.db, handout_id)
        with store.connect(self.db, readonly=True) as conn:
            requests = handout._scene_requests(conn, document['source_scene'])
        rows = []
        for pulse1 in (-42, -10, 10, 42):
            r1 = dict(requests[1])
            r1['groups'] = {'A': dict(r1['groups']['A'], pulse_pa=pulse1)}
            state1 = engine.advance(engine.seed(requests[0]), 'joint', r1)
            state2 = engine.advance(state1, 'joint', requests[2])
            p1 = state1['groups']['A']['load']['pressure_pa']
            p2 = state2['groups']['A']['load']['pressure_pa']
            ok = True
            for tick, state in ((1, state1), (2, state2)):
                passage = state['groups']['A']['passage']
                public = document['readings'][tick]['A']
                if passage['passed'] != public['passed']:
                    ok = False
                if public['width_mm'] is not None and Fraction(passage['width_mm']) != public['width_mm']:
                    ok = False
            if ok:
                rows.append((p1, p2, state2['groups']['A']['passage']['width_mm']))
        return rows

    def test_high_pressure_scene_keeps_zero_passing_reading(self):
        scene = self.ingest_joint('joint-handout-100', 100)
        first = self.write('open100.json', {"handout_id": "h100", "source_scene": scene,
                                            "protect_group": "A", "protect_tick": 1,
                                            "ticks": [1], "excitation": CANDIDATES_T1,
                                            "width_policy": "exact", "widths": {"1": 208}})
        opened = self.run_cli('handout-issue', '--db', self.db, '--file', first)
        self.assertEqual(opened['readings']['1']['A']['width_mm'], 208)

        # 第二拍公开 100 Pa 后两条轨迹分别为 95、105 Pa，都超 80 Pa，但都实过零人。
        second = self.write('app100.json', {"handout_id": "h100", "ticks": [2],
                                            "excitation": {"2": {"A": {"exact_pa": 100}}},
                                            "width_policy": "withhold"})
        published = self.run_cli('handout-issue', '--db', self.db, '--file', second)
        self.assertEqual(published['readings']['2']['A']['passed'], 0)
        self.assertIsNone(published['readings']['2']['A']['width_mm'])

        # 后拍两轨迹同为正压不构成首拍方向泄露：首拍仍有严格正、严格负两条解释。
        from platformlab import engine
        with store.connect(self.db, readonly=True) as conn:
            requests = handout._scene_requests(conn, scene)
        pressures = []
        for pulse1 in (-10, 10):
            r1 = dict(requests[1])
            r1['groups'] = {'A': dict(r1['groups']['A'], pulse_pa=pulse1)}
            state1 = engine.advance(engine.seed(requests[0]), 'joint', r1)
            state2 = engine.advance(state1, 'joint', requests[2])
            self.assertEqual(state2['groups']['A']['passage']['passed'], 0)
            pressures.append((state1['groups']['A']['load']['pressure_pa'],
                              state2['groups']['A']['load']['pressure_pa']))
        self.assertEqual(pressures, [(-10, 95), (10, 105)])

    def test_repeated_show_is_stable_and_records_are_committed(self):
        self.issue(self.open_request('h-auto', 'auto'))
        first = self.show('h-auto')
        second = self.show('h-auto')
        self.assertEqual(first, second)
        with sqlite3.connect(self.db) as conn:
            rows = list(conn.execute('SELECT document FROM handout_issues'))
        self.assertEqual(len(rows), 1)
        self.assertEqual(load(rows[0][0])['readings'], first['readings'])

    def test_candidate_limits_and_validation(self):
        too_many = self.open_request('h-too-many', 'withhold')
        too_many['excitation'] = {"1": {"A": {"candidate_pa": [-42, -10, 10, 42, 99]}}}
        self.assertEqual(self.issue(too_many, status=2)['error'], 'INVALID_FIELD candidate_pa')

        missing = self.open_request('h-missing', 'withhold')
        missing['excitation'] = {"1": {"A": {"candidate_pa": [-42, -10, 42]}}}
        self.assertEqual(self.issue(missing, status=2)['error'], 'CANDIDATE_TRUTH_MISSING')

        wrong_exact = self.open_request('h-wrong', 'withhold')
        wrong_exact['excitation'] = {"1": {"A": {"exact_pa": 99}}}
        self.assertEqual(self.issue(wrong_exact, status=2)['error'], 'EXACT_PULSE_MISMATCH')

        not_ledger = self.open_request('h-bad-width', 'exact', {'1': 209})
        self.assertEqual(self.issue(not_ledger, status=2)['error'], 'WIDTH_NOT_LEDGER_VALUE')

        gap = {"handout_id": "h-gap", "source_scene": self.scene, "protect_group": "A",
               "protect_tick": 1, "ticks": [2], "excitation": {}, "width_policy": "withhold"}
        self.assertEqual(self.issue(gap, status=2)['error'], 'TICK_SEQUENCE')

        unknown = self.run_cli('handout-show', '--db', self.db, '--handout', 'nope', status=2)
        self.assertEqual(unknown['error'], 'HANDOUT_NOT_FOUND')

        # 全部失败都没有留下任何讲义。
        with sqlite3.connect(self.db) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'")}
            if 'handouts' in tables:
                self.assertEqual(conn.execute('SELECT count(*) FROM handouts').fetchone()[0], 0)
                self.assertEqual(conn.execute('SELECT count(*) FROM handout_issues').fetchone()[0], 0)

    def test_eight_candidate_table_cap_and_fixed_conditions(self):
        # 首拍一张候选表，再连续七拍各一张，达到八张上限；第九张被拒。
        scene = 'joint-long'
        seed = joint_scene(scene, 8)[0]
        self.run_cli('seed', '--db', self.db, '--file', self.write(f'{scene}-0.json', seed))
        for tick in range(1, 10):
            request = {"scene_id": scene, "event_id": f"event-{tick}", "tick": tick,
                       "expected_revision": tick, "stop_mm": 0,
                       "groups": {"A": {"command": "HOLD", "pulse_pa": 0, "powered": True,
                                        "beam": False, "gap": False}}}
            self.run_cli('step', '--db', self.db, '--file',
                         self.write(f'{scene}-{tick}.json', request))
        opener = {"handout_id": "h-long", "source_scene": scene, "protect_group": "A",
                  "protect_tick": 1, "ticks": [1],
                  "excitation": {"1": {"A": {"candidate_pa": [-10, 0, 10, 42]}}},
                  "width_policy": "withhold"}
        self.issue(opener)
        for tick in range(2, 9):
            self.issue({"handout_id": "h-long", "ticks": [tick],
                        "excitation": {str(tick): {"A": {"candidate_pa": [-10, 0, 10, 42]}}},
                        "width_policy": "withhold"})
        ninth = self.issue({"handout_id": "h-long", "ticks": [9],
                            "excitation": {"9": {"A": {"candidate_pa": [-10, 0, 10, 42]}}},
                            "width_policy": "withhold"}, status=2)
        self.assertEqual(ninth['error'], 'CANDIDATE_TABLE_LIMIT')

        # 公开条件固定：追加时不得改写首拍激励。
        tampered = {"handout_id": "h-long", "ticks": [9],
                    "excitation": {"1": {"A": {"exact_pa": 10}},
                                   "9": {"A": {"exact_pa": 0}}},
                    "width_policy": "withhold"}
        self.assertEqual(self.issue(tampered, status=2)['error'], 'INVALID_FIELDS excitation')

    def test_joint_scene_still_audits_through_normal_path(self):
        report = self.run_cli('audit', '--db', self.db, '--scene', self.scene)
        self.assertTrue(report['ok'])
        self.assertEqual(report['events'], 3)
        snapshot = self.run_cli('show', '--db', self.db, '--scene', self.scene)
        self.assertEqual(snapshot['groups']['A']['passage']['width_mm'], '1037/5')


if __name__ == '__main__':
    unittest.main()
