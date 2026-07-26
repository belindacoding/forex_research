"""Run Artifact 与复现协议（PROJECT_SPEC.md §7.5，铁律 3/4 的引擎侧强制）。

- run_id = blake3(canonical_config ∥ data_manifest ∥ git_sha ∥ env_hash ∥ seeds)[:16]
  同样的输入必然得到同样的 run_id；seeds 不同则 run_id 不同。
- 入口强制（M3 验收硬条款）：
  * dirty working tree → 拒绝运行（RunRejected）
  * trial 的**最新** ledger 状态必须是 registered 且 config_hash /
    hypothesis_id / stage 全部匹配——一条登记只能用于一次运行
  * 重复提交同一 run_id → 拒绝并指向已有产物
- 生命周期：start_run 写入 running 行；成功提交写 completed（含 run_id）；
  失败写 failed。之后重跑必须重新登记。
- 产物完备性：meta.json / config.yaml / metrics.json / decisions / trades /
  equity / account_events 七件缺一不可，缺失即整体失败、不留产物。
- 机制化：RunContext 只能经 start_run 构造（私有 gate token）；产生
  runs/ 条目的唯一路径就是过闸路径。run_backtest() 是回测的标准入口，
  把 gate → 引擎 → 产物 → metrics → 提交串成一条不可拆的链。
- replay --verify：临时目录重跑逐文件比较；另验 meta 自洽性
  （config_hash 对得上 config.yaml 字节、env_hash 对得上 env_manifest、
  run_id 对得上四元组推导）——伪造 meta 里的 git_sha/env 必被检出。
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, Iterable

from blake3 import blake3

from engine.backtest.fills import FILL_MODEL_VERSION, Tick
from engine.ledger import TrialLedger

RUN_PROTOCOL_VERSION = "run-1.1.0"

REQUIRED_ARTIFACTS = ("config.yaml", "metrics.json", "decisions.parquet",
                      "trades.parquet", "equity.parquet",
                      "account_events.parquet")

_GATE = object()   # RunContext 的私有构造令牌：只有 start_run 持有


class RunRejected(Exception):
    pass


# ---------- 规范化与哈希 ----------

def canonical_json_bytes(obj) -> bytes:
    """键排序、紧凑分隔、禁 NaN/Inf 的规范化 JSON。float 用 Python repr
    （最短往返表示），同值必同串——无浮点歧义。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def config_hash(config: dict) -> str:
    return blake3(canonical_json_bytes(config)).hexdigest()


def file_blake3(path: Path) -> str:
    h = blake3()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- 环境与 git ----------

def git_state(repo_root: Path) -> str:
    """返回 HEAD sha；dirty working tree → RunRejected（§11 禁令 8）。"""
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root,
                         capture_output=True, text=True, check=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=repo_root,
                           capture_output=True, text=True, check=True).stdout.strip()
    if dirty:
        raise RunRejected(
            f"dirty working tree（{len(dirty.splitlines())} 个未提交变更）——"
            "先 commit 再运行（PROJECT_SPEC §11 禁令 8）")
    return sha


def env_manifest(repo_root: Path) -> dict:
    uv_lock = repo_root / "uv.lock"
    try:
        from importlib.metadata import version
        tzdata_ver = version("tzdata")
    except Exception:
        tzdata_ver = "system"          # macOS 用系统 tz database
    try:
        from importlib.metadata import version as _v
        numba_ver = _v("numba")
    except Exception:
        numba_ver = None
    return {
        "python": sys.version.split()[0],
        "os": f"{platform.system()}-{platform.release()}-{platform.machine()}",
        "uv_lock_blake3": file_blake3(uv_lock) if uv_lock.exists() else None,
        "tzdata": tzdata_ver,
        "numba": numba_ver,
        "fill_model_version": FILL_MODEL_VERSION,
        "run_protocol_version": RUN_PROTOCOL_VERSION,
    }


def make_run_id(cfg_hash: str, data_manifest_hash: str, git_sha: str,
                env_hash: str, seeds: dict) -> str:
    payload = (f"{cfg_hash}|{data_manifest_hash}|{git_sha}|{env_hash}|"
               + canonical_json_bytes(seeds).decode())
    return blake3(payload.encode()).hexdigest()[:16]


# ---------- Run 上下文 ----------

class RunContext:
    def __init__(self, run_id: str, runs_dir: Path, meta: dict,
                 ledger: TrialLedger, _gate=None) -> None:
        if _gate is not _GATE:
            raise RunRejected(
                "RunContext 不得直接构造——runs/ 产物只能经 start_run 闸门产生"
                "（铁律 3/4）")
        self.run_id = run_id
        self.runs_dir = Path(runs_dir)
        self.meta = meta
        self.ledger = ledger
        self.tmp_dir = self.runs_dir / ".tmp" / self.run_id
        self._entered = False
        self._finished = False

    @property
    def final_dir(self) -> Path:
        return self.runs_dir / self.run_id

    def __enter__(self) -> "RunContext":
        if self._entered:          # start_run 已进入；with 语句二次进入是幂等的
            return self
        self._entered = True
        if self.final_dir.exists():
            raise RunRejected(
                f"run_id {self.run_id} 已存在：{self.final_dir}——"
                "同输入必同产物，复现验证请走 replay --verify")
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True)
        return self

    def path(self, name: str) -> Path:
        return self.tmp_dir / name

    def _ledger_status(self, status: str) -> None:
        self.ledger.append({
            "trial_id": self.meta["trial_id"],
            "hypothesis_id": self.meta["hypothesis_id"],
            "stage": self.meta["stage"],
            "config_hash": self.meta["config_hash"],
            "status": status, "run_id": self.run_id})

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._finished:
            return
        self._finished = True
        if exc_type is not None:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)   # 失败不留产物
            self._ledger_status("failed")
            return
        missing = [n for n in REQUIRED_ARTIFACTS
                   if not (self.tmp_dir / n).exists()]
        if missing:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self._ledger_status("failed")
            raise RunRejected(
                f"产物不完整，拒绝封存: 缺 {missing}（§7.5 七件套缺一不可）")
        (self.tmp_dir / "meta.json").write_bytes(
            canonical_json_bytes(self.meta) + b"\n")
        self.final_dir.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.replace(self.final_dir)                  # 原子 rename
        self._ledger_status("completed")


def start_run(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
              trial_id: str, hypothesis_id: str, stage: str,
              config: dict, data_manifest_hash: str,
              partitions_read: list[str], seeds: dict | None = None) -> RunContext:
    """闸门 + run_id 派生 + 生命周期。调用方在 with 块内写产物，
    正常退出即完备性检查 + 原子落盘 + ledger completed。"""
    cfg_hash = config_hash(config)
    seeds = seeds or {}

    if not ledger.is_registered(trial_id, cfg_hash,
                                hypothesis_id=hypothesis_id, stage=stage):
        raise RunRejected(
            f"trial {trial_id!r}（config_hash={cfg_hash[:12]}…，"
            f"{hypothesis_id}/{stage}）未在 ledger 登记或登记已被消耗——"
            "每一次运行都必须有自己的登记（铁律 4）")

    sha = git_state(repo_root)                     # dirty → RunRejected
    env = env_manifest(repo_root)
    env_hash = blake3(canonical_json_bytes(env)).hexdigest()
    run_id = make_run_id(cfg_hash, data_manifest_hash, sha, env_hash, seeds)

    meta = {
        "run_id": run_id,
        "trial_id": trial_id,
        "hypothesis_id": hypothesis_id,
        "stage": stage,
        "git_sha": sha,
        "data_manifest_hash": data_manifest_hash,
        "partitions_read": sorted(partitions_read),
        "config_hash": cfg_hash,
        "env_manifest": env,
        "env_hash": env_hash,
        "seeds": seeds,
        "fill_model_version": FILL_MODEL_VERSION,
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    ctx = RunContext(run_id=run_id, runs_dir=Path(runs_dir), meta=meta,
                     ledger=ledger, _gate=_GATE)
    ctx.__enter__()
    ctx._ledger_status("running")
    (ctx.tmp_dir / "config.yaml").write_bytes(canonical_json_bytes(config) + b"\n")
    return ctx


# ---------- 标准回测入口 ----------

def run_backtest(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
                 trial_id: str, hypothesis_id: str, stage: str,
                 config: dict, data_manifest_hash: str,
                 partitions_read: list[str], seeds: dict | None,
                 engine, ticks: Iterable[Tick], strategy) -> str:
    """回测的标准入口：闸门 → 引擎 → 四件套 + metrics → 原子提交。
    绕开本入口直接跑引擎不产生 runs/ 条目——按铁律 3，没有产物的结论
    不存在。返回 run_id。"""
    from engine.backtest.artifacts import write_artifacts

    with start_run(repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
                   trial_id=trial_id, hypothesis_id=hypothesis_id, stage=stage,
                   config=config, data_manifest_hash=data_manifest_hash,
                   partitions_read=partitions_read, seeds=seeds) as ctx:
        result = engine.run(ticks, strategy)
        write_artifacts(result, ctx.tmp_dir)
        ex = result.exec_result
        metrics = {
            "n_bars": result.n_bars,
            "n_decisions": len(ex.decisions),
            "n_trades": len(ex.trades),
            "n_rejects": sum(1 for d in ex.decisions if d.action == "reject"),
            "final_balance_micro_usd": (result.equity_rows[-1][1]
                                        if result.equity_rows else None),
            "final_equity_micro_usd": (result.equity_rows[-1][2]
                                       if result.equity_rows else None),
        }
        ctx.path("metrics.json").write_bytes(canonical_json_bytes(metrics) + b"\n")
    return ctx.run_id


# ---------- replay --verify ----------

def verify_meta_consistency(run_dir: Path) -> list[str]:
    """meta 自洽性：config_hash ↔ config.yaml 字节、env_hash ↔ env_manifest、
    run_id ↔ 五元组推导。返回问题列表（空 = 自洽）。"""
    problems = []
    meta = json.loads((run_dir / "meta.json").read_text())
    cfg_bytes = (run_dir / "config.yaml").read_bytes().rstrip(b"\n")
    if blake3(cfg_bytes).hexdigest() != meta["config_hash"]:
        problems.append("config_hash 与 config.yaml 内容不符")
    env_hash = blake3(canonical_json_bytes(meta["env_manifest"])).hexdigest()
    if env_hash != meta["env_hash"]:
        problems.append("env_hash 与 env_manifest 不符")
    expect = make_run_id(meta["config_hash"], meta["data_manifest_hash"],
                         meta["git_sha"], meta["env_hash"], meta["seeds"])
    if expect != meta["run_id"]:
        problems.append("run_id 与 meta 五元组推导不符（git_sha/manifest/seeds 被改动？）")
    return problems


def replay_verify(runs_dir: Path, run_id: str,
                  rerun: Callable[[Path], None]) -> dict:
    """临时目录重跑 + 逐文件比较内容哈希 + meta 自洽性（§7.5）。
    meta.json 的 ts/trial 依定义随次变化，不参与逐字节比较，
    但其可复现字段经 verify_meta_consistency 交叉验证。"""
    original = runs_dir / run_id
    if not original.exists():
        raise RunRejected(f"run {run_id} 不存在")
    report: dict = {"run_id": run_id, "files": {}, "identical": True,
                    "meta_problems": verify_meta_consistency(original)}
    if report["meta_problems"]:
        report["identical"] = False
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rerun(tmp)
        names = sorted({p.name for p in original.iterdir() if p.is_file()}
                       | {p.name for p in tmp.iterdir() if p.is_file()})
        for name in names:
            if name == "meta.json":
                continue
            o, r = original / name, tmp / name
            oh = file_blake3(o) if o.exists() else None
            rh = file_blake3(r) if r.exists() else None
            match = oh is not None and oh == rh
            report["files"][name] = {"original": oh, "replay": rh, "match": match}
            if not match:
                report["identical"] = False
    return report
