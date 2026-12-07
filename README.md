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

## 锁钩检查时段（`window` / `book`）

撤离演练中，教员要预留一整拍检查 A 门锁钩：该拍 A 门从头到尾闭合入锁，B 门照常放人。班组从当前已提交拍起填一张未来 2–8 拍的操作表，先查时段再订时段。两个入口只接受 `joint` 场景，不推进场景拍号与修订号，窗口数据独立成表，未订票的旧场景流程与审计完全不变。

`window` 请求根字段为 `horizon`（2–8）、`min_evacuated`（0–10000，表末至少比开单时多撤离的人数）、`inspection_ticks`（表内拍号，最早第 2 拍，去重）、`ticks`（长度等于 `horizon`）。每拍含 `stop_mm` 和与场景门组一致的 `groups`，每组字段为 `pulse_pa`、`powered`、`beam`、`gap` 与 `commands`（当拍最多三种可选指令）。查单沿每条走法自己的门位、锁况、隔离、间隙和候队状态试算整张表：同一检查拍只保留表末实过人数最高的一条可报路线，实过人数以实际从候队扣掉的人数为准。检查只做一次，订第 k 拍要求第 k−1 拍结束与第 k 拍结束时 A 门两扇都在零位、入锁且无隔离，第 k 拍 A 门只能报 `HOLD`；B 门不参加锁钩检查。

查单回执的 `arrangements` 列出每个候选拍的最优走法（含 `evacuated`、`remaining`、逐拍 `per_tick_passed`、两门 `route` 与 `bookable`），`options` 是在“检查不晚、实过不少且至少一项更好”意义上的 Pareto 存活项。稳定默认取法为 `earliest`：检查拍最早优先、并列取实过更多；`book` 请求带 `preference:"flow"` 时改取实过最多、并列取更早。班组在 `options` 中能看到另一项安排，并用 `inspection_tick` 显式改选。没有共同满足锁况与人数要求的走法时 `bookable=false`，订票被拒。

`book` 请求字段为可选的 `inspection_tick`（缺省按偏好取默认）与 `preference`（缺省 `earliest`）。订票后普通 `step` 仍可在该拍列出的指令中另选，也可用实测环境样本替代预报，但检查拍保持原订、不可挪期：

- 指令不在当拍清单上退 `WINDOW_COMMAND_NOT_LISTED`；检查拍 A 门非 `HOLD` 退 `WINDOW_HOLD_REQUIRED`，拍末未闭合入锁退 `WINDOW_LOCK_NOT_HELD`。
- 从实际候选拍末继续试算，未报送拍仍用表上样本；余下走法守不住检查区间锁况退 `WINDOW_LOCK_UNREACHABLE`，连同已过人数仍达不到 `min_evacuated` 退 `WINDOW_HEADCOUNT_UNREACHABLE`。
- 所有退回都是整笔退回，不占用实绩拍、不扣候队、原订时段保留；表末拍成功后订票置 `completed`，恢复普通报拍。

窗口入口自身的时序错误包括 `WINDOW_SHEET_NOT_FOUND`、`WINDOW_SHEET_STALE`、`WINDOW_NO_BOOKABLE_PLAN`、`WINDOW_TICK_NOT_AVAILABLE` 与 `WINDOW_ALREADY_BOOKED`。查单与订票均按 `(scene_id, event_id)` 幂等，同键改内容报 `EVENT_CONFLICT`。

```sh
python3 -B -m platformlab window --db "$work/lab.db" --file window.json
python3 -B -m platformlab book   --db "$work/lab.db" --file book.json
```

## JSON 请求

所有字段必填。只允许表中的字段，拒绝重复 JSON 键。整数拒绝小数、指数形式和布尔值。标识符使用 1–64 个 ASCII 字母、数字、下划线或连字符。种子拍 0、预期版本 0，写后版本 1。其后每拍恰为 1 秒，拍号 1–120 且连续递增。每拍门组集合与种子一致，只支持 `A` 或 `A,B`，办理顺序固定为 A、B。

| 入口 | 根字段（公共信封外） | `groups` 中每组字段 |
| --- | --- | --- |
| `seed` | `mode` 为 `joint`、`drive`、`wave` 或 `egress`，`people` 为 0–10000 人 | `left_mm`、`right_mm` 为 0–600 mm，`left_speed`、`right_speed` 为 1–600 mm/s，`locked` 布尔 |
| `step` | `stop_mm` | `pulse_pa`、`powered`、`command`、`beam`、`gap` |
| `wave` | `stop_mm` | `pulse_pa` |
| `drive` | `stop_mm` | `pressure_pa`、`powered`、`command`、`beam`、`gap_clear` |
| `egress` | `stop_mm` | `left_mm`、`right_mm`、`pressure_pa`、`isolated`、`gap` |
| `window` | `horizon` 为 2–8、`min_evacuated` 为 0–10000、`inspection_ticks` 为 2 至 `horizon` 的去重数组、`ticks` 长度等于 `horizon` | `pulse_pa`、`powered`、`beam`、`gap`、`commands`（1–3 个合法指令，去重） |
| `book` | 可选 `inspection_tick`、可选 `preference` 为 `earliest` 或 `flow` | — |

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
