# 策略编写契约（M5，m5-backlog 第 4 项）

本契约由 runner 在**每次运行前**静态强制（`engine/pipeline/contract_check.py`，
AST 级、import 之前执行），并由 `make check` 对 `strategies/` 整仓扫描。
违规 = 拒绝运行，不是警告。

## 1. 随机性：只允许施种源

引擎在 `start_run` / `replay` / paranoid 子进程内统一施种
（`apply_seeds`，早于策略构造）。策略随机性**只允许**来自：

- `random` 模块的全局函数（`random.random()`、`random.choice()` …）
- `np.random.*` 传统全局接口（`np.random.normal()` …）

**禁用**（全局种子控制不到，replay/paranoid 必然失败）：

- `np.random.default_rng()` / `Generator` / `PCG64` 等 BitGenerator /
  `SeedSequence`
- `random.Random(...)` 实例、`random.SystemRandom`
- `os.urandom`、`secrets`、`uuid`

## 2. 无时钟

时间只有 `ctx.ts_utc_ms`（及 SessionFlags / events 的分钟数）。禁用
`time` 模块、`datetime.now` / `today`。裸 broker server hour 比较在
类型上就不可表达（CLAUDE.md 禁令 7）。

## 3. 无数据入口

特征只能来自 runner 统一重建的 `ctx`（hist / session / events /
**features**——宏观特征按 `available_at ≤ bar_ts` 过滤，§7.4）。禁用：

- 内建 `open()`、`exec` / `eval` / `__import__`
- polars/pandas 的 `read_*` / `scan_*`
- 网络与子进程（socket / httpx / urllib / requests / subprocess）

## 4. 结构约束（协议层，非静态检查）

- 实现 `engine.backtest.Strategy` 协议：`on_bar(ctx, state) → (intents, state)`
  纯函数；跨 bar 状态只走 `state`（可序列化）。
- 工厂零参数数据面：构造期拿不到任何行情/特征数据
  （paranoid 的结构性前提，par-1.2.0）。
- 仓位以 `size_r` 计，换算与风控在引擎侧（§7.2）。

## 能力边界（诚实声明）

静态检查拦截的是**合规代码无法表达**的面；蓄意走私（把未来信息算好
硬编码为常量）不在静态检查能力内——由 paranoid 子进程隔离（数据依赖
型泄漏）与 S5 adversary 审查（常量走私）负责。三层合起来构成铁律 2
的纵深，单层都不是全部。
