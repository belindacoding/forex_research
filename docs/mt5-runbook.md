# MT5 Headless 运行手册（M2.5 环境裁决记录）

2026-07-25 实测于本机（Apple Silicon + MetaQuotes 官方 Mac 包 = Wine 9.14 封装，
经 Rosetta 2）。**结论：headless 全流程可行**——编译 → custom symbol 导入真实
tick → tester 回放 → 自动退出，全程无人工点击。终端 build 6061（本日由 5833
自动升级）。

## 环境

| 组件 | 路径 |
|---|---|
| wine64 | `/Applications/MetaTrader 5.app/Contents/SharedSupport/wine/bin/wine64` |
| Wine prefix | `~/Library/Application Support/net.metaquotes.wine.metatrader5` |
| MT5 安装/数据目录（portable 布局） | `<prefix>/drive_c/Program Files/MetaTrader 5` |
| 统一入口 | `bash tools/mt5/wine64.sh <exe> [args...]`（固定 WINEPREFIX，cd 到 MT5 目录） |

工作目录约定：`<prefix>/drive_c/crucible/`（= `C:\crucible\`，**无空格路径**，见陷阱 1）。

## 已验证的流水线

```bash
# 1. 编译（headless）；exit code = 成功编译的文件数，1 = 单文件成功
bash tools/mt5/wine64.sh MetaEditor64.exe /compile:C:\\crucible\\X.mq5 /log

# 2. 部署产物到 MQL5 树（tester 按 MQL5\Experts 相对路径找 EA）
cp <prefix>/drive_c/crucible/X.ex5 "<prefix>/drive_c/Program Files/MetaTrader 5/MQL5/Experts/Crucible/"

# 3. custom symbol 导入：导出（引擎 Quantizer 预量化到 registry tick_size，
#    MT5 侧 digits=2 不发生二次舍入）→ 启动脚本删旧重建+全量导入并自退
#    （tools/mt5/CrucibleImport.mq5；written != n 即失败，不接受部分写入）
uv run python tools/mt5/export_ticks.py XAUUSD 2025-06-02 2025-06-04
bash tools/mt5/wine64.sh terminal64.exe /portable /config:C:\\crucible\\import.ini

# 4. headless tester（ShutdownTerminal=1 自动退出）
bash tools/mt5/wine64.sh terminal64.exe /portable /config:C:\\crucible\\tester.ini
```

实测：517,648 tick（XAUUSD 2025-06-02/03，Dukascopy curated）导入 <1s；
tester 在 XAUUSD.CRU M1 上回放 **251,494 个真实导入 tick**（与当日导入数吻合，
证明非 tester 自生成数据），Test passed。

tester.ini 关键段：

```ini
[Tester]
Expert=Crucible\SmokeTest
Symbol=XAUUSD.CRU
Period=M1
Model=4                 ; every tick based on real ticks
FromDate=2025.06.03     ; 必须晚于数据起点（见陷阱 7）
ToDate=2025.06.04
Deposit=100000
ShutdownTerminal=1
```

## 陷阱（全部实测踩过）

1. **wine argv 重建毁掉含空格参数**：`/compile:"C:\Program Files\..."` 会被 wine
   整参数加引号，MetaEditor 静默不动作（无日志、无产物、exit=0）。**一律用
   `C:\crucible\` 等无空格路径**传参。
2. **MetaEditor exit code = 成功文件数**，不是 0=成功；0 意味着什么都没编译。
3. **.ex5 非字节确定**：同源连续 5 次编译哈希各不相同（内嵌时间戳）。确定性
   测试必须**编译一次、复用同一 .ex5**，run meta 记录 ex5 哈希。
4. **不要依赖 broker history**：账号失效（如过期 demo）时 tester 卡在
   symbol/history 同步上无限等待（本机复现：挂 10 分钟无果）。custom symbol
   完全本地，无此问题——这也是 PROJECT_SPEC 的既定路线。
5. **`[Common] Server=` 而无 `Login=`** → `tester not started because the
   account is not specified`。tester 冒烟直接省略 [Common]，用终端遗留账号
   上下文即可（账号是否有效不影响 custom symbol 测试）。
6. **headless 导入姿势**：ini `[StartUp] Script=Crucible\CrucibleImport`，脚本
   末尾 `TerminalClose(0)` 自退；CSV 必须放 `MQL5\Files\`（MQL5 文件沙箱）。
7. **测试起点前需要 ~100 根测试周期 K 线预热**，否则
   `start time changed to ... to provide data at beginning` 把起点推到数据
   末尾之后 → `0 ticks, 0 bars generated` 而 Test 仍显示 passed。M1 周期留
   1 天预热即可；H1 需 ~5 个交易日。**解析结果时必须校验回放 tick 数 > 0。**
8. **`Report=` 未产出 .htm**（原因未查）。parity 不依赖 HTM：决策/成交序列由
   EA 侧写结构化文件到 `MQL5\Files\`（整数量化域，§7.3.9），待实现。
9. **日志都是 UTF-16LE**（`iconv -f UTF-16LE -t UTF-8`）。EA/脚本的 Print 在
   `MQL5/Logs/`（终端图表）或 `Tester/Agent-*/logs/`（tester）；终端主日志在
   `logs/`。
10. **LiveUpdate 无法简单禁用**：build 5833 → 6061 已发生。确定性测试必须在
    同一 build 内完成；每次 run 的 meta 记录 build 号（终端主日志第二行）。
11. Wine 9.14 被 MT5 标记 unstable（建议 Wine 10）。M2.5 验收的 5 次重复运行
    测试是最终裁决；若不确定性出现，按规格退回 Windows VM。

## M2.5 验收状态

**四条验收标准（PROJECT_SPEC §10 M2.5）已全部满足，待人工验收确认**：

1. ✅ 参考 EA（伦敦 15:00 开多、持 1 小时）在导入 tick 上完成
   编译 → 回测 → 结构化决策/成交序列 全自动流水线（headless 无点击）
2. ✅ 环境确定性：5 次重复运行逐字节一致（下方清单第 3 项）→ Wine 合格
3. ✅ tick 确认为导入数据（回放 251,494 = 导入当日 tick 数，Model=4）
4. ✅ 本阶段不要求 Python 比对（M6 交付）

注意事项：build 无法固定（LiveUpdate），已由 runner 记录并在运行中
变化时判结论无效；确定性结论限 build 6061 + Wine 9.14 组合，终端升级
后需重跑 `determinism --runs 5`（约 8 分钟）。

- [x] 参考 EA `tools/mt5/CrucibleRef.mq5`（固定 UTC 时刻开多、持有 1 小时）——
      结构化决策/成交序列写 `FILE_COMMON`（整数量化域 §7.3.9）。实测
      2025-06-03：14:00 UTC（伦敦 15:00 BST）open @334601、15:00 close
      @334620、retcode 10009，$1.90 与手算一致。**伦敦→UTC 映射由 runner
      按 engine.clock 声明传入，DST 逻辑不进 MQL5**
- [x] `tools/mt5_runner.py determinism`：N 次重复运行 + sha256 比对 +
      meta（build/ex5 哈希/每次输出哈希）；FILE_COMMON 落点
      `drive_c/users/<u>/AppData/Roaming/MetaQuotes/Terminal/Common/Files`
- [x] 环境确定性验收 **通过（2026-07-25）**：`determinism --runs 5`，
      decisions=9217288fd394… / trades=b35ccc3b3113… 五次逐字节一致，
      build 6061 全程未变，ex5 sha256=8bb0c2922cf9499a…——**Wine 环境
      获得 parity 资格**（PROJECT_SPEC §10 M2.5），meta 存
      `<prefix>/drive_c/crucible/determinism/meta.json`
- [ ] tick 导入的完整月份/多月支持与时区声明（Dukascopy=UTC；server tz 由
      配置声明，见 §7.9）
- [ ] Python↔MT5 语义对齐留档：MT5 tester 的 IOC 市价按当前 tick 对侧报价
      成交（本例无滑点模型）；引擎侧滑点系数进 config，M6 parity 时两侧
      用同一 fill_model_version
