# M5 明文验收项（M3 冻结时立字据，2026-07-25 人工裁定 A′）

M3 于五轮 Codex 对抗审查 + 一轮人工复核后按规格验收清单冻结
（提交链 fa61600…本文件所在提交）。以下事项在审查中被识别、经人工
裁定**明确转入 M5**——它们不是被遗忘的，是有主的。M5 验收时逐项对照，
缺一不得视为 M5 完成。

> **M5 引擎侧交付对照（2026-07-26，engine-maintainer）**：勾选 = 已实现
> 并配拒绝路径测试；末项已于严重问题审查后**裁定延后到 M6 parity
> 前后**，理由随条目注明。§10 M5 的端到端验收（H-009/H-010/H-001 三个 run_id）
> 属 strategy-agent 会话，引擎侧冻结后另行执行。

## 1. S1–S8 状态机闸门（规格 §4/§10 M5 交付的核心）

- [x] S3 run 必须先有同 trial 的向量化筛选证据（vectorized 层结论工件）
      ——`engine/pipeline/screen.py::run_vector_screen` 产证据（文件 +
      ledger evidence 行，内容 blake3 绑定），`start_run` 闸门核验
      hypothesis / run config / manifest / partitions；证据计算前也必须
      先登记正式 S3 trial，且同一登记只能筛选一次，防止试到成功才入账
      （tests/test_pipeline_gates.py、test_pipeline_screen.py）
- [x] S4 run 必须先有该策略的 paranoid 通过报告（见第 2 项 runner）
      ——证据绑定 git_sha + run config_hash，代码/配置一变即失效
      ；paranoid 同样要求预先登记且每 trial 只能尝试一次
      （tests/test_pipeline_gates.py、test_pipeline_runner.py）
- [x] S5 run 必须引用 holdout 解锁 ledger 记录，且**每个 hypothesis 只能
      解锁一次**（§8.3）——重复解锁在 ledger 层拒绝
      ；首次 S5 running 行在同一把 ledger 锁内原子消费使用权，失败/
      回退/并发均不得再次运行 S5；S5 tick 输入必须是非空纯 holdout
      分区集，样本内或混合窗口不能冒充 OOS
      （`TrialLedger.unlock_holdout` 锁内拒绝；meta 记录
      `gate_holdout_unlock_ts`；tests/test_pipeline_state.py、
      test_pipeline_gates.py）
- [x] 状态迁移工具校验迁移合法性（backlog→S1→…→S8，不可跳级）；
      run 协议的 stage 白名单从"字符串集合"升级为"状态机查询"
      ——`engine/pipeline/state.py` + `TrialLedger.record_transition`
      （锁内验证 + 阶段 run 佐证）+ `crucible stage`；权威状态在
      ledger（哈希链），文件 frontmatter 只是镜像；CI 另对全链
      transition 行做合法性兜底（tools/ledger_anchor.py --verify-only）。
      S1 transition 同时固化排除 status/结论后的预注册语义哈希，后续
      改假设、阈值或结构断点方案会拒绝迁移，防止看完结果再改判据
      ；`hyp-1.3.0` 把 S2–S6 的样本量、方向、显著性、悲观净期望、
      DSR/WFE、holdout 衰减与 FTMO 概率阈值改成严格可解析格式。
      S2–S6 迁移不再以“存在 completed run”代替“指标达标”，必须先由
      `crucible evaluate` 从已完成 run/已登记证据生成哈希绑定的 typed
      verdict；verdict 精确绑定当前状态、目标状态、S1 prereg_hash 与
      source artifact，目标状态不可人工另选，source 事后改动会拒绝迁移。
      CI anchor 同步校验 verdict 时序与 source completed run 身份
      ；S4 的 DSR/WFE 由 `crucible stage-stats` 从 equity/trades 与
      ledger family 重算（不接受策略手填），S6 的路径级 FTMO Monte
      Carlo 由 `crucible challenge` 经同一 RunContext 原子协议生成
      challenge run，风险/频率配置随 metrics 固化且支持 replay
      ；S2 verdict 只认 `screen.parquet` 的标准逐观测
      `cohort(treatment|control)/value` 列，样本数、效应与单侧置换 p 值
      由 evaluator 重算，置换次数/种子随 S1 冻结，不信任 screen 代码
      自报的 metrics

## 2. 统一策略 runner + paranoid 生产接入（铁律 2 全局要求）

- [x] 策略只能经 runner 执行：runner 从 raw（含 `available_at` 过滤的
      宏观数据）统一重建特征——策略代码没有 raw 全量数据入口
      ——`engine/pipeline/runner.py`；宏观特征经 RunConfig.features
      （manifest 绑定分区）→ 引擎 as-of 注入 `ctx.features`（eng-1.5.1）；
      静态契约另禁 read_*/scan_*/open（docs/strategy-authoring-contract.md）
- [x] `crucible run --stage S4` 自动前置 paranoid 检查，不通过拒绝运行
      ——`run_stage`；绕开 runner 直接 run_backtest 也被 S4 闸门拒
      （test_pipeline_runner.py::test_run_stage_s4_auto_paranoid_end_to_end）
- [x] S5 holdout run 自动要求同 trial 的结构化 adversary 报告，且报告
      必须绑定当前 s4 的支撑 run。若存在成立的致命反驳，流水线直接生成
      `rejected_s5` verdict，禁止解锁/读取 holdout；无致命反驳才允许
      消费单次 OOS 使用权
- [x] **子进程隔离**：paranoid 重跑在独立进程执行，只经序列化通道收到
      截断数据，进程内禁读 data/（audit hook；polars/Rust 层读取由
      AST 契约检查兜住，OS 级沙箱属后续加固——能力边界已在
      `paranoid_worker.py` 明示）。子进程 ×2 确定性预检额外捕获
      跨进程非确定性（str 哈希随机化用例已复现）
- [x] paranoid 截断口径扩展：不只截 tick，宏观特征按 `available_at ≤ T`
      截断重建（§7.4）——`paranoid_subprocess_check` 对 tick 按 ts、
      宏观按 available_at 双截断

## 3. Ledger 仓库外锚（CI 已见历史的回滚检测）

- [x] CI 每次 push 校验 trials.jsonl 哈希链并把 head 存入 CI 侧
      （actions/cache，仓库文件之外），本地 head 与 CI 锚不一致即告警
      ——tools/ledger_anchor.py（前缀行 blake3 对账：截断/回滚/等长
      重写均检出，tests/test_ledger_anchor.py）+ .github/workflows/ci.yml
      （restore → 对账 → 仅成功时保存推进锚）。cache 缺失默认失败，
      只能经 workflow_dispatch 显式 bootstrap；不再把 cache 误称为
      能阻止管理员主动灾难恢复的不可删除信任根

## 4. 其余登记在案的加固（优先级次于上三项）

- [x] 策略编写契约文档化并由 runner 静态检查：随机性只允许来自
      施种源（`random`/`np.random.*` 全局；`default_rng()` 禁用）
      ——docs/strategy-authoring-contract.md +
      engine/pipeline/contract_check.py（resolve_factory 前置执行）+
      tools/check_strategy_contract.py（make check 整仓扫描）
- [x] account_events 与 equity 分化：M5 承接部分已落地（eng-1.5.0）——
      swap 计提行（纯计提时刻落行，不再等下一分钟行）、逐 tick 粒度
      选项（`account_events_granularity: events|tick` 进 config hash）、
      行数/性能评估工具 tools/bench_engine.py（基线：events ≈ 541 行/日
      vs tick ≈ 10,791 行/日 @30 ticks/min 持仓最坏情形；吞吐 ≈ 33 万
      ticks/s）
- [x] MC 的 DST 错位周日剖面放置：**槽长匹配放置已实现**（mc-1.4.0）——
      episode 只放进「每日剖面跨度 ≤ 槽长且成交事件重建后仍开市」的
      位置，不匹配则重抽块（计数进 report），结构不相容仍 fail-closed
      报错不静默（tests/test_montecarlo_slotlen.py：25h 布拉格日剖面
      落 2026-10-25 的 25h 槽、24h 槽重抽、纯 25h 池对普通周窗口报错）
- [ ] **已裁定延后至 M6 parity 前后**：大规模运行的内存/性能——tick
      流按 chunk 进引擎；numba 热路径（§9）。M5 严重问题修复同时把
      mandatory paranoid 的父子进程通道改为逐分区 IPC，消除了该路径的
      整月 Tick 列表与大 bytes 双重物化；主回测未改变冻结成交语义。
      延后理由：(1) 内存面已有界（逐分区
      流式加载，一次只驻留一个月，M3 已落地）；未做的是「每 tick 一
      Python 对象」的消除与 numba 化，二者都要求重写 BarBuilder/
      TickExecutor 主循环——这正是 M3 合成已知答案测试 + M4 四轮审查
      冻结的成交语义面，重写后须整套重验，且 M6 parity 要求 Python/
      MQL5 同版本语义，宜与 M6 一并动、以四序列比对护航；(2) 吞吐
      基线 ≈ 33 万 ticks/s（tools/bench_engine.py，可复跑），M5 验收
      的 H-009/H-010/H-001 窗口（月级 tick）单 run 分钟级即完，性能
      不构成 M5 阻塞。基线数字已立据，供裁定与 M6 对照。
