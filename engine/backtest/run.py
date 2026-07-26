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
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from blake3 import blake3
from pydantic import BaseModel, ConfigDict, Field

from engine.backtest.fills import FILL_MODEL_VERSION
from engine.ledger import LedgerError, TrialLedger

RUN_PROTOCOL_VERSION = "run-1.2.0"

REQUIRED_ARTIFACTS = ("config.yaml", "metrics.json", "decisions.parquet",
                      "trades.parquet", "equity.parquet",
                      "account_events.parquet")

_GATE = object()   # RunContext 的私有构造令牌：只有 start_run 持有


class RunRejected(Exception):
    pass


class RunConfig(BaseModel):
    """回测配置——规范要求的 pydantic 模型（§7.5 canonical_config 的来源）。

    run_backtest 只认这份配置：engine/executor/cost 全部由它构造，
    不接受预构造对象——config.yaml 声称的就是实际执行的。策略代码
    由 git_sha 绑定，策略参数在 strategy_params；引擎/成交/成本语义
    版本自动写入并进 config hash。
    """
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    timeframe_ms: int = 60_000
    hist_len: int = 500
    vol_window: int = 20
    usd_per_r: float
    balance_usd: float
    leverage: float
    commission_per_side_usd_per_lot: float
    slippage_k: dict[str, float] = Field(
        default_factory=lambda: {"market": 0.0, "stop": 0.0})
    strategy_name: str            # "package.module:factory" 可导入路径
    strategy_params: dict = Field(default_factory=dict)
    fill_model_version: str = FILL_MODEL_VERSION

    def canonical(self) -> dict:
        return json.loads(self.model_dump_json())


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
        # tmp 目录带唯一后缀：并发竞争同一 run_id 时互不覆盖，
        # 不会产生"A 的 meta + B 的业务文件"（Codex 三审 2026-07-25）
        self.tmp_dir = self.runs_dir / ".tmp" / f"{self.run_id}-{uuid.uuid4().hex[:8]}"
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

    def _fail_cleanup(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        try:
            self._ledger_status("failed")
        except LedgerError:
            pass          # ledger 本身出问题时不再叠加异常，tmp 已清理

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._finished:
            return
        if exc_type is not None:
            self._finished = True
            self._fail_cleanup()                              # 失败不留产物
            return
        try:
            # 完备性：必须是非空常规文件（目录/空文件不能冒充产物）
            missing = [n for n in REQUIRED_ARTIFACTS
                       if not (self.tmp_dir / n).is_file()
                       or (self.tmp_dir / n).stat().st_size == 0]
            if missing:
                raise RunRejected(
                    f"产物不完整，拒绝封存: 缺/空 {missing}（§7.5 缺一不可）")
            (self.tmp_dir / "meta.json").write_bytes(
                canonical_json_bytes(self.meta) + b"\n")
            self.final_dir.parent.mkdir(parents=True, exist_ok=True)
            if self.final_dir.exists():                       # 并发竞争败者
                raise RunRejected(f"run_id {self.run_id} 已存在（并发竞争）")
            self.tmp_dir.replace(self.final_dir)              # 原子 rename
        except BaseException:
            self._finished = True
            self._fail_cleanup()                              # meta/rename 失败同样原子
            raise
        try:
            self._ledger_status("completed")
        except BaseException:
            # 产物已落盘但 ledger 写不进 completed——回滚产物，保持
            # "completed 行 ↔ 产物存在" 的不变式
            shutil.rmtree(self.final_dir, ignore_errors=True)
            self._finished = True
            raise
        self._finished = True


def start_run(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
              trial_id: str, hypothesis_id: str, stage: str,
              config: dict, data_manifest_hash: str,
              partitions_read: list[str], seeds: dict | None = None) -> RunContext:
    """闸门 + run_id 派生 + 生命周期。调用方在 with 块内写产物，
    正常退出即完备性检查 + 原子落盘 + ledger completed。
    登记的检查与消费（写 running 行）在 ledger 的同一把排他锁内原子完成
    ——并发时一条登记只能启动一个 run（Codex 三审 2026-07-25）。"""
    cfg_hash = config_hash(config)
    seeds = seeds or {}

    sha = git_state(repo_root)                     # dirty → RunRejected
    env = env_manifest(repo_root)
    env_hash = blake3(canonical_json_bytes(env)).hexdigest()
    run_id = make_run_id(cfg_hash, data_manifest_hash, sha, env_hash, seeds)

    try:
        ledger.consume_registration(
            trial_id=trial_id, config_hash=cfg_hash,
            hypothesis_id=hypothesis_id, stage=stage, run_id=run_id)
    except LedgerError as e:
        raise RunRejected(f"{e}（铁律 4：每一次运行都必须有自己的登记）") from e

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
    # running 行已由 consume_registration 在锁内写入
    (ctx.tmp_dir / "config.yaml").write_bytes(canonical_json_bytes(config) + b"\n")
    return ctx


# ---------- 标准回测入口 ----------

def resolve_factory(path: str) -> Callable:
    """'package.module:attr' → 可调用工厂。策略代码本身由 git_sha 绑定。"""
    import importlib
    mod_name, _, attr = path.partition(":")
    if not attr:
        raise RunRejected(f"strategy_name 须为 'module:factory' 形式: {path!r}")
    return getattr(importlib.import_module(mod_name), attr)


def _load_ticks_bound(repo_root: Path, partitions: list[str]) -> tuple[list, str]:
    """从 manifest 绑定的数据分区加载 tick：
    - data_manifest_hash 取自 data/manifest.json 本体（不接受调用方口头声明）
    - 每个分区必须在 manifest 中登记，且当前文件 blake3 与 manifest 一致
      ——partitions_read 因此就是 ticks 的真实来源（Codex 三审 2026-07-25）。"""
    import polars as pl
    from engine.backtest.fills import Tick

    manifest_path = repo_root / "data" / "manifest.json"
    if not manifest_path.exists():
        raise RunRejected("data/manifest.json 不存在——数据未登记不得回测")
    manifest = json.loads(manifest_path.read_text())
    ticks: list[Tick] = []
    for part in sorted(partitions):
        entry = manifest["files"].get(part)
        if entry is None:
            raise RunRejected(f"分区 {part!r} 未在 manifest 登记")
        fpath = repo_root / "data" / part
        if file_blake3(fpath) != entry["blake3"]:
            raise RunRejected(f"分区 {part!r} 内容与 manifest 哈希不符——数据被改动")
        df = pl.read_parquet(fpath, columns=["ts_utc_ms", "bid", "ask"])
        ticks.extend(Tick(t, b, a) for t, b, a in df.iter_rows())
    ticks.sort(key=lambda t: t.ts_utc_ms)
    return ticks, manifest["manifest_hash"]


def _build_engine(repo_root: Path, cfg: RunConfig):
    """engine/executor/cost 全部由 RunConfig 构造——config.yaml 声称的
    就是实际执行的，不接受预构造对象。"""
    from engine.backtest.engine import BacktestEngine
    from engine.backtest.fills import AccountConfig, RiskConfig, TickExecutor
    from engine.clock import load_symbol_clock
    from engine.cost import CostConfig, CostModel
    from engine.registry import load_symbol

    spec = load_symbol(repo_root / "symbols" / f"{cfg.symbol}.yaml")
    cost = CostModel(
        CostConfig(commission_per_side_usd_per_lot=cfg.commission_per_side_usd_per_lot,
                   slippage_k=dict(cfg.slippage_k)),
        swap=spec.swap, tick_value=spec.tick_value, tick_size=spec.tick_size)
    account = AccountConfig(balance_usd=cfg.balance_usd, leverage=cfg.leverage)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=cfg.usd_per_r), account)
    return BacktestEngine(symbol=cfg.symbol, executor=executor, account=account,
                          clock=load_symbol_clock(cfg.symbol),
                          timeframe_ms=cfg.timeframe_ms, hist_len=cfg.hist_len,
                          vol_window=cfg.vol_window)


def run_backtest(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
                 trial_id: str, hypothesis_id: str, stage: str,
                 config: RunConfig, partitions: list[str],
                 seeds: dict | None = None,
                 strategy_factory: Callable | None = None) -> str:
    """回测的标准入口：闸门 → 由 config 构造引擎 → manifest 绑定的数据 →
    四件套 + metrics → 原子提交。engine/strategy/ticks 均由 config 与
    manifest 派生，不接受外部注入——消除"config 声称 A、实际执行 B"。
    strategy_factory 仅接受 params（无数据通道）；缺省从
    config.strategy_name 导入。绕开本入口直接跑引擎不产生 runs/ 条目
    ——按铁律 3，没有产物的结论不存在。返回 run_id。"""
    from engine.backtest.artifacts import write_artifacts

    if not isinstance(config, RunConfig):
        raise RunRejected("config 必须是 RunConfig（pydantic）实例")
    factory = strategy_factory or resolve_factory(config.strategy_name)
    ticks, data_manifest_hash = _load_ticks_bound(repo_root, partitions)
    engine = _build_engine(repo_root, config)
    strategy = factory(config.strategy_params)     # 工厂只见参数，不见数据

    with start_run(repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
                   trial_id=trial_id, hypothesis_id=hypothesis_id, stage=stage,
                   config=config.canonical(), data_manifest_hash=data_manifest_hash,
                   partitions_read=partitions, seeds=seeds) as ctx:
        result = engine.run(ticks, strategy)
        write_artifacts(result, ctx.tmp_dir)
        ctx.path("metrics.json").write_bytes(
            canonical_json_bytes(_metrics_dict(result)) + b"\n")
    return ctx.run_id


def _metrics_dict(result) -> dict:
    ex = result.exec_result
    return {
        "n_bars": result.n_bars,
        "n_decisions": len(ex.decisions),
        "n_trades": len(ex.trades),
        "n_rejects": sum(1 for d in ex.decisions if d.action == "reject"),
        "final_balance_micro_usd": (result.equity_rows[-1][1]
                                    if result.equity_rows else None),
        "final_equity_micro_usd": (result.equity_rows[-1][2]
                                   if result.equity_rows else None),
    }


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
                  rerun: Callable[[Path], None],
                  ledger: TrialLedger | None = None) -> dict:
    """临时目录重跑 + 逐文件比较内容哈希 + meta 自洽性（§7.5）。
    meta.json 的 ts/trial 依定义随次变化，不参与逐字节比较，但：
    - meta["run_id"] 必须等于目录名/查询参数（协同伪造 git_sha + 重算
      run_id 而保留旧目录名 → 检出，Codex 三审 2026-07-25）
    - 传入 ledger 时另验：该 run_id 有 completed 行（外部绑定）。"""
    original = runs_dir / run_id
    if not original.exists():
        raise RunRejected(f"run {run_id} 不存在")
    problems = verify_meta_consistency(original)
    meta = json.loads((original / "meta.json").read_text())
    if meta.get("run_id") != run_id:
        problems.append(
            f"meta.run_id={meta.get('run_id')!r} 与目录名/查询 {run_id!r} 不符")
    if ledger is not None:
        ok = any(e.get("run_id") == run_id and e["status"] == "completed"
                 for e in ledger.entries())
        if not ok:
            problems.append("ledger 中没有该 run_id 的 completed 行")
    report: dict = {"run_id": run_id, "files": {}, "identical": True,
                    "meta_problems": problems}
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
