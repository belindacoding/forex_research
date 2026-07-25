"""Trial Ledger（PROJECT_SPEC.md §7.6，铁律 4）。

`ledger/trials.jsonl` 每行一条试验记录，`prev_hash` = 前一行原始字节的
blake3——哈希链使"只登记成功的试验"或事后篡改在 `verify_chain()` 下必然
暴露。写入用 O_APPEND + flock：并发 append 不交错。

本模块由引擎进程独占调用（§2 runtime 角色）；任何 agent 不得手工写
ledger 文件。DSR 的试验数 N = hypothesis family 内全部条目（含
failed / abandoned），由 `count_family()` 提供。
"""

from __future__ import annotations

import fcntl
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from blake3 import blake3

GENESIS = blake3(b"crucible-ledger-genesis").hexdigest()

Status = Literal["registered", "running", "completed", "failed", "abandoned"]

_REQUIRED = ("trial_id", "hypothesis_id", "stage", "config_hash", "status")


class LedgerError(Exception):
    pass


class TrialLedger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    # ---------- 写 ----------

    def append(self, entry: dict) -> dict:
        """补全 ts 与 prev_hash 后追加一行，返回落盘的完整条目。"""
        missing = [k for k in _REQUIRED if k not in entry]
        if missing:
            raise LedgerError(f"ledger 条目缺字段: {missing}")
        entry = dict(entry)
        entry.setdefault("ts", datetime.now(UTC).isoformat(timespec="seconds"))

        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            entry["prev_hash"] = self._last_line_hash()
            line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return entry

    def _last_line_hash(self) -> str:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return GENESIS
        last = b""
        with open(self.path, "rb") as f:
            for raw in f:
                if raw.strip():
                    last = raw
        return blake3(last.rstrip(b"\n")).hexdigest()

    # ---------- 读 / 校验 ----------

    def entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        with open(self.path, "rb") as f:
            for raw in f:
                if raw.strip():
                    out.append(json.loads(raw))
        return out

    def verify_chain(self) -> int:
        """校验哈希链，返回条目数；断链/篡改 → LedgerError。"""
        if not self.path.exists():
            return 0
        prev = GENESIS
        n = 0
        with open(self.path, "rb") as f:
            for i, raw in enumerate(f):
                raw = raw.rstrip(b"\n")
                if not raw.strip():
                    continue
                entry = json.loads(raw)
                if entry.get("prev_hash") != prev:
                    raise LedgerError(
                        f"哈希链断裂于第 {i + 1} 行: "
                        f"prev_hash={entry.get('prev_hash')!r} != {prev!r}")
                prev = blake3(raw).hexdigest()
                n += 1
        return n

    def is_registered(self, trial_id: str) -> bool:
        return any(e["trial_id"] == trial_id for e in self.entries())

    def count_family(self, hypothesis_id: str) -> int:
        """DSR 试验数 N：该 hypothesis 的全部 registered 条目（含失败/放弃）。"""
        return sum(1 for e in self.entries()
                   if e["hypothesis_id"] == hypothesis_id and e["status"] == "registered")
