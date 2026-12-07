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
# 跨拍通行课目：首拍 HOLD 放入标记，第二拍边界先行关门并在半秒后让行
python3 -B -m platformlab seed --db "$work/lab.db" --file fixtures/crossing-clear/00.json
for sample in fixtures/crossing-clear/0[12].json; do
  python3 -B -m platformlab step --db "$work/lab.db" --file "$sample"
done
python3 -B -m platformlab audit --db "$work/lab.db" --scene crossing-clear
python3 -B -m platformlab demo
python3 -B -m unittest discover -s tests -v
```

`show` 省略 `--tick` 时读当前拍。`demo` 在自动清理的临时库办理 13 个场景，输出 JSON Lines。逐拍比较 `fixtures/expected.json` 中的数值和判定，逐案输出审计结果。可把输出重定向到 `"$work/demo.jsonl"`。

## JSON 请求

所有字段必填。只允许表中的字段，拒绝重复 JSON 键。整数拒绝小数、指数形式和布尔值。标识符使用 1–64 个 ASCII 字母、数字、下划线或连字符。种子拍 0、预期版本 0，写后版本 1。其后每拍恰为 1 秒，拍号 1–120 且连续递增。每拍门组集合与种子一致，只支持 `A` 或 `A,B`，办理顺序固定为 A、B。

| 入口 | 根字段（公共信封外） | `groups` 中每组字段 |
| --- | --- | --- |
| `seed` | `mode` 为 `joint`、`drive`、`wave` 或 `egress`，`people` 为 0–10000 人；可选根字段 `crossing`（布尔，仅 `joint`，`true` 建场时开启跨拍通行课目） | `left_mm`、`right_mm` 为 0–600 mm，`left_speed`、`right_speed` 为 1–600 mm/s，`locked` 布尔 |
| `step` | `stop_mm` | `pulse_pa`、`powered`、`command`、`beam`、`gap` |
| `wave` | `stop_mm` | `pulse_pa` |
| `drive` | `stop_mm` | `pressure_pa`、`powered`、`command`、`beam`、`gap_clear` |
| `egress` | `stop_mm` | `left_mm`、`right_mm`、`pressure_pa`、`isolated`、`gap` |

公共信封为 `scene_id`、`event_id`、`expected_revision`、`tick`、`groups`。`groups` 是对象。除 seed 可选的 `crossing` 外所有字段必填，只允许表中的字段，拒绝重复 JSON 键。`stop_mm` 为 −600 至 600 mm，`pulse_pa` 为 −1000 至 1000 Pa，`pressure_pa` 为 −2000 至 2000 Pa。`powered`、`beam`、`gap`、`gap_clear`、`isolated` 均为布尔值，真分别表示有电、光束遮挡、间隙占用、外来间隙确认清空、外来隔离。`command` 取 `HOLD`、`OPEN`、`CLOSE`、`RELEASE`、`MANUAL_OPEN`、`MANUAL_CLOSE` 或 `VERIFY`。`locked=true` 要求两扇初始开度均为零。`drive` 与 `wave` 初始人数须为零；`crossing:true` 只能用于 `joint` seed，否则报 `CROSSING_JOINT_ONLY`。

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

## 跨拍通行课目（`platformlab/crossing.py`）

在 `joint` 种子报文顶层加 `"crossing": true` 即建场时明确开启；缺省或 `false` 的场景以及 `drive`/`wave`/`egress` 独立台完全照旧办理，仍用 `step` 报拍。课目常量为虚构教学量：一名匿名标记从门洞入口走到另一侧固定 **1.5 秒**（`3/2` 秒，半秒精度），途中任意时刻需要至少 **300 mm** 净宽（恰好 300 mm 可通过），每个门组同一时刻只容一个在途标记。

每拍开头按 A、B 顺序受理候队：仅当该组无在途标记、本拍指令为 `HOLD` 或 `OPEN`、拍初锁已 `FREE`，且从进入时刻起本拍占用区间按当拍固定样本（压力变形、停车偏差、间隙、光束、供电相位与隔离）演算的原通行门禁全部可用时，才放入一人；新进门者立即离开候队，走满 1.5 秒才计入到达。净宽口径与 `egress.passage` 一致：`左开度 + 右开度 − 2×单侧变形 − |停车偏差|`。

选定的可重复关门办法是 **净空边界先行（`BOUNDARY_FIRST_PAUSE`）**：`drive.plan_move` 先按压差、指令与保护状态给出两扇速度上限（获准电动关门为 `max(0, 额定速度 − |p|)` mm/s）与原整拍候选轨迹；课目把这两个速度当作本拍各自上限，门扇按原关门方向运动、可暂停。占用区间内先以速度上限走到净空边界（净宽恰为 300 mm）并暂停让位；标记在拍内半秒点离开后，在剩余半秒内按上限继续关门直到拍末或闭合。压力、停车、间隙与锁见证在一拍内各办理一次，半秒切分只是 `crossing.simulate_closing` 的精确分段演算，不重算任何样本。保护、同步隔离与入锁由 `drive.finalize_motion`/`drive.finish` 按**实际落点**结算，未执行的候选关门不计实绩；回执 `groups.<组>.motion.crossing.segments` 逐段给出 `move`/`hold`、相位（`occupied`/`after_exit`）、起止秒、起止门位、位移与速度，`hold` 段带 `CROSSING_CLEARANCE_BOUNDARY` 原因，可直接看出哪段实际移动、哪段让给通行。

拍末经 `show`/回执可分别查账：候队为 `queue.remaining`（另有 `queue.in_transit`、`queue.arrived_total`、`queue.complete` 摘要在顶层 `crossing.counts`）；各门在途及其尚需时间为 `groups.<组>.crossing.markers[].remaining_seconds`；各门当拍到达为 `crossing.arrived_this_tick`，累计到达为 `crossing.arrived_total` 与 `crossing.arrivals`（含 `arrival_time`）。三类人数恒等：`期初人数 = 候队 + 各门在途 + 累计到达`；最后一人实际到达时刻写入 `queue.actual_seconds`（如 `3/2`），后续拍保持不变。课目账落 `crossings` 表（每拍每组一行），`audit` 在临时库重放原始事件并逐表比较，同时核对三类守恒。

若当拍样本或原门禁已让在途标记即使停门也无法安全完成（典型为 `stop_mm=51` 造成 `MISALIGNED`，停车样本一拍内不可改变），`crossing` 抛 `CROSSING_UNSAFE_ROLLBACK`（`InputError`，CLI 退出状态 2，错误串含机器码与原因），整个拍事务回滚：不写事件与任何账行，场景拍号/版本停在上一已生效拍，上一拍回执与在途剩余时间原样保留；教员修正合成报文后用**同一个 `expected_revision`** 重新报拍即可续办。重送同一 `event_id` 的首拍只经幂等分支取回当时的入洞回执，不会重复受理。

仓内两个可直接办理的课目夹具（均被 `tests/test_platformlab.py` 的 CLI 全夹具扫拍与审计覆盖）：

| 场景 | 办理与复算结果 |
| --- | --- |
| `crossing-clear` | 左右各 200 mm、额定各 300 mm/s、未入锁、仅 1 人候队。首拍零激励 `HOLD`：候队 0、A 在途 1、尚需 `1/2`、到达 0。第二拍零激励 `CLOSE`：先各关 50 mm（1/6 秒）到各 150 mm 守界，暂停至半秒（让位段 1/3 秒），再用剩余半秒各关 150 mm 到 0，拍末 `ENGAGED`；到达 1 人、完成时刻 `3/2`。 |
| `crossing-pressure` | 同一首拍后，第二拍报对齐 `CLOSE` 与 20 Pa 激励（联合压波自零起算得 `p=20`）：单扇上限降为 280 mm/s，两侧变形合计侵占 4 mm，边界为各 152 mm；移动段 6/35 秒各关 48 mm，守界至半秒（暂停 23/70 秒），离开后半秒各走 140 mm，拍末各剩 12 mm、锁仍 `FREE`（运动原因含 `LEAVES_OPEN`）；仍记到达 1、完成 `3/2`。第三拍零激励 `CLOSE`（压波半衰为 10 Pa，不影响已近闭合）正常关到 `(0,0)` 并入锁，累计到达与完成时刻保持 `1`、`3/2`。 |

`tests/test_crossing.py` 用仓内标准库 `unittest` + 可写临时目录，经 `store.apply`/`step` 与 CLI `step`/`show`/`audit` 入口覆盖上述数值、51 mm 退回与原修订续办、首拍重送幂等、A/B 顺序受理与守恒、开关严格性及审计重放。

### 账本与退出状态

SQLite 使用外键约束与 `user_version=1`。原始事件、门扇、载荷和停车、锁与运动、见证、间隙、通行、课目账（`crossings`）、队列、快照以及幂等回执共同提交。按场景和事件键查历史回执，入口和规范 JSON 相同则返回原回执。合法的新事件经版本和拍号校验后提交，机械阻断仍生成新版本；跨拍课目的安全退回（`CROSSING_UNSAFE_ROLLBACK`）发生在提交前，整拍回滚且不增版本。`audit` 在临时库重放原始事件并逐实体比较，报告最早差异的拍号、实体及字段，同时核对守恒（含课目三类人数守恒）、入锁开度和隔离出流。

| 状态 | 含义 |
| --- | --- |
| 0 | 初始化、查询、演示或事件成功，包括同内容重试 |
| 2 | 参数或格式错误、时序非法或模式不匹配，例如 `DUPLICATE_KEY`、`INVALID_FIELDS`、`TICK_SEQUENCE`、`WRONG_MODE` |
| 3 | `EVENT_CONFLICT`、`REVISION_CONFLICT` 或 `SCENE_EXISTS` |
| 4 | SQLite、文件或模式版本错误，例如 `SCHEMA_VERSION` |
| 5 | 审计差异或演示断言失败 |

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
