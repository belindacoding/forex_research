"""paranoid 重跑的子进程入口（m5-backlog 2：子进程隔离）。

设计（五轮审查结论：同进程 Python 防不了 closure/global/file 走私）：

- 本进程**只经 stdin 序列化通道**收到（可能已截断的）tick 与宏观数据；
  T 之后的数据物理上不在本进程地址空间里。
- 进程启动即安装 sys.addaudithook：**禁读 data/**（以及 runs/）——
  audit hook 一经安装不可卸载，策略代码在本进程内 open 数据文件必炸
  （fail-closed）。symbols/*.yaml（引擎构造需要）不在封禁面内。
- 输出：决策序列的整数量化域 JSON（stdout）。比对在父进程完成。

明示的能力边界：audit hook 覆盖 Python 层 open；polars/Rust 层文件读取
不经 Python audit（由 contract_check 在 AST 层禁用 read_*/scan_* 兜住）；
OS 级只读沙箱属后续加固，不在本层承诺内。三层合起来：合规表达不可能
读到 T 之后的数据，规避需要蓄意绕过两道独立机制。

stdin 载荷（single JSON line + 后续二进制帧）：
    header: {"config": {...RunConfig...}, "repo_root": "...",
             "macro_names": [...], "tick_frames_until_eof": true}
    然后依次是宏观 zstd-IPC 帧，再是零到多个逐分区 tick IPC 帧，直到 EOF。
    帧格式：8 字节大端长度 + 内容。
"""

from __future__ import annotations

import io
import json
import struct
import sys
from pathlib import Path


def _install_data_guard(repo_root: Path) -> None:
    banned = (str((repo_root / "data").resolve()),
              str((repo_root / "runs").resolve()))

    def hook(event: str, args) -> None:
        if event == "open":
            p = args[0]
            if isinstance(p, (str, bytes, Path)):
                try:
                    rp = str(Path(p if not isinstance(p, bytes)
                                  else p.decode()).resolve())
                except (ValueError, UnicodeDecodeError):
                    return
                if rp.startswith(banned):
                    raise RuntimeError(
                        f"paranoid 子进程禁读 {rp}——截断数据只能来自"
                        "序列化通道（铁律 2 / m5-backlog 2）")

    sys.addaudithook(hook)


def _read_frame(stream) -> bytes:
    head = stream.read(8)
    if len(head) != 8:
        raise EOFError("帧头不完整")
    (n,) = struct.unpack(">Q", head)
    buf = stream.read(n)
    if len(buf) != n:
        raise EOFError("帧体不完整")
    return buf


def _read_frame_or_eof(stream) -> bytes | None:
    head = stream.read(8)
    if not head:
        return None
    if len(head) != 8:
        raise EOFError("帧头不完整")
    (n,) = struct.unpack(">Q", head)
    buf = stream.read(n)
    if len(buf) != n:
        raise EOFError("帧体不完整")
    return buf


def write_frame(stream, payload: bytes) -> None:
    stream.write(struct.pack(">Q", len(payload)))
    stream.write(payload)


def main() -> int:
    stdin = sys.stdin.buffer
    header = json.loads(_read_frame(stdin))
    repo_root = Path(header["repo_root"])

    _install_data_guard(repo_root)          # 先上锁，再碰任何用户代码

    import polars as pl

    macro_frames = {name: pl.read_ipc(io.BytesIO(_read_frame(stdin)))
                    for name in header["macro_names"]}

    # 施种时点契约：早于策略构造与引擎活动（与 start_run/replay 同构）
    from engine.backtest.run import (RunConfig, apply_seeds, resolve_factory,
                                     _build_engine)
    from engine.backtest.fills import Tick

    cfg = RunConfig(**header["config"])
    apply_seeds(header.get("seeds", {}), header["seed_key"])

    import copy
    factory = resolve_factory(cfg.strategy_name, repo_root=repo_root)
    engine = _build_engine(repo_root, cfg, feature_frames=macro_frames)
    strategy = factory(copy.deepcopy(cfg.strategy_params))

    def ticks():
        # 宏观帧之后直到 EOF 都是逐分区 tick IPC。每次只驻留一帧，
        # Tick 对象随引擎消费即释放，不构造全窗口 Python 对象列表。
        while True:
            raw = _read_frame_or_eof(stdin)
            if raw is None:
                return
            frame = pl.read_ipc(io.BytesIO(raw))
            for t, b, a in frame.iter_rows():
                yield Tick(t, b, a)

    result = engine.run(ticks(), strategy)

    decisions = [
        {"ts_utc_ms": d.ts_utc_ms, "seq": d.seq, "action": d.action,
         "tag": d.tag, "direction": d.direction,
         "size_r_micro": d.size_r_micro, "sl_price_ticks": d.sl_price_ticks,
         "tp_price_ticks": d.tp_price_ticks, "reject_reason": d.reject_reason}
        for d in result.exec_result.decisions]
    sys.stdout.buffer.write(json.dumps(
        {"decisions": decisions}, ensure_ascii=False).encode())
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
