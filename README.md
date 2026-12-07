# 站隙微场

使用合成数据逐秒观察双扇屏蔽门、压波与停车对齐、间隙滞留和撤离队列。需要 Python 3.11+。本实验台仅供离线教学使用。系数、见证与样本均为虚构量，不能用于工程设计、设施操作、救援或标准符合性判断。

## 运行

从仓库根目录执行。每个夹具目录的 `00.json` 是种子，后续文件每拍一份，必须顺序办理。每个目录使用独立场景 ID。下列命令把数据库放在临时目录。

```sh
work=$(mktemp -d)
python3 -B -m platformlab --help
python3 -B -m platformlab init --db "$work/lab.db"
python3 -B -m platformlab seed --db "$work/lab.db" --file fixtures/overload-failure/00.json
for sample in fixtures/overload-failure/0[1-9].json; do
  python3 -B -m platformlab step --db "$work/lab.db" --file "$sample"
done
for bench in wave drive egress; do
  for outcome in normal failure; do
    scene="$bench-$outcome"
    python3 -B -m platformlab seed --db "$work/lab.db" --file "fixtures/$scene/00.json"
    for sample in "fixtures/$scene"/0[1-9].json; do
      python3 -B -m platformlab "$bench" --db "$work/lab.db" --file "$sample"
    done
    python3 -B -m platformlab audit --db "$work/lab.db" --scene "$scene"
  done
done
python3 -B -m platformlab show --db "$work/lab.db" --scene overload-failure --tick 1
python3 -B -m platformlab audit --db "$work/lab.db" --scene overload-failure
python3 -B -m platformlab demo
python3 -B -m unittest discover -s tests -v
```

`show` 省略 `--tick` 时读当前拍。`demo` 在自动清理的临时库办理 13 个场景，输出 JSON Lines。逐拍比较 `fixtures/expected.json` 中的数值和判定，逐案输出审计结果。可把输出重定向到 `"$work/demo.jsonl"`。

## JSON 请求

所有字段必填。只允许表中的字段，拒绝重复 JSON 键。整数拒绝小数、指数形式和布尔值。标识符使用 1–64 个 ASCII 字母、数字、下划线或连字符。种子拍 0、预期版本 0，写后版本 1。其后每拍恰为 1 秒，拍号 1–120 且连续递增。每拍门组集合与种子一致，只支持 `A` 或 `A,B`，办理顺序固定为 A、B。

| 入口 | 根字段（公共信封外） | `groups` 中每组字段 |
| --- | --- | --- |
| `seed` | `mode` 为 `joint`、`drive`、`wave` 或 `egress`，`people` 为 0–10000 人 | `left_mm`、`right_mm` 为 0–600 mm，`left_speed`、`right_speed` 为 1–600 mm/s，`locked` 布尔 |
| `step` | `stop_mm` | `pulse_pa`、`powered`、`command`、`beam`、`gap` |
| `wave` | `stop_mm` | `pulse_pa` |
| `drive` | `stop_mm` | `pressure_pa`、`powered`、`command`、`beam`、`gap_clear` |
| `egress` | `stop_mm` | `left_mm`、`right_mm`、`pressure_pa`、`isolated`、`gap` |

公共信封为 `scene_id`、`event_id`、`expected_revision`、`tick`、`groups`。`groups` 是对象。`stop_mm` 为 −600 至 600 mm，`pulse_pa` 为 −1000 至 1000 Pa，`pressure_pa` 为 −2000 至 2000 Pa。`powered`、`beam`、`gap`、`gap_clear`、`isolated` 均为布尔值，真分别表示有电、光束遮挡、间隙占用、外来间隙确认清空、外来隔离。`command` 取 `HOLD`、`OPEN`、`CLOSE`、`RELEASE`、`MANUAL_OPEN`、`MANUAL_CLOSE` 或 `VERIFY`。`locked=true` 要求两扇初始开度均为零。`drive` 与 `wave` 初始人数须为零。

## 每拍业务顺序

1. 更新压力和对齐。压波状态从零起，每组 `p = p_old/2 + pulse_pa`。外来压差直接计算当拍载荷。两侧各侵占 `|p|/10` mm，锁钩载荷 `|p|/2` N。超过 40 N 为超载。停车偏差绝对值至多 50 mm 时对齐，偏差符号和取值均保留。
2. 检查旧锁的保持并切换供电阶段。初始 `AUTO`、有电，锁为 `ENGAGED` 或 `FREE`。原锁已入锁且当拍超载时转 `FAULT` 并锁存 `OVERLOAD`。刚失电进 `OUT`，复电进 `RECOVERY`，两种切换均清除复锁累计。失电 `OUT` 且载荷合格时，`RELEASE` 使锁脱开并进 `MANUAL`，保留隔离。
3. 办理运动。电动开闭要求有电 `AUTO`、无隔离、锁非 `FAULT`。开门额外要求对齐且载荷合格，并使锁脱开。每扇按 `max(0, 额定速度 − |p|)` mm/s 计算候选位，夹紧到 0–600 mm。获准电动关门在光束被挡且候选位确实缩小时反弹，两扇各从原位开 100 mm 后夹紧。失电 `MANUAL` 且载荷合格才可手动移动，每扇 150 mm/s，手动关门还需光束清空。运动后实际开度差超过 80 mm 时锁存 `SYNC`，保存实际开度。种子开度差超过 80 mm 时也隔离。`HOLD` 无位移。
4. 更新间隙。占用及清空计数各自连续累加至 2，同时清零相反计数。两拍占用进入 `LATCHED`，两拍清空解锁滞留。未锁存但当拍占用是 `SUSPECT`，其余为 `CLEAR`。`drive` 使用显式 `gap_clear` 办理锁钩并保存该原始证据。
5. 办理入锁。获准电动关门且闭合、无反弹、光束和间隙清空、无隔离且载荷合格时正常入锁。复电同拍可 `VERIFY`，要求 `RECOVERY`、闭合、无锁故障、光束和间隙清空、载荷合格。连续两拍合格才入锁、清除隔离、回到 `AUTO`。中间不合格或其他动作清除累计。锁故障须经失电释放恢复。手动移动不入锁。
6. 按当拍条件通行。每组候选宽度为 `max(0, 左开度 + 右开度 − 2×单侧变形 − |停车偏差|)` mm。只有对齐、无隔离、间隙 `CLEAR`、光束清空且锁 `FREE` 才可用。`RECOVERY` 或失电且未进 `MANUAL` 时可用宽为零。撤离台架的外来几何与隔离证据视作有电 `AUTO`、`FREE`、光束清空。每组容量单独用 `floor(可用宽/200 mm)` 得到，再相加。预计时间用拍前队列人数除以总容量向上取整，队列已空时为 0，有人且零容量时为 `null`。A、B 按容量依次出流，队列首次为空的拍号是实际用时，期初无人为 0。

`wave` 只执行压力和停位，`drive` 只执行外来压力、停位、运动与锁钩，`egress` 只执行外来几何与载荷、间隙和撤离。`PULSE_SAMPLE` / `EXTERNAL_PRESSURE` 区分载荷来源，`STOP_SAMPLE` / `EXTERNAL_STOP` 区分停车证据。原始组样本带 `JOINT_SAMPLE`、`WAVE_SAMPLE`、`EXTERNAL_DRIVE` 或 `EXTERNAL_EGRESS` 标签。种子载荷标签为 `SEED`。

回执包含拍号及版本前后值，组内提供位置 `leaves`、有记忆的 `wave`、当拍 `load`、前后状态及运动尝试 `motion`、当前 `mechanical`、`gap`、`witness` 和 `passage`，场景级 `parking` 和 `queue` 给出停车、通行和用时。数值以 JSON 整数或最简 `分子/分母` 字符串输出。不适用的记录为 `null`。

### 阻断与状态原因

| 机器码 | 触发条件 |
| --- | --- |
| `LOCK_HOLD_LOST`、`OVERLOAD` | 已入锁的锁钩在当拍超载。前者记为动作前的失效，后者锁存隔离 |
| `AUTO_REQUIRED`、`OUT_REQUIRED`、`MANUAL_REQUIRED`、`RECOVERY_REQUIRED` | 动作或通行要求的供电阶段未满足 |
| `ISOLATED` | 当前有锁存或外来隔离，阻断适用的电动动作、正常入锁或通行 |
| `LOCK_FAULT`、`LOCK_NOT_FREE` | 锁故障阻断适用的动作或复核，非脱开状态阻断通行 |
| `MISALIGNED` | 停车偏差绝对值超过 50 mm |
| `LOAD_LIMIT` | 该动作、入锁或见证要求载荷至多 40 N |
| `PINCH` | 获准电动关门按光束判定反弹，当拍不可正常入锁 |
| `SYNC_LATCHED`、`SYNC` | 运动造成超过 80 mm 的差值，前者记当拍新增隔离，后者为持久原因 |
| `LEAVES_OPEN` | 至少一扇未归零，不能完成入锁见证 |
| `BEAM_BLOCKED`、`GAP_NOT_CLEAR` | 光束被挡或间隙未清空 |
| `EXTERNAL_ISOLATION` | 独立撤离台架收到外来隔离样本 |

### 账本与退出状态

SQLite 使用外键约束与 `user_version=1`。原始事件、门扇、载荷和停车、锁与运动、见证、间隙、通行、队列、快照以及幂等回执共同提交。按场景和事件键查历史回执，入口和规范 JSON 相同则返回原回执。合法的新事件经版本和拍号校验后提交，机械阻断仍生成新版本。`audit` 在临时库重放原始事件并逐实体比较，报告最早差异的拍号、实体及字段，同时核对守恒、入锁开度和隔离出流。

| 状态 | 含义 |
| --- | --- |
| 0 | 初始化、查询、演示或事件成功，包括同内容重试 |
| 2 | 参数或格式错误、时序非法或模式不匹配，例如 `DUPLICATE_KEY`、`INVALID_FIELDS`、`TICK_SEQUENCE`、`WRONG_MODE` |
| 3 | `EVENT_CONFLICT`、`REVISION_CONFLICT` 或 `SCENE_EXISTS` |
| 4 | SQLite、文件或模式版本错误，例如 `SCHEMA_VERSION` |
| 5 | 审计差异或演示断言失败 |

## 换电机后的左右额定速度标定与装机

更换屏蔽门电机后，试车单只保留了稀疏读数：每拍可报两扇实际开度之和 `total_mm` 和/或拍末是否存在 `SYNC` 隔离 `sync`，二者均可为 `null`（缺测）；光束样本 `beam` 也可为 `null`（丢拍），整张单最多四拍缺光束，缺拍分别按“可能遮挡”和“无遮挡”两种轨迹参与存在性判定。标定生产代码在 `platformlab/motor_calibration.py`，扫描左右额定速度各 1–600 mm/s 的全部整数对（共 360000 对），**整张单只允许同一对速度**，并要求存在一条从起始门位/锁态从头走到尾、满足全部已知读数与光束样本的轨迹。轨迹逐拍调用 `platformlab/drive.py` 的运动与锁钩结算：光束反弹后的实际门位、锁存的 `SYNC`/`OVERLOAD` 隔离和锁态都带进下一拍，缺读数的拍照样推进；不做逐拍拟合拼接，也不用同总开度的另一条轨迹替代续算。

试车单格式（示例见 `tests/data/motor-calibration/`）：

```json
{
  "sheet_id": "record-open-first-beat",
  "left_mm": 0, "right_mm": 0, "locked": true,
  "original_left_speed": 100, "original_right_speed": 180,
  "beats": [
    {"stop_mm": 0, "pressure_pa": 0, "powered": true, "command": "OPEN",
     "beam": false, "gap_clear": true, "total_mm": 280, "sync": false}
  ]
}
```

每个 beat 的六个样本字段必填，取值范围与 `drive` 入口一致；`total_mm` 为 0–1200 整数或 `null`，`sync` 为布尔或 `null`。`original_left_speed`/`original_right_speed` 可整体省略，只用于默认推荐依据。

从本地命令行查标定结果（`calibrate` 另有别名 `motor-calibrate`、`motor_calibration`、`motor-calibration`，也可直接 `python3 -B -m platformlab.motor_calibration`）：

```sh
# 查指定一对是否合格（含可行光束指派与逐拍见证轨迹）
python3 -B -m platformlab calibrate --file tests/data/motor-calibration/record-close-beam-lost.json \
  --left 100 --right 100
# 查合格速度对总数与默认推荐；加 --list 输出全部合格对
python3 -B -m platformlab calibrate --file tests/data/motor-calibration/record-open-first-beat.json --list
```

输出中 `pair_count` 是可装集合大小，`recommended` 在无解时为 `null`。默认推荐依据为**原额定值优先**（`policy=original_first`）：试车单附有原额定对且该对仍可解释全单时，原样推荐它（`basis=original_rating`），优先保留门组此前在用、已被联合运动与撤离台账验证过的左右电机特性；原对不在集合时改选与原额定 L1 偏差最小的合格对（`nearest_original`，平局先比左右均衡再比字典序）；没有原额定证据时以左右差最小的均衡对兜底（`balanced`）。推荐只是默认办理依据，教员可在装机时显式选装集合内任意一对（例如残单 81 对中的 `140,140`）。

两份短记录的核定结论已固化为仓内测试：`record-open-contradictory.json`（首拍总和 280、无 `SYNC`，第二拍报 500）合格对数为 0——首拍约束 `left+right=280` 且 `|left-right|<=80`（恰为 80 不锁 `SYNC`），这些对第二拍不触顶、总和只能是 560；`record-close-beam-lost.json`（首拍光束与总开度缺测，次拍无遮挡且总和 200）中 `(100,100)` 合格，首拍取遮挡分支反弹到 `(200,200)`、次拍关到 `(100,100)`，全单共 199 对（`left+right=200`）；把首拍光束补记为无遮挡的 `record-close-beam-clear.json` 中同一对被排除且全单无解；只保留首拍的 `record-open-first-beat.json` 有 81 对，`(100,180)` 与 `(140,140)` 都合格，默认推荐 `(100,180)`。

### 随普通 step 装机与整拍退回

装机不新增入口：向已经在用的联合场景提交普通 `step` 报文时，在公共信封内附加可选的 `motor_install` 块（其余字段与普通 `step` 完全一致，不带该块的报文照旧办理）：

```json
"motor_install": {
  "group": "A",
  "left_speed": 140,
  "right_speed": 140,
  "sheet": { "……完整试车单对象……" }
}
```

办理时先分别核对两件事：(1) 试车单本身合法且选中的速度对存在贯穿全单的合格轨迹（`CALIBRATION_PAIR_NOT_QUALIFIED`）；(2) 实际装机条件——目标组当拍只报 `HOLD`（`INSTALL_HOLD_REQUIRED`），且该组在拍首（已恢复的台账状态）与拍末（本拍结算后）都处于有电 `AUTO`、闭合入锁（`lock=ENGAGED`、两扇开度为 0）且无任何隔离，否则分别以 `INSTALL_START_CONDITIONS_FAILED`/`INSTALL_END_CONDITIONS_FAILED` 退回。即使速度合格，装机拍的外来/压波载荷仍可能先使锁钩失效（如 `pulse_pa=100` → 压力 100 Pa、载荷 50 N 超载，已入锁锁钩转 `FAULT` 并锁存 `OVERLOAD`，回执原因含 `LOCK_HOLD_LOST`）。

任一条件不成立都在事务内抛 `INSTALL_REJECTED`（CLI 状态码 2，JSON 带 `code`、`detail`、`reasons`）并回滚整拍：场景版本与拍号、原额定速度、实际门位、压力历史、间隙和候队全部保持原样，失败事件不入账；用原 `expected_revision` 改报零激励即可重试。成功时只替换目标组的两项额定速度（`leaves.<side>.rated_mm_s`），其余本场状态原样保留，并在回执与快照中写入 `motor_install` 台账 attestation（试车单 `sheet_id`、内容摘要 `sheet_digest`、采用速度、合格对数与默认推荐）；完整试车单和速度对随 `events.request` 持久化，可经 `show --tick`、SQL 历史账回查。同 `event_id` 同报文重送返回原装机回执，同事件异报文仍为 `EVENT_CONFLICT`，`audit` 在临时库重放含装机的全部事件并逐实体比对。此后联合拍按新速度经同一套 `drive`/`egress` 结算，扣人仍只认实际门位、变形与隔离。

`tests/test_motor_calibration.py` 把残缺试车单判定、两份短记录、默认推荐、100 Pa 装机退回、`(100,180)` 原额定与 `(140,140)` 均衡两条“装机后关库重开两拍 OPEN”的续办路径（第一拍均过 1 人；原额定第二拍到 `(200,360)` 锁存 `SYNC` 仍剩 4 人，均衡第二拍到 `(280,280)` 再过 2 人剩 2 人）以及回执/历史账/重送/audit 全部留成标准库测试，经 `python3 -B -m unittest discover -s tests` 运行。

## 演示数值

完整逐拍比较值在 `fixtures/expected.json`。下表的宽度单位为 mm，容量为人/拍，预计与实际用时为秒。

| 场景 | 经复算的关键结果 |
| --- | --- |
| `overload-normal` | 两拍总宽 800、1600，容量 4、8。首拍预计 2，余 4。第二拍 A 通过 4，B 通过 0，2 秒完成 |
| `overload-failure` | A 首拍 100 Pa、变形 10 mm、载荷 50 N，故障隔离且位置 `(0,0)`。第二拍 50 Pa、25 N，隔离延续。B 三拍宽 400、800、1200，通行 2、4、2，余 6、2、0，3 秒完成。首拍预计 4 秒 |
| `pinch-normal` | 首拍关到 `(0,0)` 入锁，宽与容量均为 0，预计 `null`，余 4 |
| `pinch-failure` | 首拍候选 `(0,0)`，实际 `(300,300)`。间隙为 `SUSPECT`、`LATCHED`、`LATCHED`、`CLEAR`、`CLEAR`。前三拍零通行，第四拍宽 600、通行 3、预计 2、余 1。第五拍宽 1000、实过 1，5 秒完成 |
| `manual-normal` | 第二拍宽 300、容量 1、预计 3、余 2。第三拍手动闭合，第四与第五拍见证计数 1、2，第五拍入锁，仍余 2 |
| `manual-failure` | 首拍 50 N 阻断释放。第二拍 25 N 释放，隔离仍在。第三拍压差归零，候选宽 300、实际宽 0。第五、六拍计数 1、2 并清隔离。第七、八拍宽 400、800，实过 2、1，8 秒完成 |
| `manual-interrupted` | 第四至第七拍复锁计数 1、0、1、2 |
| `wave-normal` / `wave-failure` | ±50 mm 对齐，51 mm 偏位。80 Pa 对应 40 N 合格，100 Pa 对应 50 N 超载。失败序列后两拍压差 −1、−1/2 Pa |
| `drive-normal` / `drive-failure` | 正常首拍两扇各移动 200 mm。200 Pa 使额定 200 mm/s 的关门步幅为零。不等速夹具首拍为 `(200,100)`，差 100 mm 触发隔离 |
| `egress-normal` / `egress-failure` | 两组各宽 350，总宽 700、总容量 2。偏位拍容量归零，恢复后回到 2。占用夹具经过 `SUSPECT` 和 `LATCHED`，连续两拍清空后恢复至宽 350 |

后续边界包括车首波空间传播、分区供电、锁钩循环磨损、双源间隙观测、双向客流、变开口列车编组、机械弹性滞后和下游撤离路线改派。
