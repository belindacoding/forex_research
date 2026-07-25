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
