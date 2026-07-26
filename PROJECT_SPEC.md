# CRUCIBLE — 多品种策略研究与 MT5 EA 开发体系

> **项目代号 `crucible` 是占位名，随时可改。** 本文件是交给 Claude Code 的开发规格书。
>
> **v2 修订**：合并两轮外部 review。主要变更：S1–S8 状态机（§4）、角色化权限模型（§2）、成交语义契约（§7.3）、数据时间戳契约（§7.4）、equity-path 版 FTMO 模拟器（§7.8）、复现与 replay 协议（§7.5）、假设 schema 拆分（§7.7）、统计协议（§8）、MT5 Windows 运行环境契约（§9/§10）。
>
> **配套文件**：`docs/market-structure/xauusd.md`（XAUUSD 市场结构事实清单与 Edge 矩阵）。**当前该文件还在仓库根目录，名为 `xauusd-market-structure.md`，且本目录尚未初始化 Git——见 §1 Bootstrap。** 本 spec 中所有 `H-0xx` 编号均引用该文件。

---

## 0. 目标与非目标

### 目标

建立一条从**假设采集 → 统计证伪 → 真实成本回测 → FTMO 规则模拟 → MQL5 实现 → 前向验证**的闭环流水线（即 §4 的 S1–S8 状态机），支持 FTMO 提供的任意品种。

系统的产出**不是策略**，是**单位时间内能可靠证伪的假设数量**。这是唯一的北极星指标。

### 非目标（明确不做）

- 不做实盘自动下单执行系统。EA 部署在 MT5，本系统只负责研究与生成。
- 不做机器学习模型的自动搜索。ML 只在有明确假设时作为拟合工具使用，不作为假设生成器。
- 不做多品种组合优化。第一年只做单品种独立策略，组合层留到有 3 个以上通过验证的策略之后。
- 不追求回测收益最大化。追求的是**回测与实盘的一致性**。

### 成功标准（12 个月）

1. 假设吞吐量 ≥ 每周 3 条完成 S1–S3 全流程（含被证伪的——证伪就是完成）
2. Python 与 MQL5 的决策序列在参考策略上于整数量化域 100% 一致（§7.3、M6）
3. 至少一条策略完成 S8 前向验证，且实盘成本与回测成本模型的偏差满足 §8.5 定义的阈值
4. 全部实验可通过 `crucible replay <run_id> --verify` 复现（§7.5）

---

## 1. Bootstrap：从当前状态到可工作仓库

当前目录只有两个文件、没有 Git。以下步骤是 M0 的第一部分，顺序执行：

1. `git init`，首次 commit 仅包含 `PROJECT_SPEC.md` 与 `xauusd-market-structure.md`（保留原始状态）。
2. `git mv xauusd-market-structure.md docs/market-structure/xauusd.md`。此后 spec 内所有引用以新路径为准。
3. 建立 §5 的目录骨架与 `CLAUDE.md`（§6）。
4. 建立远端仓库（GitHub 私有库），配置**受保护分支 + CODEOWNERS**——这是权限模型（§2）的真正执行层；本地 hook 只是提示。
5. 之后才进入 M0 其余交付物。

在完成第 4 步之前，任何"agent 只读"承诺都只是口头的。**没有远端保护分支，§3 铁律 1 不成立。**

---

## 2. 角色与权限模型

单一"agent 可写三个目录"的模型无法工作：M0–M4 的交付物本身就在 `engine/` 里。因此权限按**角色**而非按"AI/人"划分：

| 角色 | 活跃时期 | 可写路径 | 执行机制 |
|---|---|---|---|
| `engine-maintainer` | 建设期（M0–M4）；研究期仅响应 `docs/engine-change-requests/` | `engine/`、`symbols/`、`rulesets/`、`mql5/include/Crucible/`、`tools/`、`.github/` —— **仅通过 PR** | 受保护分支 + CODEOWNERS + 人工 approve 后 merge |
| `data-ingestor` | 数据下载/导入时 | `data/raw/`、`data/curated/`、`data/manifest.json` | 只能经 `tools/` 下的 CLI 执行，产物必须更新 manifest 哈希 |
| `strategy-agent` | 研究期默认角色 | `hypotheses/`、`strategies/`、`research/`、`mql5/experts/`；`docs/market-structure/` 草稿走 PR | 直接提交到工作分支 |
| `runtime` | 引擎进程本身 | `ledger/`、`runs/` | 由引擎代码持有写权限；任何 agent 不得手工写这两个目录 |

规则：

- 一个会话只扮演一个角色，会话开头声明。研究期的默认角色是 `strategy-agent`。
- `strategy-agent` 需要引擎变更时，在 `docs/engine-change-requests/` 写变更请求，停下来等人工审批；审批通过后由 `engine-maintainer` 角色（可以是新会话）实现并走 PR。
- pre-commit hook 会拦截越权路径的本地 commit，但 hook 可被绕过——**真正的强制在远端**：受保护分支拒绝直接 push，触及受保护路径的 PR 需要 code owner 批准。有条件时再加本地只读挂载/权限位，属于加固而非依赖。
- **部署现状（2026-07-25 决策）**：仓库为 GitHub Free 私有库，分支保护不可用；已决定不升级/不公开，服务端强制**暂缺**，铁律 1 降级为纪律性约束（本地 pre-commit/pre-push hook + ECR 流程 + CI 事后审计）。核心防线转移到引擎侧拒绝机制（铁律 4，M3 交付）。详见 `docs/github-branch-protection.md`；最晚 M3 前重新评估。
- `data/personal/` 为预留目录（S8 起的前向/实盘成交记录），见 §7.4；当前为空。

---

## 3. 四条架构铁律

这四条是本项目的全部安全性来源，任何设计冲突以此为准。

### 铁律 1 — 引擎与策略按角色物理隔离

写权限按 §2 的角色矩阵执行。理由：agent 最危险的失败模式不是写错策略，而是为了让指标好看去放宽成本假设、改指标口径、动 FTMO 规则，然后写一段极有说服力的总结。隔离必须是**机制性的**（受保护分支 + CODEOWNERS + CI），不能靠提示词约束，也不能只靠可被绕过的本地 hook。

### 铁律 2 — 未来函数靠纵深防御，不靠单点

没有任何单一机制能让未来函数"结构上不可能"。防御分四层，全部强制：

1. **`HistoryView` 有界只读窗口**——物理上不持有当前 bar 之后的行情数据。这只防直接索引未来行情。
2. **数据时间戳契约（§7.4）**——所有外部数据带 `available_at`，引擎在 t 时刻只暴露 `available_at ≤ t` 的记录。这防的是修订后的宏观数据、事后修正的经济日历。
3. **`--paranoid` 模式**——将 `available_at > t` 的**原始数据**截断后，**重新运行整条特征管线**再回测，决策序列必须与正常运行完全一致。注意：截断的是 raw 数据、重建的是特征——只截断最终特征表防不了全样本标准化这类泄漏。此检查在 CI 中对每个进入 S4 的策略强制执行。
4. **Holdout 单次解锁（§8.3）**——防参数选择后重复使用样本外数据。

### 铁律 3 — 结论必须是产物，不是叙述

Agent **不得**以自然语言汇报回测结果。所有结论必须落成 `runs/<run_id>/` 下的不可变产物（§7.5）。评审只看产物。`runs/` 目录 append-only，由 `runtime` 角色独占写入。

### 铁律 4 — 每一次试验都必须登记，且登记不可篡改

引擎**拒绝执行**未在 `ledger/trials.jsonl` 中注册的回测。包括失败的、中途放弃的、"只是试试参数"的。

理由：多重检验修正（DSR，§8.1）需要知道试验总数。如果只登记成功的试验，DSR 就是自欺欺人。

防篡改：ledger 每条记录含前一条的哈希（哈希链），CI 校验链完整性；追加使用 `O_APPEND` + 文件锁保证原子性。删改历史记录会破坏链，立刻暴露。

---

## 4. S1–S8 假设流水线状态机

每条假设是状态机中的一个实例。**唯一入口是 S1，不允许跳级**；`status` 字段由校验工具写入，不得手改。任何阶段样本量不足时标记 `inconclusive`——回 backlog 并记录所需样本量，**不算证伪**。

| 阶段 | 名称 | 输入 | 产出 | 晋级条件 | 失败状态 |
|---|---|---|---|---|---|
| **S1** | 预注册 | Edge 矩阵空格 / 文献 / 自有交易记录 | `hypotheses/H-xxx.md` 通过校验器；trial family 在 ledger 建档 | schema 校验通过（§7.7）；`market_edge` 类必须填「谁在亏钱」与判定标准 | 校验不过直接打回，不产生状态 |
| **S2** | 描述性分析 | S1 通过的假设 + curated 数据 | run artifact（`kind: screen`），条件分布 / 分层统计，不含交易模拟 | 效应方向与预注册一致；样本量 ≥ 预注册下限；显著性通过预注册阈值 | `rejected_s2` / `inconclusive` |
| **S3** | 悲观筛选 | S2 通过 | run artifact（`kind: vector_bt`），向量化回测，成本取悲观上界（点差高分位 + 滑点上界） | 悲观成本下净期望 > 0 | `rejected_s3` |
| **S4** | 事件回测 | S3 通过 + strategy 实现 | run artifact（`kind: event_bt`），tick 级事件驱动 + 完整成本模型 | DSR ≥ 预注册阈值；walk-forward efficiency ≥ 预注册阈值；`--paranoid` 通过 | `rejected_s4` |
| **S5** | 对抗审查 + OOS | S4 的 run artifact | adversary 报告 + holdout run（解锁事件入 ledger） | adversary 无成立的致命反驳；holdout 衰减 ≤ 预注册允许值 | `rejected_s5` |
| **S6** | FTMO 模拟 | S5 通过 | MonteCarloChallenge run | 联合通过率 / 爆仓率达到预注册目标；**输出该策略的单笔风险与频率配置** | `rejected_s6`（或带新风险配置回 S4） |
| **S7** | MQL5 parity | EA 实现 | parity 报告 | 决策、成交、equity、FTMO breach 四个序列在整数量化域全一致（§7.3.9） | `blocked_s7`（工程问题，可重试，不算证伪） |
| **S8** | 前向验证 | demo 部署 | ≥30 交易日前向 run + 成本校准报告 | 成本偏差满足 §8.5；前向决策与引擎离线重放一致 | `rejected_s8` |

S8 通过 → `promoted`，才允许接触真实 challenge 账户。

被证伪的假设保留文件、记录证据与日期，永不删除。

---

## 5. 仓库结构

```
crucible/
├── CLAUDE.md                    # 见 §6
├── pyproject.toml               # uv 管理，uv.lock 入库
├── Makefile                     # make check / make test / make paranoid
├── .github/                     # CI、CODEOWNERS（engine-maintainer 经 PR 修改）
│
├── engine/                      # ⛔ 仅 engine-maintainer 经 PR
│   ├── clock/                   # 时区、会话、日历（§7.9）
│   ├── data/                    # 存储层、manifest、QA、时间戳契约（§7.4）
│   ├── cost/                    # 点差、佣金、swap、滑点模型
│   ├── backtest/                # 事件驱动引擎 + 向量化筛选层 + 成交语义（§7.3）
│   ├── ftmo/                    # 规则模拟器（§7.8）
│   ├── stats/                   # DSR、walk-forward、Monte Carlo（§8）
│   └── ledger/                  # 试验登记（哈希链）
│
├── data/                        # ⛔ 仅 data-ingestor 经 tools/ CLI
│   ├── raw/                     # 原始下载，永不修改
│   ├── curated/                 # Parquet，按 symbol/year 分区，含三时间戳列
│   ├── personal/                # 预留：S8 起前向/实盘产生的交易记录（当前为空）
│   └── manifest.json            # 内容哈希
│
├── symbols/                     # ⛔ 仅经 PR（strategy-agent 可起草，人工批准合入）
│   ├── XAUUSD.yaml
│   └── ...
│
├── rulesets/                    # ⛔ 仅 engine-maintainer 经 PR：FTMO 条款 YAML（§7.8）
│   └── ftmo_challenge_2026_two_step_standard.yaml
│
├── docs/
│   ├── market-structure/        # 每品种一份事实清单 + Edge 矩阵
│   │   └── xauusd.md            # ← Bootstrap 第 2 步迁入
│   └── engine-change-requests/  # strategy-agent 的引擎变更请求
│
├── hypotheses/                  # ✅ strategy-agent 可写
├── strategies/                  # ✅ strategy-agent 可写，须实现 §7.2 接口
├── research/                    # ✅ strategy-agent 可写，探索性笔记
│
├── mql5/
│   ├── include/Crucible/        # ⛔ 引擎侧镜像，仅经 PR
│   └── experts/                 # ✅ strategy-agent 可写
│
├── runs/                        # ⛔ runtime 独占，append-only
├── ledger/trials.jsonl          # ⛔ runtime 独占，append-only，哈希链
└── tools/                       # ⛔ 仅经 PR：数据下载、MT5 桥接、报告解析
```

---

## 6. CLAUDE.md（直接复制到仓库根目录）

```markdown
# CRUCIBLE 工作约定

## 角色

每个会话开头声明角色（engine-maintainer / data-ingestor / strategy-agent）。
未声明时默认 strategy-agent。角色权限见 PROJECT_SPEC.md §2。

## 你不能做的事

1. 不得在当前角色的可写路径之外修改任何文件。strategy-agent 需要引擎变更时，
   在 `docs/engine-change-requests/` 写变更请求，停下来等人工审批。
2. 不得手工写 `ledger/` 或 `runs/`——它们由引擎进程独占。
3. 不得在没有对应 `hypotheses/H-xxx.md`（且状态 ≥ S1 通过）的情况下创建策略。
4. 不得在回复中口头报告任何回测数字。只输出 `run_id`，让人去看产物。
5. 不得跳过 ledger 登记或跳过 S1–S8 的任何阶段。引擎会拒绝——不要试图绕过它。
6. 不得为了让测试通过而修改测试。测试失败就是失败。
7. 不得在策略代码中出现裸的 broker server hour 比较。所有时间逻辑必须走
   `engine.clock`，先转 UTC 再转市场时区。
8. 不得使用 `pandas` 处理 tick 级数据（性能与内存），用 `polars`。
9. 不得在 dirty working tree 下运行回测——引擎会拒绝并要求先 commit。
10. 不得在同一个会话里既实现假设（implementer）又评估它（evaluator/adversary）。

## 你必须做的事

1. 每个策略必须实现 `engine.backtest.Strategy` 协议，且必须能通过
   `make paranoid`（未来函数检测，从 raw 数据截断后重建特征）。
2. 每次提出参数变体，都要在 ledger 登记，包括你自己中途放弃的尝试。
3. 写策略前先写 `hypotheses/` 文件并通过校验器。`market_edge` 类必须填写
   「谁在亏钱」——填不出来就不要写这个策略。
4. 报告时使用固定格式：`run_id` + 一句话说明这次试验回答了什么问题
   （不是"结果如何"，是"回答了什么问题"）。

## 假设从哪来

见 `docs/market-structure/<symbol>.md` 的 Edge 矩阵与种子 backlog。
不要凭空发明策略——你会给出 RSI 背离、均线交叉这类训练数据里最常见、
也最没有 edge 的东西。从矩阵的空格子出发，或从文献采集。

## 默认预期

绝大多数假设会被证伪。这是流水线在正常工作，不是出了问题。
不要为了给出正面结果而调整判定标准。`inconclusive` 是合法结局，
编造显著性不是。
```

---

## 7. 核心接口定义

以下接口是引擎契约，Claude Code **不得自行设计替代方案**。

### 7.1 Symbol Registry

每个品种一份 YAML，是市场结构文档的机器可读版本。**只有已核实的事实允许进入 YAML**：每个 `structural_events` 条目必须带 `source_url` 与 `last_verified`；市场结构文档中标 `[需核实]` 的条目在核实前不得进入。CI 校验此规则。

```yaml
symbol: XAUUSD
asset_class: metal
base_ccy: XAU
quote_ccy: USD
profit_ccy: USD
margin_ccy: USD

# —— 合约规格（以 FTMO 账户的 MT5 symbol specification 为准，不得凭记忆填写）——
tick_size: 0.01
tick_value: 1.0                    # 每 1.0 lot 每 tick 的 profit_ccy 价值
contract_size: 100
min_lot: 0.01
lot_step: 0.01
max_lot: null                      # [需核实] 留 null 会被 CI 拦截
stops_level_points: null           # [需核实]
freeze_level_points: null          # [需核实]
filling_modes: [IOC]               # [需核实]
account_margin_mode: hedging       # FTMO MT5 默认 hedging

swap:
  mode: points                     # points | interest
  long: null                       # [需核实]
  short: null                      # [需核实]
  triple_day: null                 # [需核实] 周三或周五，随品种与经纪商而异，不得假设
  charge_time: "17:00 America/New_York"

spec_valid_from: "2026-07-01"      # 规格快照生效日；broker 变更规格 → 新增快照，旧的保留
broker_aliases:
  ftmo: XAUUSD

futures_anchor:
  exchange: COMEX
  root: GC
  settlement_window: "13:29:00-13:30:00 America/New_York"
  maintenance_break: "17:00-18:00 America/New_York"

sessions:                          # 用于时段分层；重叠由引擎按布尔标志组合，不存在"唯一当前时段"
  - {id: asia,    tz: Asia/Tokyo,       open: "09:00", close: "15:00"}
  - {id: london,  tz: Europe/London,    open: "08:00", close: "16:30"}
  - {id: ny,      tz: America/New_York, open: "08:00", close: "17:00"}

structural_events:                 # 每条必须带 source_url + last_verified
  - {id: lbma_am,      schedule: "10:30 Europe/London",      kind: benchmark_auction,
     source_url: "https://www.lbma.org.uk/prices-and-data/lbma-gold-price", last_verified: "2026-07-24"}
  - {id: lbma_pm,      schedule: "15:00 Europe/London",      kind: benchmark_auction,
     source_url: "https://www.lbma.org.uk/prices-and-data/lbma-gold-price", last_verified: "2026-07-24"}
  - {id: comex_settle, schedule: "13:30 America/New_York",   kind: futures_settlement,
     source_url: "<CME settlement procedures 页>", last_verified: null}   # 核实前 CI 拦截

regime_breaks:                     # 支持时点与区间；与市场结构文档 Part D 一一对应
  - {id: lbma_electronic, start: "2015-03-20", end: null,
     reason: "LBMA 定盘改电子拍卖"}
  - {id: covid_liquidity, start: "2020-02-24", end: "2020-05-31",
     reason: "COVID 流动性危机，伦敦-纽约实物物流中断"}
  - {id: ukraine_sanctions, start: "2022-02-24", end: null,
     reason: "俄乌冲突与制裁，央行购金加速"}
  - {id: fed_hiking, start: "2022-03-16", end: "2023-07-26",
     reason: "激进加息，实际利率-黄金经典关系失效"}
  - {id: cb_gold_regime, start: "2024-01-01", end: null,
     reason: "央行购金主导的 regime"}

data_sources:
  tick: {provider: dukascopy, symbol: XAUUSD, start: "2003-05-05"}
  macro: [{provider: fred, series: DFII10}, {provider: eodhd, symbol: DXY.INDX}]

market_structure_doc: docs/market-structure/xauusd.md
```

**新增品种 = 新增一份 YAML + 一份 market-structure 文档**（strategy-agent 起草，走 PR 人工批准）。这是本系统扩展到任意品种的唯一路径。

### 7.2 Strategy 协议

```python
class Strategy(Protocol):
    """纯函数式。禁止访问全局状态、时钟、文件、网络。"""

    params: ParamSpec            # 声明式参数，含搜索范围（用于 ledger 计数）
    declared_state: StateSpec    # 显式声明的可序列化状态

    def on_bar(self, ctx: BarContext, state: State) -> tuple[list[Intent], State]:
        ...
```

```python
@dataclass(frozen=True)
class BarContext:
    symbol: str
    ts_utc_ms: int              # 已收盘 bar 的收盘时刻
    hist: HistoryView           # hist[0]=当前已收盘 bar, hist[1]=前一根 …
                                # 有界只读，物理上不含未来行情
    position: PositionSnapshot
    account: AccountSnapshot    # equity, 当日已实现盈亏, 距各 FTMO 上限的余量
    session: SessionFlags       # 每个已定义时段一个布尔标志 + 距开/收分钟数；
                                # 重叠时段 = 多个标志同时为真，不存在单值"当前时段"
    events: EventFlags          # 距下一个结构性事件/宏观事件的分钟数
```

**Intent 用 R 计量，不用手数：**

```python
Open(direction, size_r: float, sl_price: float, tp_price: float | None, tag: str)
Close(tag: str, fraction: float = 1.0)
Modify(tag: str, sl_price: float | None, tp_price: float | None)
```

`size_r` 是风险单位，引擎根据账户净值、品种规格、S6 输出的 FTMO 风险配置换算成手数。**仓位管理逻辑全部在引擎侧**——这样 agent 无法通过放大仓位来"改善"回测指标。

### 7.3 成交语义契约

在这些规则确定之前，M3 的"手算答案"和 M6 的 parity 都没有唯一正确结果。以下语义由引擎实现，带版本号 `fill_model_version`，进 config hash；Python 与 MQL5 侧必须实现同一版本。

1. **决策时点**：`on_bar` 在 bar t 收盘后调用；产生的 Intent 从 **bar t 收盘后的第一个 tick** 起生效。任何 Intent 都不可能按 bar t 自身的收盘价成交。
2. **报价侧**：买入按 Ask，卖出按 Bid。市价单成交价 = 生效后第一个可用对侧报价 + 滑点模型输出。
3. **SL/TP 同 bar 触发**：tick 级回测按真实 tick 顺序判定；bar 级（S3 向量化层）同一 bar 内 SL 与 TP 均被触及时，**悲观处理：按 SL 成交**。
4. **跳空**：stop 单被 gap 穿越时，按 gap 后第一个可用价成交，不是 stop 价。limit 单只能以 limit 价或更优价成交。周末 gap 同理，SL 不提供保护。
5. **取整**：价格规格化到 `tick_size`；手数向下取整到 `lot_step`；换算结果低于 `min_lot` → Intent 被拒。
6. **拒单**：违反 `stops_level` / `freeze_level` / 保证金不足 → 拒单并记录原因。**被拒的 Intent 也是决策序列的一部分**，参与 parity 比对。
7. **账户模式**：hedging（FTMO MT5 默认）。每个 `tag` 对应独立持仓，不做 netting。不模拟部分成交（FTMO 品种流动性下按全额成交处理；此假设写入成本模型文档，S8 校准时验证）。
8. **swap**：按 `symbols/*.yaml` 的 `swap` 配置计提，三倍日不得硬编码。
9. **整数量化域**：`decisions.parquet` / `trades.parquet` 中，价格存 `price_ticks = round(price / tick_size)`（int64），手数存 `volume_steps`（int64），风险存 `size_r_micro = round(size_r × 1e6)`（int64），时间存 `ts_utc_ms`（int64）。**parity 比对只在整数域进行**，杜绝跨语言浮点差异。

**产物 schema（Arrow）**：

- `decisions.parquet`：`ts_utc_ms, seq, action(enum: open/close/modify/reject), tag, direction(int8), size_r_micro, sl_price_ticks, tp_price_ticks, reject_reason(nullable)`
- `trades.parquet`：`open_ts_utc_ms, close_ts_utc_ms, tag, direction, volume_steps, open_price_ticks, close_price_ticks, sl_price_ticks, tp_price_ticks, commission_micro_usd, swap_micro_usd, pnl_micro_usd`
- `equity.parquet`：`ts_utc_ms, balance_micro_usd, equity_micro_usd`（分钟级或逐 tick，config 声明）
- `account_events.parquet`：FTMO 模拟器的输入（§7.8）

### 7.4 数据时间戳契约

`data/curated/` 中每条外部数据记录强制四列：

| 列 | 含义 |
|---|---|
| `event_time` | 事实发生/所属的时间（如 CPI 数据所属月份的发布时刻） |
| `available_at` | **市场参与者最早能拿到该值的时刻**——回测中唯一合法的过滤时间 |
| `ingested_at` | 我们下载它的时刻 |
| `vintage` | 修订版本标识（FRED 用 ALFRED vintage；经济日历保存发布当时的快照） |

引擎在 t 时刻只暴露 `available_at ≤ t` 的记录。无法确定 `available_at` 的数据源，保守取"当日收盘后可用"，或不使用。宏观数据一律使用 point-in-time 版本，禁止用最新修订值回填历史。

**交易记录**（`data/personal/`）：预留目录，当前为空。**用户无既有固定策略，项目目标是从零证伪出策略，不是改善已有策略**（2026-07-25 确认）——因此执行诊断类假设推迟到 S8 前向验证/实盘产生真实成交记录之后才激活。届时由 MT5 报告导入（含开平仓时间 UTC、方向、手数、原始 SL/TP、佣金、swap），导入工具随 M7 交付。

### 7.5 Run Artifact 与复现协议

```
runs/<run_id>/
├── meta.json          # 见下
├── config.yaml        # 完整配置快照
├── metrics.json       # 全部指标（含 DSR、walk-forward efficiency）
├── trades.parquet
├── decisions.parquet
├── equity.parquet
└── account_events.parquet
```

`meta.json` 必含：`git_sha`（**dirty tree → 引擎拒绝运行**）、`data_manifest_hash`、`config_hash`、`env_manifest`（Python 版本、`uv.lock` 哈希、tzdata 版本、numba 版本、OS；MT5 侧 run 另含 terminal build 号）、`seeds`（所有随机源的显式种子）、`partitions_read`（实际读取的数据分区清单）、`ruleset_hash`（若涉及 FTMO 模拟）、`fill_model_version`、`trial_id`、时间戳。

```
run_id = blake3(canonical_config ∥ data_manifest_hash ∥ git_sha ∥ env_hash)[:16]
```

`canonical_config` 是 pydantic 模型的规范化 JSON（键排序、无浮点歧义）。同样的输入必然得到同样的 run_id。

- 重复提交同一 run_id：默认拒绝并指向已有产物。
- **验证确定性的正规通道**：`crucible replay <run_id> --verify`——在临时目录重跑，逐文件比较内容哈希，报告一致/不一致。这不受"拒绝重复"限制。
- 写入协议：先写 `runs/.tmp/<run_id>/`，全部产物落盘后原子 rename 进 `runs/`。失败的 run 不产生 `runs/` 条目，只在 ledger 标 `failed`。

### 7.6 Trial Ledger 协议

`ledger/trials.jsonl` 每行：

```json
{"trial_id": "...", "hypothesis_id": "H-001", "stage": "S4", "config_hash": "...",
 "ts": "...", "status": "registered|running|completed|failed|abandoned",
 "prev_hash": "<前一行的 blake3>"}
```

- 哈希链 + `O_APPEND` + 文件锁（见铁律 4）。
- DSR 的试验数 N = 该 hypothesis family 内**全部** registered 条目，含 failed / abandoned。
- Holdout 解锁也作为一条 ledger 记录（§8.3）。

### 7.7 Hypothesis 文件格式

三种 schema，由 frontmatter 的 `kind` 区分。校验器按 kind 检查必填字段。

**`kind: market_edge`** —— 市场性假设（Part C 的 H-001…H-019）：

```yaml
---
id: H-001
kind: market_edge
cell: SF·T                       # Edge 矩阵单元格，必填
symbol: XAUUSD
status: backlog                  # 由工具按 §4 状态机迁移
applicable_breaks: [lbma_electronic]   # 必须声明哪些 regime break 适用及为何其余不适用
---

## 假设
## 谁在亏钱                      # 必填。填不出来则不进入 S1。
## 可证伪预测
## 预注册判定标准
- 样本量下限：
- 显著性阈值（含多重检验修正后）：
- 参数搜索空间大小：
- walk-forward 方案（anchored/rolling、purge、embargo）：
- holdout 衰减允许值：
- 提前终止条件：
## 结构断点检验
<针对 applicable_breaks 中每个断点的前后对比方案。>
## 结论
<由 run_id 支撑。被证伪时记录证据与日期，不要删除。>
```

**`kind: execution_diagnostic`** —— 执行诊断：数据源为 `data/personal/` 的真实成交记录，不填 `cell` 与「谁在亏钱」，改为必填「诊断的执行问题」「度量方式」「改进判据」。**当前 backlog 无此类假设**——用户无既有策略，此类假设在 S8 前向/实盘产生成交记录后才有分析对象（原 H-020/H-021 即属此类，已标记 deferred）。

**`kind: risk_control`** —— 风险控制规则：必填「约束目标」「度量方式」「过约束的代价评估」（例如频率上限错杀好交易的成本）。同样需要真实成交记录，当前 deferred（原 H-022）。

三类共用 S1–S2；`execution_diagnostic` 与 `risk_control` 的终点通常是 S2 产出的结论（转化为 EA 的执行规则或过滤器），不必走完 S3–S8。schema 与校验器仍在 M5 交付——它们是 S8 之后闭环回来的必备工具，只是当前没有实例。

### 7.8 FTMO 规则模拟器

**输入是账户路径，不是已完成交易的列表。** 仅凭 closed trades 无法判定持仓过程中的浮亏是否触及日内限制，也无法正确处理跨午夜持仓、swap 与佣金。

```python
sim = ChallengeSimulator(ruleset)
result = sim.run(account_path,    # account_path: 五列事件路径，即 account_events.parquet
                                  # (ts, balance, equity, open_fill_count, open_position_count)
                                  # equity 含浮动盈亏 + 已计提 swap + 佣金；行集 = 开局基准行
                                  # + bar 收盘行 + 成交时刻 post-event 行 + 分钟内 equity 新低行
                                  # + 终态行（M4 三审/四审裁定：交易日由 accepted open fill 判定、
                                  # 无持仓由 open_position_count 判定、首次越线时刻无损）
    challenge_start_ts_utc_ms=..., # 来自 run 产物 metrics.json 的可信声明，与首行核对——
    initial_balance_micro_usd=...) # flat 截断路径无法冒充挑战开局（M4 四审）
# -> Passed | Breached(rule, ts) | Incomplete
```

规则用 YAML 描述，**因为 FTMO 条款随时间和账户类型（1-Step / 2-Step / Standard / Swing）变化，且日内亏损的口径本身是条款的一部分，不能硬编码**：

```yaml
ruleset_id: ftmo_challenge_2026_two_step_standard
verified_on: "2026-07-25"          # 数值经用户确认，口径经 FTMO Academy 官方页核实
source_url:                        # ⚠️ 最终仍以你账户后台的实际条款为准；>90 天 CI 警告
  - "https://academy.ftmo.com/lesson/maximum-daily-loss/"
  - "https://academy.ftmo.com/lesson/maximum-loss/"
  - "https://ftmo.com/en/trading-objectives/"

phases:
  - name: phase1
    profit_target_pct: 10          # 用户确认 2026-07-25
    min_trading_days: 4            # 用户确认 2026-07-25
    max_daily_loss:
      limit_pct: 5                 # 用户确认 2026-07-25
      limit_basis: initial_balance # 5% 金额按初始资金计
      anchor: balance_at_reset     # 阈值 = reset 时刻的 balance − 上述金额（官方确认）。
                                   # 隔夜持仓的浮亏会整体计入新一天——阈值锚定 balance
                                   # 而非 equity，这是跨午夜持仓策略的主要违规路径
      counter: equity              # equity 任一时刻不得低于阈值；含浮动盈亏、佣金、swap
      reset: "00:00 Europe/Prague" # midnight CE(S)T（官方确认）
    max_total_loss:
      limit_pct: 10                # 用户确认 2026-07-25
      basis: initial_balance
      drawdown_type: static        # 2-Step 为 static：equity 任一时刻 ≥ 初始资金的 90%
                                   # （官方确认；1-Step 是 trailing，与本份无关）
  - name: phase2
    profit_target_pct: 5           # 用户确认 2026-07-25
    min_trading_days: 4            # 用户确认 2026-07-25
    max_daily_loss: {limit_pct: 5, limit_basis: initial_balance, anchor: balance_at_reset,
                     counter: equity, reset: "00:00 Europe/Prague"}
    max_total_loss: {limit_pct: 10, basis: initial_balance, drawdown_type: static}

restrictions: {}                   # 挑战阶段无 news window / 周末持仓 / consistency 限制
                                   # （用户确认 2026-07-25）。⚠️ funded 阶段条款不同，
                                   # 届时另建 ruleset YAML，不复用本份。
```

```python
mc = MonteCarloChallenge(ruleset, strategy_run, n=10_000)
mc.report()   # 各阶段通过率、联合通过率、爆仓概率、通过所需天数分布、首次 payout 期望
```

Monte Carlo 的重采样规范见 §8.4——**禁止对单笔交易做 IID 抽样**。

**这个模块的输出反向决定策略的单笔风险和交易频率**（S6），而不是事后检查。

### 7.9 时钟层（`engine/clock`）

单独成模块，因为这是日内策略最大的隐形 bug 来源。

- 所有输入时间戳统一转 UTC 存储
- broker server tz 由配置声明，**不得推断**
- 美国 DST（3 月第 2 个周日 – 11 月第 1 个周日）与欧洲 DST（3 月最后一个周日 – 10 月最后一个周日）错位窗口必须有专门的 property test
- 提供 `minutes_to_event(ctx, event_id)`，策略只用这个，不碰原始时间

**验收测试**（两个错位窗口都要）：

1. 2026-03-08 至 2026-03-29 的每一天，`minutes_to_event(..., "lbma_pm")` 必须正确指向伦敦 15:00。
2. 2026-10-25 至 2026-11-01 的每一天，同上。

---

## 8. 统计协议

只有名称没有公式的统计模块等于没有。以下定义进入 `engine/stats/`，预注册时引用。

### 8.1 Deflated Sharpe Ratio

按 Bailey & López de Prado (2014)。试验数 N 取自 ledger 中该 hypothesis family 的全部条目（§7.6）；收益分布的偏度、峰度用实测值。DSR 阈值在 S1 预注册，默认 ≥ 0.95 置信。

### 8.2 Walk-forward

anchored / rolling 在预注册中声明。相邻折之间 **purge = 该策略最长持仓时长**，**embargo ≥ 1 个交易日**（消除序列相关泄漏）。walk-forward efficiency = OOS 期望 / IS 期望，阈值预注册。

### 8.3 Holdout

每个 symbol 锁定最近 12 个月数据（随时间滚动，锁定边界在 manifest 中声明）。解锁是一次 ledger 记录事件；**每个 hypothesis 只能解锁一次**——S5 用掉之后，无论结果如何不得再用同一 holdout 调整该假设。

### 8.4 Monte Carlo

**禁止 IID 抽样单笔交易**——会丢失连败、波动聚集、交易日边界与跨日持仓。规范：对日级收益（或交易序列）做 stationary block bootstrap，块长按自相关结构选择并在 config 中记录；FTMO 挑战模拟在**路径级**重放（保留日内 equity 路径形状），使日内亏损限制可被正确触发。

### 8.5 成本偏差指标（S8 判据）

- 每笔成交的实现成本 = |成交价 − 决策时刻 mid| + 佣金 + swap 分摊，折算为 USD / 1.0 lot。
- 比较回测与前向的**中位数**与 **p90**：中位数偏差 < 20%，p90 偏差 < 30%。
- 最低样本量：前向 ≥ 100 笔成交；不足则结论为 `inconclusive`，继续采集。
- 报告置信区间（bootstrap）。

---

## 9. 技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| Python | 3.12+，`uv` 管理，`uv.lock` 入库 | env_hash 需要锁文件 |
| 数据处理 | **polars**（禁用 pandas 处理 tick） | tick 数据量级下 pandas 会 OOM |
| 存储 | Parquet + DuckDB 查询 | |
| 配置 | pydantic v2 | 配置即 schema，规范化序列化用于哈希 |
| 引擎热路径 | numpy + numba | |
| 测试 | pytest + hypothesis（property-based） | 时钟层必须用 property test |
| MQL5 编译/回测 | MetaEditor CLI + terminal64 CLI | 全流程可自动化 |
| **MT5 运行环境** | **首选：本机 Wine/CrossOver**（MetaQuotes 官方 Mac 包即 Wine 封装），固定 build 号；**由 M2.5 验收裁决**，不达标则退回 Windows VM/专用机 | 本机是 Apple Silicon：MT5 x86-64 二进制经 Wine + Rosetta 2 运行，确定性与 headless 自动化（MetaEditor CLI、terminal64 `/config`）必须由 M2.5 的重复运行测试实证，不靠假设。每次 MT5 run 的 meta 记录 build 号 + 运行环境（wine-rosetta / windows）。**部署前置检查：EA 实际挂机的主机（如 Windows VPS）上必须重跑一次完整 parity** |
| MT5 数据 | **custom symbol 导入 Dukascopy tick** + 规格快照 | 否则 tester 会用 broker history 或自行生成 tick，parity 无从谈起 |

**不使用 vectorbt / backtrader / zipline。** 引擎必须自己拥有，因为铁律 1、2、4 都需要引擎侧的强制约束，第三方库做不到。

---

## 10. 里程碑

每个里程碑必须有可执行的验收测试。未通过验收不得进入下一阶段（M2.5 可与 M3 并行）。

### M0 · Bootstrap、骨架与权限（~3 天）

**交付**：§1 全部步骤（git init、文件迁移、远端受保护分支、CODEOWNERS）、仓库结构、`CLAUDE.md`、pre-commit hook、CI、Makefile、Symbol Registry schema + `XAUUSD.yaml`（含 §7.1 全部字段与完整 regime_breaks；`[需核实]` 字段允许为 null 但 CI 列出清单）

**验收**：
- ~~直接 push 到 main 被远端拒绝~~（GitHub Free 私有库不支持分支保护，2026-07-25 决策接受此风险，以本地 pre-commit/pre-push hook 演示替代——见 `docs/github-branch-protection.md`）
- 触及 `engine/` 的 PR 被 CI 在 step summary 中标记（仅可见性，无服务端强制）
- 本地 commit 越权路径被 hook 拦截（并注明 hook 只是第一道提示）
- `make check` 通过；registry 校验器报告全部待核实字段

### M1 · 数据层（~1.5 周）

**交付**：Dukascopy 断点续传下载器、EODHD adapter、FRED/ALFRED point-in-time adapter、三时间戳 schema（§7.4）、Parquet 存储 + manifest 哈希、数据质量报告（缺口、时间戳单调性、点差合理性、DST 对齐）

**验收**：
- XAUUSD **2004-01-01** 至今的完整 tick 数据落盘（2015-03-20 断点前 ≥ 11 年样本，H-001 的断点检验才有统计意义）
- QA 报告显示每月缺口覆盖率，且能列出所有缺口区间
- 同一 manifest hash 下重跑下载器，结果字节一致

### M2 · 时钟与日历层（~3 天）

**交付**：`engine/clock`、会话日历、结构性事件日历、宏观事件日历接入

**验收**：§7.9 的**两个** DST 错位窗口（3 月 + 10 月）property test 全绿

### M2.5 · MT5 parity 垂直切片（~5 天，与 M3 并行启动）

全项目工程风险最高的环节，必须最早暴露。**本里程碑同时裁决运行环境**：首选本机 Wine/CrossOver（Apple Silicon，经 Rosetta 2），验收不过则退回 Windows VM/专用机——不要在环境争论上花时间，让测试说话。

**交付**：MT5 runner（Wine 或 Windows，固定 build）、custom symbol 导入 Dukascopy tick + 规格快照、MetaEditor CLI 编译、terminal64 `/config:*.ini` 跑 tester、报告解析

**验收**：
- 一个最简 EA（"每天伦敦 15:00 开多，持有 1 小时"）在导入的 tick 数据上完成 编译 → 回测 → 解析出结构化决策/成交序列 的全自动流水线（headless，无人工点击）
- **环境确定性测试**：同一 EA + 同一 tick 数据连续运行 ≥ 5 次，解析出的决策/成交序列逐字节一致。Wine 环境通过此项即获得 parity 环境资格；任何一次不一致立即退回 Windows 方案
- tick 数据确认为导入数据而非 tester 生成数据
- 此阶段**不要求**与 Python 比对（引擎还没建成），只要求管道打通

### M3 · 成本模型与回测引擎（~2.5 周）

**交付**：
- 成本模型：tick 级浮动点差、佣金、swap（三倍日按 registry 配置）、滑点 = f(波动率, 订单类型)、周末 gap
- 事件驱动引擎（单品种），实现 §7.3 全部成交语义
- 向量化筛选层（S3 用，悲观成本上界）
- `--paranoid`：从 raw 截断 → 重建特征 → 重跑（铁律 2 第 3 层）
- Trial ledger（哈希链）+ run artifact 原子写入 + `replay --verify`

**验收**：
- 已知答案的合成测试全部通过，**必须覆盖**：下一 tick 成交、Bid/Ask 侧、SL/TP 同 bar 悲观处理、stop 单 gap 穿越、手数取整、min_lot 拒单、stops_level 拒单、周三/周五三倍 swap
- 未登记 ledger 的运行被引擎拒绝；dirty tree 运行被拒绝
- 故意含未来函数的测试策略（含一个"全样本标准化"型泄漏）被 `--paranoid` 捕获
- `replay --verify` 对任一 run 产物哈希一致

### M4 · FTMO 规则模拟器（~1 周）

**交付**：ruleset YAML schema、`ChallengeSimulator`（account-path 输入）、`MonteCarloChallenge`（block bootstrap）

**验收**：
- 人工构造的 account path：**盘中浮亏越过日内限制、收盘前回正**——模拟器必须判 `Breached` 并给出精确时刻（closed-trades-only 的实现无法通过此用例，这是本里程碑的核心测试）
- 跨午夜持仓用例：带浮亏的持仓过午夜后，新一天的阈值锚定 **balance**（非 equity），该浮亏整体计入新一天的日内亏损——模拟器必须复现此行为；swap/佣金计提改变计数的用例同此
- 日内重置时点与 counter 口径的组合，各有独立测试用例
- 每份 ruleset 的 `verified_on` 超过 90 天时 CI 告警

### M5 · 假设流水线（~1 周）

**交付**：三种 hypothesis schema 的模板与校验器、S1–S8 状态迁移工具、S2 条件分布分析工具包、§8 统计模块、run artifact 全链路

**验收**：**端到端跑完 H-009 / H-010 / H-001**，产出三个 run_id 与对应结论。这是全系统第一次真实闭环。选择理由：
- H-009（COMEX 维护休市前后点差扩张/假突破）与 H-010（流动性谷底突破失败率）是**过滤器类**——先做减法，即使被证伪也直接转化为"何时不交易"的规则，几乎不会白跑
- H-001（PM 定盘漂移 + 2015-03-20 断点检验）完整演练断点检验机制，方法论价值最高
- 三条只依赖 M1 的 Dukascopy tick 数据与 M2 的时钟层，无其他外部依赖

### M6 · MQL5 完整 Parity（~2 周）

**交付**：
- `mql5/include/Crucible/` — `BarContext` / `Intent` / `HistoryView` 的 MQL5 镜像，实现同版本 `fill_model_version`
- EA 模板，策略侧代码结构与 Python 一一对应
- Parity harness：在整数量化域（§7.3.9）比对**四个序列**：decisions、fills、equity、FTMO breach 事件

**验收**：参考策略在同一份导入 tick 数据上，四个序列全部逐行一致，允许的差异数 = 0。meta 记录双方的 build/版本号。

### M7 · 前向验证与成本校准（持续）

**交付**：FTMO demo tick/点差/延迟采集 EA、成本模型再校准回路、策略监控看板

**验收**：采集满 30 个交易日后，按 §8.5 的指标产出成本偏差报告（含置信区间与样本量判定）。

---

## 11. 明确禁止

1. ❌ 在没有通过校验的 hypothesis 文件的情况下写策略
2. ❌ 用 LLM 自由生成策略创意（会强烈回归到均线交叉/RSI 背离这类无 edge 的东西）
3. ❌ 在同一个 agent 会话里既实现假设又评估假设
4. ❌ 跳过 S1–S8 的任何阶段或跳过预注册声明的断点检验
5. ❌ 只登记成功的试验
6. ❌ 用固定点差回测日内策略
7. ❌ 在 M6 parity 通过之前，把任何 EA 挂到真实 challenge 账户上
8. ❌ 在 dirty working tree 下运行回测
9. ❌ 对单笔交易做 IID Monte Carlo
10. ❌ 同一 hypothesis 第二次解锁 holdout
11. ❌ 在 registry YAML 中填入未核实的合约规格或事件时刻（宁可 null + CI 清单）

---

## 12. Agent 分工与 slash command

### Subagent

| 角色 | 职责 | 禁止 |
|---|---|---|
| `harvester` | 从 SSRN / arXiv 采集摘要，分类打标签，生成 hypothesis 骨架 | 不得写策略代码 |
| `implementer` | 把 hypothesis 实现成 strategy | 不得修改判定标准 |
| `evaluator` | 执行 S2/S3 分析并对照预注册标准给出通过/拒绝/inconclusive | 不得写策略、不得改判定标准、不得与同一假设的 implementer 同会话 |
| `adversary` | **只做一件事**：给定 run artifact，找出它过拟合或有 bug 的证据 | 不得提出新策略 |

`adversary` 是关键角色。它的默认立场是"这个结果是假的"，产出必须是具体的反驳（数据泄漏点、样本外表现衰减、参数敏感性、断点前后不一致），而不是评语。

### Slash command

```
/new-hypothesis <cell|kind> <symbol>  # 生成对应 schema 的 hypothesis 骨架
/screen <hypothesis_id>               # 跑 S2 条件分布检验
/backtest <strategy> <config>         # 跑 S3/S4，自动登记 ledger
/challenge <run_id>                   # 跑 S6 FTMO 蒙特卡洛
/parity <strategy>                    # S7：四序列整数域比对
/attack <run_id>                      # S5：唤起 adversary
/replay <run_id>                      # 复现验证
/ledger-report <hypothesis_id>        # 试验总数与 DSR
```

---

## 13. 品种扩展路径

每个品种 = 一份 `symbols/<SYM>.yaml` + 一份 `docs/market-structure/<sym>.md`（起草走 PR）。建议顺序：

| 优先级 | 品种 | 为什么值得优先 |
|---|---|---|
| 1 | **XAUUSD** | 已有市场结构文档；结构性事件密度高 |
| 2 | **EURUSD** | WM/Refinitiv 16:00 London 定盘是全金融文献支持最充分的结构性流动事件，是 LBMA PM 定盘的外汇版对应物；学术资源最丰富 |
| 3 | **US100 / US30** | 现货开收盘、月度 OPEX、指数再平衡日——结构性事件清晰且日历公开 |
| 4 | **USDJPY** | 东京 9:55 定盘与"五十日"（Gotobi）效应；日本机构结算需求 |
| 5 | **XAGUSD** | 与黄金的价差/配对关系；可复用大部分 XAUUSD 基础设施 |
| 6 | **USOIL** | EIA 库存（周三 10:30 ET）、换月，事件驱动清晰 |

**扩展的正确姿势**：先写市场结构文档（回答"谁被迫在什么时点交易"），再填 Edge 矩阵，最后才写代码。跳过前两步直接把 XAUUSD 的策略换个品种跑一遍，是本项目最需要避免的行为。

---

## 14. 已知风险

| 风险 | 缓解 |
|---|---|
| MT5 parity 难度被低估，成为项目瓶颈 | **M2.5 垂直切片提前到引擎建成之前**；整数量化域比对消除浮点歧义 |
| Wine + Rosetta 2 环境的确定性或 headless 自动化不可靠 | M2.5 的重复运行验收实证裁决；不过即退回 Windows VM/专用机；部署主机上强制重跑 parity |
| Agent 通过"重构"绕过铁律 1 | ⚠️ 服务端保护暂缺（GitHub Free 私有库，2026-07-25 决策）：现靠本地 hook + ECR 纪律 + CI 事后审计；真正的机制防线是引擎侧拒绝（铁律 4）。M3 前重新评估 Pro/机器账号方案 |
| Ledger 登记被绕过或篡改 | 引擎拒绝未登记运行 + 哈希链 + CI 校验，机制而非纪律 |
| FTMO 条款变更导致 ruleset 过期 | ruleset YAML 含 `verified_on`，超过 90 天 CI 警告 |
| 数据源修订值污染回测 | §7.4 三时间戳 + point-in-time vintage，`--paranoid` 从 raw 重建 |
| 假设 backlog 枯竭 | M5 之后立刻启动 `harvester`，保持 backlog ≥ 20 条 |
| 前 6 个月全是负结果，动力耗尽 | 北极星指标是**证伪吞吐量**不是收益。M5 起手选过滤器类假设（H-009/H-010）——即使证伪也产出"何时不交易"的可用规则，保证早期有正反馈 |

---

## 附：给 Claude Code 的第一条指令

```
读 PROJECT_SPEC.md 和 xauusd-market-structure.md。
以 engine-maintainer 角色执行 M0：
1. 按 §1 完成 Bootstrap（git init、把 xauusd-market-structure.md 迁移到
   docs/market-structure/xauusd.md、目录骨架、CLAUDE.md）。
2. 输出远端受保护分支与 CODEOWNERS 的配置清单（远端仓库由我创建后你再验证）。
3. 完成 M0 其余交付物：pre-commit hook、CI、Makefile、registry schema
   与 XAUUSD.yaml（未核实字段填 null，产出待核实清单）。
完成后停下来，不要继续 M1，等我验收。
```
