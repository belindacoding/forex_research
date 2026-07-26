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

# M5 新增三种行（不参与 trial 生命周期，不进 count_family）：
# - transition        S1–S8 状态迁移（stage 字段 = 目标状态；铁律 4 的
#                     哈希链使状态机历史不可篡改——文件 frontmatter 只是镜像）
# - holdout_unlocked  §8.3 holdout 解锁事件，每 hypothesis 仅一条
# - evidence          引擎产证据工件的登记（向量化筛选、paranoid 报告），
#                     config_hash = 工件内容 blake3，闸门核验文件未被改动
Status = Literal["registered", "running", "completed", "failed", "abandoned",
                 "transition", "holdout_unlocked", "evidence"]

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
            if stage == "S5":
                unlock = self.holdout_unlock_entry(hypothesis_id)
                if unlock is None:
                    raise LedgerError(
                        f"{hypothesis_id} 尚未解锁 holdout，不能启动 S5")
                prior = self.holdout_use_entry(hypothesis_id)
                if prior is not None:
                    raise LedgerError(
                        f"{hypothesis_id} 的单次 holdout 使用权已被 "
                        f"trial {prior['trial_id']!r} 消费——不得重复 S5")
            self._append_locked(fd, entry)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return entry

    def append_checked(self, entry: dict, check) -> dict:
        """在同一把排他锁内：check(self) → 全链验证 → 追加。check 抛
        LedgerError 时不写入——「检查并追加」原子完成，与
        consume_registration 同构（M5 状态迁移/holdout 解锁共用）。"""
        missing = [k for k in _REQUIRED if k not in entry]
        if missing:
            raise LedgerError(f"ledger 条目缺字段: {missing}")
        entry = dict(entry)
        entry.setdefault("ts", datetime.now(UTC).isoformat(timespec="seconds"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            check(self)
            self._append_locked(fd, entry)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return entry

    # ---------- M5：状态迁移 / holdout / 证据 ----------

    def pipeline_status(self, hypothesis_id: str) -> str | None:
        """该 hypothesis 的当前流水线状态（最后一条 transition 行的目标；
        无迁移记录 → None，视同从未进入 S1）。"""
        last = None
        for e in self.entries():
            if (e["status"] == "transition"
                    and e["hypothesis_id"] == hypothesis_id):
                last = e["stage"]
        return last

    def completed_run_exists(self, hypothesis_id: str, stage: str) -> bool:
        return any(e["status"] == "completed"
                   and e["hypothesis_id"] == hypothesis_id
                   and e["stage"] == stage for e in self.entries())

    def completed_run_since_current_state(self, hypothesis_id: str,
                                          stage: str) -> bool:
        """当前状态建立之后是否完成过 ``stage`` run。

        不能用“历史上存在过”作为新一轮迁移的佐证：例如 s5→s3 回退修改
        风险配置后，旧 S4/S5 run 已失效。ledger 行序就是权威时序，避免
        秒级 ``ts`` 相同带来的歧义。
        """
        entries = self.entries()
        boundary = -1
        for i, e in enumerate(entries):
            if (e["status"] == "transition"
                    and e["hypothesis_id"] == hypothesis_id):
                boundary = i
        return any(
            i > boundary
            and e["status"] == "completed"
            and e["hypothesis_id"] == hypothesis_id
            and e["stage"] == stage
            for i, e in enumerate(entries)
        )

    def completed_run_entry_since_current_state(
            self, hypothesis_id: str, stage: str, *,
            trial_id: str | None = None,
            run_id: str | None = None) -> dict | None:
        """返回当前状态建立后的匹配 completed 行；用于 verdict 把结论
        精确绑定到一份 run，而不是“历史上某处有过同阶段产物”。"""
        entries = self.entries()
        boundary = -1
        for i, e in enumerate(entries):
            if (e["status"] == "transition"
                    and e["hypothesis_id"] == hypothesis_id):
                boundary = i
        out = None
        for i, e in enumerate(entries):
            if (i <= boundary or e.get("status") != "completed"
                    or e.get("hypothesis_id") != hypothesis_id
                    or e.get("stage") != stage):
                continue
            if trial_id is not None and e.get("trial_id") != trial_id:
                continue
            if run_id is not None and e.get("run_id") != run_id:
                continue
            out = e
        return out

    def verdict_entry_since_current_state(
            self, hypothesis_id: str, stage: str) -> dict | None:
        """当前状态建立后的最新 typed verdict ledger 行。"""
        entries = self.entries()
        boundary = -1
        for i, e in enumerate(entries):
            if (e["status"] == "transition"
                    and e["hypothesis_id"] == hypothesis_id):
                boundary = i
        out = None
        for i, e in enumerate(entries):
            if (i > boundary and e.get("status") == "evidence"
                    and e.get("hypothesis_id") == hypothesis_id
                    and e.get("stage") == stage
                    and e.get("evidence_kind") == "verdict"):
                out = e
        return out

    def record_transition(self, hypothesis_id: str, to_status: str,
                          doc_hash: str,
                          prereg_hash: str | None = None) -> dict:
        """登记一次状态迁移（锁内验证合法性 + 阶段 run 佐证）。
        doc_hash = 迁移时 hypothesis 文件内容的 blake3（镜像溯源）。"""
        from engine.pipeline.state import (STATUS_NEEDS_COMPLETED_RUN,
                                           check_transition,
                                           verdict_stage_for_transition)

        def _check(led: "TrialLedger") -> None:
            current = led.pipeline_status(hypothesis_id) or "backlog"
            try:
                check_transition(current, to_status)
            except Exception as e:
                raise LedgerError(str(e)) from e
            if to_status == "s1" and not prereg_hash:
                raise LedgerError(
                    f"{hypothesis_id} 进入 S1 必须固化 prereg_hash")
            if current != "backlog":
                frozen = led.preregistration_hash(hypothesis_id)
                if frozen is not None and prereg_hash != frozen:
                    raise LedgerError(
                        f"{hypothesis_id} 当前预注册哈希与 S1 冻结值不符")
            verdict_stage = verdict_stage_for_transition(current, to_status)
            verdict = None
            bindings: dict = {}
            if verdict_stage is not None:
                verdict = led.verdict_entry_since_current_state(
                    hypothesis_id, verdict_stage)
                if verdict is None:
                    raise LedgerError(
                        f"迁移 {hypothesis_id} {current!r} → {to_status!r} "
                        f"需要当前状态建立后的 {verdict_stage} typed verdict")
                bindings = verdict.get("evidence_bindings") or {}
                if (bindings.get("current_status") != current
                        or bindings.get("target_status") != to_status
                        or bindings.get("prereg_hash") != prereg_hash):
                    raise LedgerError(
                        f"{verdict_stage} verdict 与当前状态/目标/prereg 不匹配")

            need_stage = STATUS_NEEDS_COMPLETED_RUN.get(to_status)
            # s5→s3 是“带新风险配置回到 S4 待重跑”的控制回退，不是再次
            # 宣称 S3 刚通过；其后的 s3→s4 才必须看到回退之后的新 S4 run。
            is_control_reset = current == "s5" and to_status == "s3"
            # S5 adversary 已成立致命反驳时，必须在查看 holdout 前直接拒绝；
            # 此路径由 verdict 明确标记，不强迫先烧掉单次 S5 使用权。
            adversary_reject = (
                current == "s4" and to_status == "rejected_s5"
                and bindings.get("reason_code") == "adversary_fatal"
                and bindings.get("requires_completed_run") is False)
            if bindings.get("requires_completed_run") is True:
                source_stage = verdict_stage
                source_trial = bindings.get("source_trial_id")
                source_run = bindings.get("source_run_id")
                if (not source_trial or not source_run
                        or led.completed_run_entry_since_current_state(
                            hypothesis_id, source_stage,
                            trial_id=source_trial, run_id=source_run) is None):
                    raise LedgerError(
                        f"{verdict_stage} verdict 引用的 source completed run "
                        "不在当前状态之后或身份不匹配")
            if (need_stage and not is_control_reset
                    and not adversary_reject
                    and not led.completed_run_since_current_state(
                        hypothesis_id, need_stage)):
                raise LedgerError(
                    f"迁移 {hypothesis_id} → {to_status!r} 需要该 hypothesis "
                    f"在当前状态建立后完成 {need_stage} completed run "
                    "佐证——先跑出产物"
                    "（铁律 3：结论必须是产物）")

        entry = {"trial_id": f"pipeline:{hypothesis_id}",
                 "hypothesis_id": hypothesis_id, "stage": to_status,
                 "config_hash": doc_hash, "status": "transition"}
        if prereg_hash is not None:
            entry["prereg_hash"] = prereg_hash
        return self.append_checked(entry, _check)

    def preregistration_hash(self, hypothesis_id: str) -> str | None:
        """S1 transition 固化的预注册语义哈希。"""
        for e in self.entries():
            if (e["status"] == "transition"
                    and e["hypothesis_id"] == hypothesis_id
                    and e["stage"] == "s1"):
                return e.get("prereg_hash")
        return None

    def has_holdout_unlock(self, hypothesis_id: str) -> bool:
        return self.holdout_unlock_entry(hypothesis_id) is not None

    def holdout_unlock_entry(self, hypothesis_id: str) -> dict | None:
        for e in self.entries():
            if (e["status"] == "holdout_unlocked"
                    and e["hypothesis_id"] == hypothesis_id):
                return e
        return None

    def holdout_use_entry(self, hypothesis_id: str) -> dict | None:
        """首次启动的 S5 run（``running`` 行）即消费单次 holdout 使用权。

        只认 running 而不是 completed/failed，避免同一 run 的生命周期多行
        被误计为多次使用；消费发生在 ``consume_registration`` 的 ledger
        排他锁内，因此并发 S5 也只能有一个胜者。
        """
        for e in self.entries():
            if (e["status"] == "running"
                    and e["hypothesis_id"] == hypothesis_id
                    and e["stage"] == "S5"):
                return e
        return None

    def unlock_holdout(self, hypothesis_id: str) -> dict:
        """holdout 解锁事件（§8.3）：每个 hypothesis 只能解锁一次，
        重复解锁在**本层**锁内拒绝（m5-backlog 第 1 项）。"""
        def _check(led: "TrialLedger") -> None:
            prior = led.holdout_unlock_entry(hypothesis_id)
            if prior is not None:
                raise LedgerError(
                    f"{hypothesis_id} 的 holdout 已于 {prior.get('ts')} 解锁"
                    "——每个 hypothesis 只能解锁一次（§8.3 / §11 禁令 10）")
            status = led.pipeline_status(hypothesis_id)
            if status != "s4":
                raise LedgerError(
                    f"{hypothesis_id} 当前状态 {status or 'backlog'!r}，"
                    "只有 S4 已通过（status='s4'）后才能解锁 holdout")
        return self.append_checked(
            {"trial_id": f"holdout:{hypothesis_id}",
             "hypothesis_id": hypothesis_id, "stage": "S5",
             "config_hash": "-", "status": "holdout_unlocked"}, _check)

    def record_evidence(self, *, trial_id: str, hypothesis_id: str,
                        stage: str, kind: str, path: str,
                        content_hash: str,
                        bindings: dict | None = None) -> dict:
        """证据工件登记：config_hash = 工件内容 blake3。闸门核验时重算
        文件哈希对照本行——事后改写证据文件必被检出。同一 trial/kind
        只允许一次证据尝试；换参数或重跑必须新登记 trial，防止只保留
        多次筛选/paranoid 中成功的一次。"""
        def _check(led: "TrialLedger") -> None:
            if led.evidence_entry(trial_id, stage, kind) is not None:
                raise LedgerError(
                    f"trial {trial_id!r} 已有 {stage}/{kind} 证据——"
                    "同一登记不得重复试验；请使用新 trial_id")
            if kind == "verdict":
                b = bindings or {}
                required = {
                    "current_status", "target_status", "prereg_hash",
                    "outcome", "requires_completed_run",
                }
                missing = required - set(b)
                if missing:
                    raise LedgerError(
                        f"typed verdict bindings 缺字段: {sorted(missing)}")
                current = led.pipeline_status(hypothesis_id)
                if current != b["current_status"]:
                    raise LedgerError(
                        f"verdict 计算时状态已变化: {current!r} "
                        f"!= {b['current_status']!r}")
                frozen = led.preregistration_hash(hypothesis_id)
                if not frozen or b["prereg_hash"] != frozen:
                    raise LedgerError("verdict 未绑定 S1 冻结的 prereg_hash")
                from engine.pipeline.state import (check_transition,
                                                    verdict_stage_for_transition)
                try:
                    check_transition(current, b["target_status"])
                except Exception as e:
                    raise LedgerError(str(e)) from e
                if verdict_stage_for_transition(
                        current, b["target_status"]) != stage:
                    raise LedgerError(
                        f"verdict stage {stage} 与迁移 "
                        f"{current}→{b['target_status']} 不匹配")
                expected = {
                    "pass": f"s{stage[1:]}",
                    "reject": f"rejected_s{stage[1:]}",
                    "inconclusive": "inconclusive",
                    "revise": "s3",
                }.get(b["outcome"])
                if expected != b["target_status"]:
                    raise LedgerError(
                        f"verdict outcome={b['outcome']!r} 应迁移到 "
                        f"{expected!r}，不是 {b['target_status']!r}")
                if stage in ("S2", "S3", "S4") and (
                        b["requires_completed_run"] is not True):
                    raise LedgerError(
                        f"{stage} verdict 必须绑定 completed run")
                if stage == "S5" and b["requires_completed_run"] is False:
                    if (b["outcome"] != "reject"
                            or b.get("reason_code") != "adversary_fatal"):
                        raise LedgerError(
                            "S5 仅 adversary_fatal 拒绝可不消费 holdout run")
                if stage == "S6" and b["requires_completed_run"] is not True:
                    raise LedgerError("S6 verdict 必须绑定 completed challenge run")

        entry = {"trial_id": f"evidence:{kind}:{trial_id}",
                 "hypothesis_id": hypothesis_id, "stage": stage,
                 "config_hash": content_hash, "status": "evidence",
                 "evidence_kind": kind, "evidence_path": path}
        if bindings is not None:
            entry["evidence_bindings"] = bindings
        return self.append_checked(entry, _check)

    def evidence_entry(self, trial_id: str, stage: str, kind: str) -> dict | None:
        """该 trial 在该阶段的证据行（写入层保证至多一条）。"""
        out = None
        for e in self.entries():
            if (e["status"] == "evidence"
                    and e["trial_id"] == f"evidence:{kind}:{trial_id}"
                    and e["stage"] == stage
                    and e.get("evidence_kind") == kind):
                out = e
        return out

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
