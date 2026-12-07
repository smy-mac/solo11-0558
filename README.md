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

## 演练讲义（压差方向盲测）

`handout-issue` / `handout-show` 在已入账的联合（`joint`）场景上办理讲义。讲义公开每拍各门的实际过门人数与经核定的条件，同时掩住指定门组在受保护拍的压差方向。建讲义时登记保护对象、学员可见条件与每门组每拍的激励：激励可给真值 `exact_pa`，也可给一张 2–4 个整数、且包含真值的 `candidate_pa` 候选表；整本讲义至多八处候选表。

每次发布前，台架都把同一份讲义历次已经公开的条件与读数一起算进去，枚举从种子拍走到最后一个已公开拍次的全部合法联合轨迹（沿用 `wave` 的有符号压差折半和 `egress` 的净宽、候队余量规则，接续门扇、锁态、间隙与候队状态）。只有同时存在两条全程符合公开条件与读数、并在受保护拍分别给出严格正、严格负压差的轨迹时才准发；零压不能代替任一方向，逐表各自可解释或只在某拍人数相同都不能拼成可发布轨迹。人数照账实交，人数本身已能定方向时整笔退回，失败申请不留部分记录。

净宽发布策略由请求中的 `width_policy` 决定，结果随提交固定、重复查阅不再重新选择精度：

| 策略 | 含义 |
| --- | --- |
| `auto`（默认，稳定依据） | 按拍次、门组的固定顺序逐张尝试加入账上精确净宽，每加一张都重新核定正负两条轨迹，放得下才发，放不下的暂缓 |
| `withhold` | 本次只发人数，精确净宽一律暂缓 |
| `exact` | 必须在 `widths` 中逐拍点名要求发出的净宽，且只能是账上精确值（支持 `分子/分母` 字符串），核定不过整笔退回 |

后续可按已入账的连续拍次增发（`ticks` 从上一末拍的下一拍起），也可用空 `ticks` 配合 `exact` 补发既有拍次净宽；同一本讲义的公开条件一旦发出即固定，不能撤回已发宽度换取后续读数。讲义输出只含公开条件与准发读数，不含原始报文、波形或内部推演数据。

```sh
python3 -B -m platformlab handout-issue --db "$work/lab.db" --file handout-open.json
python3 -B -m platformlab handout-show  --db "$work/lab.db" --handout drill-a
```

开课请求字段：`handout_id`、`source_scene`、`protect_group`（`A`/`B`）、`protect_tick`、连续的 `ticks`（从 1 起）、按拍登记的 `excitation`、`width_policy`（`exact` 时另带 `widths`）。对已存在的 `handout_id` 再次提交即按增发办理，字段为 `handout_id`、`ticks`、`excitation`、`width_policy`。策略拒绝（方向已可确定）与参数错误均以状态 2 返回。普通联合场景的 `step` 办理与 `audit` 审计不受影响。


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
