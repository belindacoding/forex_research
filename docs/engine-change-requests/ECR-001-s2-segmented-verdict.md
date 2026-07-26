# ECR-001: S2 typed verdict 必须重算冻结的结构断点分段闸门

- 提出者角色: strategy-agent（子角色 evaluator）
- 日期: 2026-07-26
- 关联假设: H-009、H-010（并请覆盖 H-001 的强制断点审计）

## 需要什么变更

为 `engine.pipeline.verdict` 的 S2 evaluator 增加一个由 S1
`prereg_hash` 约束的分段判定协议。协议至少要做到：

1. 从 `screen.parquet` 的标准逐观测行重算 `cohort`、`value` 与 `segment`，
   不信任 `metrics.json` 中由 screen 代码自报的分段汇总。
2. H-009/H-010 的主置换检验只纳入 `pre_covid` 与 `post_covid`，
   明确排除 `covid_liquidity`；压力段仍保留为单独的描述性产物。
3. 在执行合并主检验之外，分别重算 `pre_covid` 和 `post_covid`：
   每个分段的 treatment/control 都必须满足 S1 冻结的每组样本下限，
   且 treatment 减 control 都必须保持冻结的正方向。
4. 任一必需分段样本不足时，typed verdict 必须为 `inconclusive`；
   样本充足但任一必需分段方向不符时，typed verdict 必须为
   `reject → rejected_s2`。只有全部分段闸门及合并主检验均通过时才可
   `pass → s2`。
5. 分段计划、排除规则和断点边界必须与 S1 冻结语义及
   `prereg_hash` 绑定；不得接受 evaluator 临时传入阈值，也不得仅信任
   run config 或 screen metrics 中未受 S1 约束的声明。
6. 对 H-001，复验 `2015-03-20` 的强制结构断点：晋级主观测只能来自
   `electronic_auction`，`old_fix` 只作同口径断点归因；两段观测必须在
   同一 artifact 中可审计，不能靠 screen metrics 声称已执行。
7. 为上述通过、拒绝、分段样本不足、压力段误并入、断点边界错误和
   `prereg_hash` 不匹配增加拒绝路径测试，并保持 `replay --verify`
   逐文件一致。

具体接口形式可由 engine-maintainer 决定，但不能通过修改这三份已冻结的
hypothesis 文本或 prereg_hash 来补录新标准。

## 为什么现有引擎无法满足

当前 `engine.pipeline.verdict._s2_observation()` 只从
`screen.parquet` 读取 `cohort` 与 `value`，把所有 treatment/control
观测合并后重算样本数、均值差和单侧置换 p 值。它不会读取或验证
`segment`，也不会执行结构断点分段样本下限或分段方向闸门。

新增的 research screen 已确定性输出主观测的 `segment`，并在
`metrics.json` 中记录压力段和断点前后汇总；但 verdict 模块的现有设计
明确不信任 metrics。这一设计是正确的，不能通过让 evaluator 人工读取
metrics 后选择目标状态来绕过。

因此，现有引擎可能在某个断点子段样本不足或方向不符时，仅凭合并样本
生成与冻结标准冲突的 `pass`/`reject`。手工改判、按结果删行、只把不利
子样本喂给 evaluator，都会违反预注册与 typed verdict 纪律。

## 不改的代价

H-009 是用户指定的第一条 S2 trial。按指定顺序执行时，无法证明其 typed
verdict 完整落实冻结的 `covid_liquidity` 分段要求；因此不能合法执行
状态迁移。H-010 同样被阻塞，H-001 的强制断点也缺少 engine 侧逐观测
审计。为避免登记并消耗无法合法裁决的正式 trial，本 evaluator 在
`register` 前停止，未读取 curated 研究样本、未触碰 holdout，也未产生
任何 S2 run。

## 审批

- [x] 人工批准（批准后由 engine-maintainer 角色实现，走 PR）
