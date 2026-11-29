# 本机取证时间线工具（forensic-timeline）

复核多台设备的日志时，本地时间靠得很近的两条记录，实际先后未必与本地顺序一致。
本工具把**日志事件**和**对时校准**全部版本化，支持：

- 比较两条事件的**真实时间差最紧上下界**，并给出明确结论分类；
- 查明当时使用的是**哪一版对时证据**，每条界都附"仅凭哪些校准即可推出"的证书；
- 一次提交原子地添加事件、添加/替换/撤回校准；矛盾或无效输入**整批不写入**；
- 文件锁保证并发提交可按串行顺序解释；成功提交的版本不可变、重开仍可查；
- 单次查询或整份批量导出可 pin 住旧版；导出包自含数据，**离开原库也能离线重算**；
- 在案卷里登记**事件链假设**，判定它在某版对时证据下必然成立 / 可能成立 / 不成立，
  导出包可连同假设的结论与见证一起离线复核。

仅依赖 Python 3.11 标准库，无第三方依赖。

## 1. 数据模型（时间与偏移一律整数毫秒）

- **事件 Event**：`id`（唯一编号）、`device`（设备）、`local_ms`（本地时间）。
- **校准 Calibration**：`id`、`device_a`（前一台）、`device_b`（后一台）、
  `low_ms` / `high_ms`，表示闭区间
  `offset(device_b) - offset(device_a) ∈ [low_ms, high_ms]`。
- 每台设备在整个案卷中只有一个固定偏移：
  **真实时间 = 本地时间 + 设备偏移**。

## 2. 推理原理：差分约束

把每台设备的偏移 `o(d)` 看成变量。校准
`low ≤ o(b) − o(a) ≤ high` 等价于两条差分不等式：

```
o(b) − o(a) ≤ high      图边 a → b，权 high
o(a) − o(b) ≤ −low      图边 b → a，权 −low
```

- 任意路径 `a → b` 的权和是 `o(b) − o(a)` 的一个上界，**最短路径即最紧上界**；
  反向最短路径取负得到最紧下界。
- 图中出现**负环**即约束无法同时满足；负环经过的边所对应的校准编号，
  就是一组不能同时成立的证据，随 `ConflictError` 一并返回。
- 对两条事件 `e1`、`e2`：
  `t2 − t1 = (local2 − local1) + (o(d2) − o(d1))`，对偏移差的界整体平移本地时间差即可。
- **同一设备**的两条事件偏移互相抵消，没有任何校准也能精确比较。

### 结论分类（`status`）

| status | 含义 | 判定 |
|---|---|---|
| `before` | 第一条肯定更早 | 差值上界 < 0 |
| `after` | 第一条肯定更晚 | 差值下界 > 0 |
| `same` | 必定同刻 | 差值恒为 0（上下界都是 0） |
| `bounded_undetermined` | 有界却无法确定先后 | 闭区间跨过 0 |
| `unbounded_cross_device` | 跨设备且无法定界 | 至少一侧无可达约束，单独标明 |

每个有界结果都带 `lower_calibration_ids` / `upper_calibration_ids`：
仅凭列出的校准（最短/最长约束路径）就能推出同样的界。

### 事件链假设（Hypothesis）

单独比较两条记录还不够时，可以把整条事件链记成一条**假设**：

- `name`：假设名称，非空，且在全案中不得重名；
- `groups`：按顺序给出**至少两组**事件编号，每组至少一条；一条链从每组各选一条；
- `intervals`：相邻两组之间各给一个闭区间 `[low_ms, high_ms]`，端点为**非负整数毫秒**，
  `low_ms <= high_ms`；组数比区间数多一。

一条链从每组选一条记录（**同一编号在整条链中只用一次**），沿用案卷的整数毫秒与
每台设备的固定偏移；后一条记录的真实时间减前一条，必须落入对应区间。

### 假设结论（`status`）

对**该版校准允许的每一组偏移**逐一判断“是否存在一条链”：

| status | 含义 | 判定 |
|---|---|---|
| `necessarily_holds` | 必然成立 | 每一组允许的偏移都找得到一条链 |
| `possibly_holds` | 可能成立 | 只有部分偏移找得到链 |
| `does_not_hold` | 不成立 | 任何允许的偏移都找不到链 |

不同偏移可以选出不同的链。判定是精确的（不枚举偏移向量）：
每个选择与校准约束联立是线性的，“存在能选出的链”即某个具体选择可行；
“存在选不出链的偏移”即对每个可行选择都至少破坏一条区间，对破坏方式做
可行性剪枝的回溯即可精确判定。

返回结果带两类见证：

- `satisfying_witness`：`{"chain": [...], "offsets": {...}}`，只在实际有成立情况时给出；
- `failing_witness`：`{"offsets": {...}}`，只在实际有不成立情况时给出。

`offsets` 给出该版**每台设备**的一组固定偏移。为给出成立见证，偏移需同时满足校准
和所选链；为给出不成立见证，偏移只需满足校准，并在该偏移下任何选择都被排除。

## 3. 存储与并发语义

案卷目录布局：

```
case_dir/
  HEAD                 当前最新版本号
  lock                 跨进程文件锁（fcntl.flock）
  snapshots/v0.json    每次成功提交一个全量、不可变快照
```

- 提交在文件锁内执行「校验 → 应用 → 可行性检查 → 原子写快照 → 切换 HEAD」。
  任何一步抛错都不落盘，因此**无效输入与校准矛盾都不会留下半批变更**。
- 快照先写临时文件再 `os.replace` 原子改名，并 `fsync`；HEAD 最后切换。
- 并发提交被锁强制串行，效果等价于某个串行顺序；测试用 8 线程 × 5 批验证无丢失写。
- 快照永不修改，任何旧版本都可按版本号直接读取。

## 4. 命令与用法

设 `export PYTHONPATH=/workspace`（或在包所在目录执行）。建议配合
`python3 -E -s` 运行；若要严格隔离可把包先装进 site-packages 后用 `python3 -I`。

### 初始化与提交

```bash
python3 -m forensic_timeline init ./case

# 添加事件（spec 也可用 @文件路径 或 - 从标准输入读 JSON）
python3 -m forensic_timeline commit ./case '{
  "add_events": [
    {"id": "e1", "device": "A", "local_ms": 1000},
    {"id": "e2", "device": "B", "local_ms": 1050}
  ]
}' --note "录入日志"

# 添加校准：o(B)-o(A) ∈ [-100,-60]
python3 -m forensic_timeline commit ./case '{
  "add_calibrations": [
    {"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}
  ]
}'
```

一次提交支持五个键（均可省略、可混用）：

```json
{
  "add_events": [],
  "add_calibrations": [],
  "replace_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}],
  "withdraw_calibrations": ["old-id"],
  "add_hypotheses": [
    {"name": "chain-1", "groups": [["e1", "e3"], ["e2"]], "intervals": [[50, 120]]}
  ]
}
```

事件只增不改；校准编号冲突、引用未知设备、区间倒置、批内重复等一律拒绝（退出码 1）；
约束矛盾返回矛盾校准编号（退出码 2），两种情况 HEAD 都不动。
假设同样只增不改：名称不得为空、不得与已有或本批假设重名，引用的事件必须存在
（**同批 `add_events` 新增的事件可以直接引用**），任何格式不合规都让整批被拒。

### 查询

```bash
# 单对比较，默认用当前最新版，可 --version pin 旧版
python3 -m forensic_timeline compare ./case e1 e2
python3 -m forensic_timeline compare ./case e1 e2 --version 2

# 版本列表与某版完整快照
python3 -m forensic_timeline versions ./case
python3 -m forensic_timeline show ./case --version 2

# 按名称判定一条假设：默认用查询开始时的最新版，--version 可 pin 旧版
python3 -m forensic_timeline hypothesis ./case chain-1
python3 -m forensic_timeline hypothesis ./case chain-1 --version 2
```

`hypothesis` 输出该版的 `status` 与相见证。对同一条假设，在校准更正前后查询会得到
不同结论；显式 pin 旧版则仍按当时的证据判定。

### 批量导出与离线核对

```bash
# 默认 pin 开始时的 HEAD；--version 可指定旧版。后来的校准更正不影响已导出的包。
python3 -m forensic_timeline export ./case '[["e1","e2"],["e1","e3"]]' \
    --version 2 --output ./export.json

# 同时导出该版的假设（--hypothesis 可重复，或用 --hypotheses 传名称数组）
python3 -m forensic_timeline export ./case '[]' --version 2 \
    --hypothesis chain-1 --output ./export.json

# 只读导出包、不访问原库，重算每对事件的时间差界与每条假设的结论，
# 并逐份复核见证是否与包内校准相容、是否确实支持所声称的结论
python3 -m forensic_timeline verify ./export.json
```

导出包内含：导出版本号、时钟模型说明、该版**完整事件、校准与假设快照**、
所比较的事件对、每对的比较结果（含界与证书）；若一并导出假设，还包含
`hypotheses`（名称列表）与 `hypothesis_results`（结论与见证）。带假设的包使用
`forensic-timeline-export/2`，不含假设的包沿用 `forensic-timeline-export/1`。

复核员在任何机器上都能重算核对；结果被篡改会在 `verify` 的 `mismatches`
（事件对）或 `hypothesis_mismatches` / `witness_issues`（假设）中暴露并以退出码 1 报告。
`verify` 只凭包内资料重算：断言结论与包内事件/校准一致，且每份见证都满足包内校准；
见证不唯一，换成另一份同样有效的见证仍应通过。

> 校准更正后，旧版查询（`--version`）与先前导出的旧包（`verify`）仍按**导出/查询当时**
> 的证据与假设定义复核，不受后来 HEAD 影响。没有假设的案卷与导出照原规则处理。

### 端到端演示

```bash
python3 -m forensic_timeline demo ./demo-case
```

演示在进程内造合成日志，依次展示：同设备免校准比较、跨设备无校准无法定界、
初版证据下的结论、矛盾批次被整批拒绝、**校准更正后结论翻转**、
旧版仍可查、导出 pin 旧版并离线重算、重新打开案卷后版本齐全。

## 5. Python API

```python
from forensic_timeline import Store

store = Store("./case")
store.init()
store.commit({"add_events": [{"id": "e1", "device": "A", "local_ms": 1000},
                             {"id": "e2", "device": "B", "local_ms": 1050}]})
store.commit({"add_calibrations": [
    {"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}]})

loaded = store.load_version()          # 或 store.load_version(2) pin 旧版
loaded.compare("e1", "e2")

# 登记假设（可与事件/校准同批提交），再按名称判定
store.commit({"add_hypotheses": [
    {"name": "chain-1", "groups": [["e1"], ["e2"]], "intervals": [[40, 90]]}]})
loaded = store.load_version()
loaded.evaluate_hypothesis("chain-1")  # 或 store.query_hypothesis("chain-1")

from forensic_timeline import Hypothesis, evaluate_hypothesis, build_export, verify_export
h = Hypothesis("chain-1", (("e1",), ("e2",)), ((40, 90)))
evaluate_hypothesis(h, loaded.events, list(loaded.calibrations.values()))

export = build_export(loaded, [("e1", "e2")], ["chain-1"])
verify_export(export)                  # 离线核对（含假设结论与见证），无需原 Store
```

## 6. 测试

全部测试在进程内造合成日志与校准，不依赖外部服务：

```bash
python3 -m unittest discover -s tests -v
```

覆盖：差分约束可行性与负环证据、链式最紧界与证书、四种有界结论与跨设备无界、
同设备免校准、原子提交与半批回滚、替换/撤回、重开持久、8 线程并发串行化、
导出 pin 版本、离线重算与篡改检出；以及假设的登记校验、必然/可能/不成立三态、
不同偏移选不同链、同编号只用一次、旧版查询与旧包复核按当时证据、导出见证复核
（共 57 个用例）。

## 7. 包结构

```
forensic_timeline/
  models.py    事件/校准/假设模型与输入校验、异常类型
  engine.py    差分约束图、Bellman-Ford 可行性/负环、最短路径与证书
  compare.py   事件时间差界与结论分类
  hypothesis.py 事件链假设的判定、见证生成与见证复核
  store.py     不可变快照、文件锁、原子提交、版本读取
  export.py    自含式导出包、离线重算与核对
  demo.py      端到端合成数据演示
  cli.py       命令行入口
```
