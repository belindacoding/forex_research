"""Trial Ledger（PROJECT_SPEC.md §7.6，铁律 4）。

`ledger/trials.jsonl` 每行一条试验记录，`prev_hash` = 前一行原始字节的
blake3——哈希链使"只登记成功的试验"或事后篡改在 `verify_chain()` 下必然
暴露。写入用 O_APPEND + flock：并发 append 不交错。

行间哈希链无法发现**截断攻击**（删掉或改写最后 N 行后链仍自洽），因此
每次 append 同步原子更新 `trials.jsonl.head`（末行 blake3）；verify 校验
链尾 == head。head 与 jsonl 需同时伪造才能通过本地校验，CI 侧另存 head
副本做第二道对账（M3 后续接入 .github workflow）。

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
        self.head_path = self.path.with_suffix(self.path.suffix + ".head")

    # ---------- 写 ----------

    def append(self, entry: dict) -> dict:
        """补全 ts 与 prev_hash 后追加一行并原子更新 head，返回落盘条目。"""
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
            raw = json.dumps(entry, ensure_ascii=False, sort_keys=True).encode()
            os.write(fd, raw + b"\n")
            os.fsync(fd)
            self._write_head(blake3(raw).hexdigest())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return entry

    def _write_head(self, digest: str) -> None:
        tmp = self.head_path.with_suffix(".tmp")
        tmp.write_text(digest + "\n")
        os.replace(tmp, self.head_path)   # 原子替换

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
        """校验哈希链与受保护 head，返回条目数；断链/篡改/截断 → LedgerError。"""
        if not self.path.exists():
            if self.head_path.exists():
                raise LedgerError("ledger 文件缺失但 head 存在——文件被删除")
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
        if n > 0:
            if not self.head_path.exists():
                raise LedgerError("head 文件缺失——无法排除截断攻击")
            head = self.head_path.read_text().strip()
            if head != prev:
                raise LedgerError(
                    f"链尾与 head 不一致（末行被改写或删除）: {prev} != {head}")
        return n

    def is_registered(self, trial_id: str, config_hash: str) -> bool:
        """运行入口门禁：该 trial_id 必须存在 status=registered 且
        config_hash 匹配的登记行——failed/abandoned 等状态行不算登记，
        换 config 重跑必须重新登记。"""
        return any(e["trial_id"] == trial_id
                   and e["config_hash"] == config_hash
                   and e["status"] == "registered"
                   for e in self.entries())

    def count_family(self, hypothesis_id: str) -> int:
        """DSR 试验数 N：该 hypothesis 的全部 registered 条目（含失败/放弃）。"""
        return sum(1 for e in self.entries()
                   if e["hypothesis_id"] == hypothesis_id and e["status"] == "registered")
