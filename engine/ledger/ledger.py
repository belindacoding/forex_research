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
        """补全 ts 与 prev_hash 后追加一行并原子更新 head，返回落盘条目。
        追加前在锁内做**全链验证**——内部断链的账本不得继续记账
        （Codex 三审 2026-07-25：只验尾行时，内部被篡改的 ledger 仍可
        授权新运行）。"""
        missing = [k for k in _REQUIRED if k not in entry]
        if missing:
            raise LedgerError(f"ledger 条目缺字段: {missing}")
        entry = dict(entry)
        entry.setdefault("ts", datetime.now(UTC).isoformat(timespec="seconds"))

        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._append_locked(fd, entry)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return entry

    def _append_locked(self, fd: int, entry: dict) -> None:
        """锁内：全链验证 → 写入 → 更新 head。head 更新失败则 ftruncate
        回滚刚写入的行——"行已写、head 落后"不留给下一个读者（进程内
        异常级原子；掉电级恢复靠 CI 侧 head 副本对账，见模块 docstring）。"""
        self.verify_chain()                      # 断链/截断/洗白全在此暴露
        entry["prev_hash"] = self._last_line_hash()
        raw = json.dumps(entry, ensure_ascii=False, sort_keys=True).encode()
        pos = os.lseek(fd, 0, os.SEEK_END)
        try:
            os.write(fd, raw + b"\n")
            os.fsync(fd)
            self._write_head(blake3(raw).hexdigest())
        except BaseException:
            os.ftruncate(fd, pos)
            os.fsync(fd)
            raise

    def consume_registration(self, *, trial_id: str, config_hash: str,
                             hypothesis_id: str, stage: str,
                             run_id: str) -> dict:
        """原子的"检查登记并消费"：在同一把排他锁内完成 全链验证 →
        latest-row 门禁检查 → 写入 running 行。消除 check→consume 竞态
        （并发时一条登记只能启动一个 run，Codex 三审 2026-07-25）。"""
        entry = {"trial_id": trial_id, "hypothesis_id": hypothesis_id,
                 "stage": stage, "config_hash": config_hash,
                 "status": "running", "run_id": run_id,
                 "ts": datetime.now(UTC).isoformat(timespec="seconds")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if not self.is_registered(trial_id, config_hash,
                                      hypothesis_id=hypothesis_id, stage=stage):
                raise LedgerError(
                    f"trial {trial_id!r}（config_hash={config_hash[:12]}…，"
                    f"{hypothesis_id}/{stage}）未登记或登记已被消耗")
            self._append_locked(fd, entry)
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
        elif self.head_path.exists():
            raise LedgerError("ledger 为空但 head 存在——文件被截断清空")
        return n

    def latest(self, trial_id: str) -> dict | None:
        """该 trial 的最新状态行（生命周期以最后一行为准）。"""
        last = None
        for e in self.entries():
            if e["trial_id"] == trial_id:
                last = e
        return last

    def is_registered(self, trial_id: str, config_hash: str,
                      hypothesis_id: str | None = None,
                      stage: str | None = None) -> bool:
        """运行入口门禁（latest-row 语义）：该 trial 的**最新**状态行必须是
        status=registered 且 config_hash 匹配——running/completed/failed/
        abandoned 之后不允许直接重跑，必须重新登记（防止一条登记被复用
        于多次运行/多份数据）。可选绑定 hypothesis_id 与 stage，防止
        用 H-x/S3 的登记产出声称属于其他 hypothesis/阶段的 run。"""
        e = self.latest(trial_id)
        if e is None or e["status"] != "registered":
            return False
        if e["config_hash"] != config_hash:
            return False
        if hypothesis_id is not None and e["hypothesis_id"] != hypothesis_id:
            return False
        if stage is not None and e["stage"] != stage:
            return False
        return True

    def count_family(self, hypothesis_id: str) -> int:
        """DSR 试验数 N：该 hypothesis 的全部 registered 条目（含失败/放弃）。"""
        return sum(1 for e in self.entries()
                   if e["hypothesis_id"] == hypothesis_id and e["status"] == "registered")
