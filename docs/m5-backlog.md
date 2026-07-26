# M5 明文验收项（M3 冻结时立字据，2026-07-25 人工裁定 A′）

M3 于五轮 Codex 对抗审查 + 一轮人工复核后按规格验收清单冻结
（提交链 fa61600…本文件所在提交）。以下事项在审查中被识别、经人工
裁定**明确转入 M5**——它们不是被遗忘的，是有主的。M5 验收时逐项对照，
缺一不得视为 M5 完成。

## 1. S1–S8 状态机闸门（规格 §4/§10 M5 交付的核心）

- [ ] S3 run 必须先有同 trial 的向量化筛选证据（vectorized 层结论工件）
- [ ] S4 run 必须先有该策略的 paranoid 通过报告（见第 2 项 runner）
- [ ] S5 run 必须引用 holdout 解锁 ledger 记录，且**每个 hypothesis 只能
      解锁一次**（§8.3）——重复解锁在 ledger 层拒绝
- [ ] 状态迁移工具校验迁移合法性（backlog→S1→…→S8，不可跳级）；
      run 协议的 stage 白名单从"字符串集合"升级为"状态机查询"

## 2. 统一策略 runner + paranoid 生产接入（铁律 2 全局要求）

- [ ] 策略只能经 runner 执行：runner 从 raw（含 `available_at` 过滤的
      宏观数据）统一重建特征——策略代码没有 raw 全量数据入口
- [ ] `crucible run --stage S4` 自动前置 paranoid 检查，不通过拒绝运行
- [ ] **子进程隔离**：paranoid 重跑在独立进程执行，只经序列化通道收到
      截断数据，进程内禁读 data/（封死 closure/global/file 走私——
      五轮审查确认同进程 Python 无法防）
- [ ] paranoid 截断口径扩展：不只截 tick，宏观特征按 `available_at ≤ T`
      截断重建（§7.4）

## 3. Ledger 外部锚（掉电级/管理员级防篡改）

- [ ] CI 每次 push 校验 trials.jsonl 哈希链并把 head 存入 CI 侧
      （artifact/另一仓库），本地 head 与 CI 锚不一致即告警——
      本地 head 文件只防进程内异常，防不了整套伪造

## 4. 其余登记在案的加固（优先级次于上三项）

- [ ] 策略编写契约文档化并由 runner 静态检查：随机性只允许来自
      施种源（`random`/`np.random.*` 全局；`default_rng()` 禁用）
- [ ] account_events 与 equity 分化：五列事件路径（开局基准行/成交
      post-event 行/分钟内 equity 新低行）已随 M4 三审/四审裁定前拉落地
      （eng-1.4.0）；M5 承接剩余部分——更丰富的事件类型（swap 计提行、
      逐 tick 粒度选项）与大规模运行下的行数/性能评估
- [ ] MC 的 DST 错位周日剖面放置：25 小时布拉格日（如 2026-10-25 的
      23:00–24:00 开市段）可进 episode 池，但落入 24h 槽会因超槽长
      fail-closed 报错而非按槽长匹配放置（M4 四审后冻结现状，
      2026-07-26 裁定不再五审）；若历史窗含此类交易需实现槽长匹配
- [ ] 大规模运行的内存/性能：tick 流按 chunk 进引擎（当前逐分区
      DataFrame → Python 对象仍是每 tick 一对象）；numba 热路径（§9）
