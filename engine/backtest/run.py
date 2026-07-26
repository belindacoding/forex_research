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
import math
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, Iterator

from blake3 import blake3
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.backtest.fills import FILL_MODEL_VERSION
from engine.ledger import LedgerError, TrialLedger

RUN_PROTOCOL_VERSION = "run-1.9.0"   # 1.9.0: S5 adversary + typed verdict 迁移
                                      # 1.8.0: tick 分区必须匹配 config.symbol
                                      # 1.7.0: S5 必须使用非空纯 holdout tick 集
                                      # 1.6.0: 证据先登记且单次；S5 holdout
                                      # 使用权在 ledger 锁内原子消费
                                      # 1.5.0: 阶段证据绑定 hypothesis /
                                      # manifest / partitions / run seed 身份；
                                      # 数据读取前 holdout fail-closed
                                      # 1.4.0: 状态机查询 + S3/S4/S5 证据闸门
                                      # + holdout 分区锁 + S2 screen 产物集
                                      # 1.3.0: stage 进 run_id、TOCTOU 消除、
                                      # seeds 时序契约、产物 schema 校验

# 回测阶段（S3/S4/S5）产物七件套；S2 screen 产物三件套（无交易模拟，§4）
REQUIRED_ARTIFACTS = ("config.yaml", "metrics.json", "decisions.parquet",
                      "trades.parquet", "equity.parquet",
                      "account_events.parquet")
REQUIRED_ARTIFACTS_SCREEN = ("config.yaml", "metrics.json", "screen.parquet")
REQUIRED_ARTIFACTS_CHALLENGE = ("config.yaml", "metrics.json", "challenge.json")


def required_artifacts_for(stage: str) -> tuple[str, ...]:
    if stage == "S2":
        return REQUIRED_ARTIFACTS_SCREEN
    if stage == "S6":
        return REQUIRED_ARTIFACTS_CHALLENGE
    return REQUIRED_ARTIFACTS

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
    timeframe_ms: int = Field(default=60_000, ge=1_000)
    hist_len: int = Field(default=500, ge=1)
    vol_window: int = Field(default=20, ge=1)
    usd_per_r: float = Field(gt=0)
    balance_usd: float = Field(gt=0)
    leverage: float = Field(gt=0)
    commission_per_side_usd_per_lot: float = Field(ge=0)
    slippage_k: dict[str, float] = Field(
        default_factory=lambda: {"market": 0.0, "stop": 0.0})
    strategy_name: str            # "package.module:factory" 可导入路径
    strategy_params: dict = Field(default_factory=dict)
    # 宏观特征（M5 runner 统一重建，§7.4/m5-backlog 2）：特征名 →
    # manifest 登记的宏观分区键（curated/macro/...）。runner 按
    # available_at ≤ bar_ts 构造 as-of 序列注入 ctx.features——策略
    # 代码没有 raw 全量数据入口
    features: dict[str, str] = Field(default_factory=dict)
    # account_events 粒度（M5，m5-backlog 4）：events = M4 五类行；
    # tick = 持仓期间每 tick 落行（行数评估见 tools/bench_engine.py）
    account_events_granularity: str = Field(default="events")
    fill_model_version: str = FILL_MODEL_VERSION

    @field_validator("usd_per_r", "balance_usd", "leverage",
                     "commission_per_side_usd_per_lot")
    @classmethod
    def _finite(cls, v: float) -> float:
        # NaN 能绕过 gt/ge 比较，且 canonical 序列化会失真——显式拒绝
        # （Codex 四审 2026-07-25）
        if not math.isfinite(v):
            raise ValueError(f"必须为有限数: {v!r}")
        return v

    @field_validator("slippage_k")
    @classmethod
    def _v_slippage(cls, v: dict) -> dict:
        if set(v) != {"market", "stop"}:
            raise ValueError(f"slippage_k 必须恰含 market 与 stop: {sorted(v)}")
        if any(not math.isfinite(x) or x < 0 for x in v.values()):
            raise ValueError("slippage_k 值必须为非负有限数")
        return dict(v)

    @field_validator("strategy_params")
    @classmethod
    def _v_params(cls, v: dict) -> dict:
        return validate_params_tree(v, "strategy_params")

    @field_validator("features")
    @classmethod
    def _v_features(cls, v: dict) -> dict:
        for k, part in v.items():
            if not isinstance(k, str) or not k:
                raise ValueError(f"特征名必须为非空 str: {k!r}")
            if not isinstance(part, str) or not part.startswith("curated/macro/"):
                raise ValueError(
                    f"特征 {k!r} 的数据源必须是 curated/macro/ 分区键: {part!r}"
                    "（宏观特征只能来自三时间戳契约数据，§7.4）")
        return dict(v)

    @field_validator("account_events_granularity")
    @classmethod
    def _v_gran(cls, v: str) -> str:
        if v not in ("events", "tick"):
            raise ValueError(
                f"account_events_granularity 必须是 events|tick: {v!r}")
        return v

    @field_validator("fill_model_version")
    @classmethod
    def _v_fmv(cls, v: str) -> str:
        if v != FILL_MODEL_VERSION:
            raise ValueError(
                f"fill_model_version 不可伪造: {v!r} != {FILL_MODEL_VERSION}"
                "（该字段由引擎声明，仅为进入 config hash 而存在）")
        return v

    def canonical(self) -> dict:
        return json.loads(self.model_dump_json())


# ---------- 规范化与哈希 ----------

def validate_params_tree(v: dict, label: str) -> dict:
    """递归校验：只允许 JSON 标量/列表/字典，float 必须有限——嵌套
    NaN 会被 canonical 序列化成 null，造成同 run_id 不同执行
    （Codex 五审 2026-07-25）。经 canonical 往返返回新副本（深隔离）。"""
    def walk(x, path):
        if isinstance(x, bool) or x is None or isinstance(x, (str, int)):
            return
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"{label}{path} 非有限数: {x!r}")
            return
        if isinstance(x, list):
            for i, e in enumerate(x):
                walk(e, f"{path}[{i}]")
            return
        if isinstance(x, dict):
            for k, e in x.items():
                if not isinstance(k, str):
                    raise ValueError(f"{label}{path} 键必须为 str: {k!r}")
                walk(e, f"{path}.{k}")
            return
        raise ValueError(f"{label}{path} 类型不可序列化: {type(x)}")
    walk(v, "")
    return json.loads(canonical_json_bytes(v))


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

# runtime 独占路径（§2 角色矩阵）：引擎在运行中必然写它们（消费登记写
# trials.jsonl/.head，产物进 runs/）——不算 dirty；HEAD 与源码改动照常拦
_RUNTIME_OWNED_PREFIXES = ("ledger/", "runs/")


def git_state(repo_root: Path) -> str:
    """返回 HEAD sha；dirty working tree → RunRejected（§11 禁令 8）。
    runtime 独占路径（ledger/、runs/）的变更不计——否则官方 CLI 自己
    写入的登记会把每次 run 判为 dirty（人工裁定 2026-07-25 A′ 第 1 项）。"""
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root,
                         capture_output=True, text=True, check=True).stdout.strip()
    porcelain = subprocess.run(["git", "status", "--porcelain"], cwd=repo_root,
                               capture_output=True, text=True, check=True).stdout
    dirty = []
    for line in porcelain.splitlines():
        p = line[3:].split(" -> ")[-1].strip().strip('"')
        if not p.startswith(_RUNTIME_OWNED_PREFIXES):
            dirty.append(line)
    if dirty:
        raise RunRejected(
            f"dirty working tree（{len(dirty)} 个未提交变更）——"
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
        # M5：每个语义模块带版本号进 env_hash → run_id（契约延续）
        "engine_version": _engine_version(),
        "pipeline_version": _pipeline_version(),
        "stats_versions": _stats_versions(),
    }


def _engine_version() -> str:
    from engine.backtest.engine import ENGINE_VERSION
    return ENGINE_VERSION


def _pipeline_version() -> str:
    from engine.pipeline.state import PIPELINE_VERSION
    return PIPELINE_VERSION


def _stats_versions() -> dict:
    from engine.stats.dsr import STATS_DSR_VERSION
    from engine.stats.holdout import STATS_HOLDOUT_VERSION
    from engine.stats.s2 import STATS_S2_VERSION
    from engine.stats.walkforward import STATS_WF_VERSION
    return {"dsr": STATS_DSR_VERSION, "walkforward": STATS_WF_VERSION,
            "holdout": STATS_HOLDOUT_VERSION, "s2": STATS_S2_VERSION}


def make_run_id(cfg_hash: str, data_manifest_hash: str, git_sha: str,
                env_hash: str, seeds: dict, partitions: list[str],
                stage: str) -> str:
    """run 身份 = config ∥ manifest ∥ git ∥ env ∥ seeds ∥ 实际分区集合 ∥
    stage——同一配置在不同阶段是不同的 run（Codex 五审 2026-07-25）。"""
    payload = (f"{cfg_hash}|{data_manifest_hash}|{git_sha}|{env_hash}|"
               + canonical_json_bytes(seeds).decode() + "|"
               + canonical_json_bytes(sorted(partitions)).decode()
               + f"|{stage}")
    return blake3(payload.encode()).hexdigest()[:16]


def validate_seeds(seeds: dict) -> None:
    """seed 键**与值域**校验必须发生在消费登记之前——numpy 的
    ValueError（如 -1 越界）若发生在施种时，登记已被消费、trial 永久
    停在 running（人工裁定 2026-07-25 A′ 第 2 项）。统一 uint32 值域。"""
    allowed = {"python", "numpy"}
    unknown = set(seeds) - allowed
    if unknown:
        raise RunRejected(f"未知随机源 {sorted(unknown)}——无法保证其确定性，"
                          f"支持: {sorted(allowed)}")
    for k, v in seeds.items():
        if isinstance(v, bool) or not isinstance(v, int):
            raise RunRejected(f"seed {k!r} 必须为整数: {v!r}")
        if not (0 <= v < 2 ** 32):
            raise RunRejected(f"seed {k!r} 超出 uint32 值域 [0, 2^32): {v}")


def apply_seeds(seeds: dict, run_id: str) -> dict:
    """把 seeds 真实施加到随机源（不只是身份标签）。未显式给种子的源
    也用 run_id 派生的确定值播种——同一 run 身份必然同一随机序列。
    返回实际生效的种子（进 meta）。

    施加时点契约：必须早于策略构造与任何引擎活动（start_run 内部保证；
    replay 侧由 CLI 在重跑前施加）。已知边界：numpy 的
    default_rng() 无参构造不受全局种子控制——策略随机性必须来自
    random 模块或 np.random.* 传统全局接口，写入策略编写规范。"""
    import random
    validate_seeds(seeds)
    derived = int(run_id, 16)
    effective = {"python": int(seeds.get("python", derived & 0x7FFFFFFF)),
                 "numpy": int(seeds.get("numpy", (derived >> 16) & 0x7FFFFFFF))}
    random.seed(effective["python"])
    try:
        import numpy as np
        np.random.seed(effective["numpy"])
    except ImportError:
        pass
    return effective


# ---------- Run 上下文 ----------

class RunContext:
    def __init__(self, run_id: str, runs_dir: Path, meta: dict,
                 ledger: TrialLedger, _gate=None,
                 repo_root: Path | None = None) -> None:
        if _gate is not _GATE:
            raise RunRejected(
                "RunContext 不得直接构造——runs/ 产物只能经 start_run 闸门产生"
                "（铁律 3/4）")
        self.run_id = run_id
        self.runs_dir = Path(runs_dir)
        self.meta = meta
        self.ledger = ledger
        self.repo_root = Path(repo_root) if repo_root is not None else None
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

    def _validate_artifact_formats(self) -> None:
        """格式 + schema 校验：parquet 列名**与 dtype** 必须与 §7.3.9 契约
        一致（只比列名时五列全写成 Utf8 也能 completed——M4 四审），
        metrics 必含关键键；account_events 另验非空、无 null、严格时序
        与开局基准行契约。S2 screen 产物走独立校验（无交易模拟，§4）。"""
        import polars as pl

        if self.meta["stage"] == "S6":
            for name in REQUIRED_ARTIFACTS_CHALLENGE:
                p = self.tmp_dir / name
                try:
                    doc = json.loads(p.read_text())
                    if name == "metrics.json":
                        need = {"joint_pass_rate", "max_breach_rate",
                                "risk_frequency_config"}
                        if not need <= set(doc):
                            raise ValueError(
                                f"S6 metrics 缺关键键: {need - set(doc)}")
                    elif name == "challenge.json":
                        if "phases" not in doc or "joint_pass_rate" not in doc:
                            raise ValueError("challenge report 缺 phases/joint_pass_rate")
                except Exception as e:
                    raise RunRejected(f"产物 {name} 校验失败: {e}") from e
            return

        if self.meta["stage"] == "S2":
            for name in REQUIRED_ARTIFACTS_SCREEN:
                p = self.tmp_dir / name
                try:
                    if name == "screen.parquet":
                        if pl.read_parquet(p).height == 0:
                            raise ValueError("screen 表为空——零行分析不是结论")
                    elif name == "metrics.json":
                        m = json.loads(p.read_text())
                        if "n_rows" not in m:
                            raise ValueError("S2 metrics 缺关键键: n_rows")
                    else:
                        json.loads(p.read_text())
                except RunRejected:
                    raise
                except Exception as e:
                    raise RunRejected(f"产物 {name} 校验失败: {e}") from e
            return

        from engine.backtest.artifacts import (_ACCT_SCHEMA, _DEC_SCHEMA,
                                               _EQ_SCHEMA, _TRD_SCHEMA)
        expected_schema = {
            "decisions.parquet": dict(_DEC_SCHEMA),
            "trades.parquet": dict(_TRD_SCHEMA),
            "equity.parquet": dict(_EQ_SCHEMA),
            # M4 三审：account_events = 五列事件路径（含 open_fill_count /
            # open_position_count），与 equity 分化
            "account_events.parquet": dict(_ACCT_SCHEMA),
        }
        for name in REQUIRED_ARTIFACTS:
            p = self.tmp_dir / name
            try:
                if name.endswith(".parquet"):
                    schema = dict(pl.read_parquet_schema(p))
                    if schema != expected_schema[name]:
                        raise ValueError(
                            f"列/类型不符: {schema} != {expected_schema[name]}")
                    if name == "account_events.parquet":
                        df = pl.read_parquet(p)
                        if df.height == 0:
                            raise ValueError(
                                "account_events 为空——至少需开局基准行")
                        if any(df[c].null_count() for c in df.columns):
                            raise ValueError("account_events 含 null")
                        d = df["ts_utc_ms"].diff().slice(1)
                        if d.len() and not (d > 0).all():
                            raise ValueError("account_events ts 非严格递增")
                        r0 = df.row(0)
                        if r0[3] != 0 or r0[4] != 0 or r0[1] != r0[2]:
                            raise ValueError(
                                "account_events 首行不是开局基准行"
                                "（需 fills=0、pos=0、balance==equity）")
                elif name == "metrics.json":
                    m = json.loads(p.read_text())
                    need = {"n_bars", "n_decisions", "n_trades"}
                    if not need <= set(m):
                        raise ValueError(f"metrics 缺关键键: {need - set(m)}")
                else:
                    json.loads(p.read_text())     # config.yaml 是规范化 JSON
            except RunRejected:
                raise
            except Exception as e:
                raise RunRejected(f"产物 {name} 校验失败: {e}") from e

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
            # 完备性：非空常规文件 + 格式可解析（文本冒充 parquet、坏 JSON
            # 都不能 completed——Codex 四审 2026-07-25）。产物集按 stage
            # 取（S2 screen 三件套，回测七件套——M5）
            missing = [n for n in required_artifacts_for(self.meta["stage"])
                       if not (self.tmp_dir / n).is_file()
                       or (self.tmp_dir / n).stat().st_size == 0]
            if missing:
                raise RunRejected(
                    f"产物不完整，拒绝封存: 缺/空 {missing}（§7.5 缺一不可）")
            self._validate_artifact_formats()
            # 提交前复验代码状态：运行期间 tree 变脏/换 commit 则产物的
            # git_sha 不再可信（Codex 五审 2026-07-25；git_state 本身
            # 会对 dirty 抛 RunRejected）
            if self.repo_root is not None:
                sha_now = git_state(self.repo_root)
                if sha_now != self.meta["git_sha"]:
                    raise RunRejected(
                        f"运行期间 HEAD 变化: {self.meta['git_sha'][:10]} → "
                        f"{sha_now[:10]}——产物溯源失效")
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
    登记的检查与消费（写 running 行）在 ledger 的同一把排他锁内原子完成；
    重复 run 在**消费前**拒绝——否则新登记会永久停在 running
    （Codex 四审 2026-07-25）。

    M5（run-1.7.0）：stage 白名单从字符串集合升级为**状态机查询** +
    阶段前置证据闸门（S3 向量化证据 / S4 paranoid 报告 / S5 holdout
    解锁）+ holdout 分区锁——全部在消费登记之前，fail-closed。"""
    from engine.pipeline.gates import (GateRejected, check_holdout_partitions,
                                       check_stage_entry)

    cfg_hash = config_hash(config)
    seeds = seeds or {}
    validate_seeds(seeds)                          # 键+值域，消费登记之前

    sha = git_state(repo_root)                     # dirty → RunRejected
    env = env_manifest(repo_root)
    env_hash = blake3(canonical_json_bytes(env)).hexdigest()
    run_id = make_run_id(cfg_hash, data_manifest_hash, sha, env_hash, seeds,
                         list(partitions_read), stage)
    try:
        gate_extra = check_stage_entry(
            stage=stage, hypothesis_id=hypothesis_id, trial_id=trial_id,
            ledger=ledger, runs_dir=Path(runs_dir), git_sha=sha,
            config_hash=cfg_hash, data_manifest_hash=data_manifest_hash,
            partitions=list(partitions_read), run_seed_key=run_id)
        manifest_path = Path(repo_root) / "data" / "manifest.json"
        if manifest_path.exists():
            check_holdout_partitions(
                stage=stage, partitions=list(partitions_read),
                manifest=json.loads(manifest_path.read_text()),
                hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e

    if (Path(runs_dir) / run_id).exists():         # 消费登记之前查重
        raise RunRejected(
            f"run_id {run_id} 已存在：{Path(runs_dir) / run_id}——"
            "同输入必同产物，复现验证请走 replay --verify")

    try:
        ledger.consume_registration(
            trial_id=trial_id, config_hash=cfg_hash,
            hypothesis_id=hypothesis_id, stage=stage, run_id=run_id)
    except LedgerError as e:
        raise RunRejected(f"{e}（铁律 4：每一次运行都必须有自己的登记）") from e

    effective_seeds = apply_seeds(seeds, run_id)   # 真实施加随机源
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
        "effective_seeds": effective_seeds,
        "fill_model_version": FILL_MODEL_VERSION,
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        **{f"gate_{k}": v for k, v in gate_extra.items()},
    }
    ctx = RunContext(run_id=run_id, runs_dir=Path(runs_dir), meta=meta,
                     ledger=ledger, _gate=_GATE, repo_root=repo_root)
    try:
        ctx.__enter__()
        # running 行已由 consume_registration 在锁内写入
        (ctx.tmp_dir / "config.yaml").write_bytes(
            canonical_json_bytes(config) + b"\n")
    except BaseException:
        # 登记已被消费但 run 未能启动——补记 failed，不留悬空 running
        ctx._fail_cleanup()
        raise
    return ctx


# ---------- 标准回测入口 ----------

def resolve_factory(path: str, repo_root: Path | None = None) -> Callable:
    """'package.module:attr' → 可调用工厂。给定 repo_root 时强制模块文件
    位于仓库内——仓库外代码不受记录的 git_sha 约束，不得作为策略来源
    （Codex 五审 2026-07-25）；并在 **import 之前**做策略编写契约静态
    检查（随机性施种源、无文件/raw 数据入口——m5-backlog 4）。"""
    import importlib
    import importlib.util
    mod_name, _, attr = path.partition(":")
    if not attr:
        raise RunRejected(f"strategy_name 须为 'module:factory' 形式: {path!r}")
    if repo_root is not None:
        spec = importlib.util.find_spec(mod_name)
        mod_file = spec.origin if spec is not None else None
        if mod_file is None or not Path(mod_file).resolve().is_relative_to(
                Path(repo_root).resolve()):
            raise RunRejected(
                f"策略模块 {mod_name!r}（{mod_file}）不在仓库内——"
                "策略代码必须受 git_sha 约束")
        from engine.pipeline.contract_check import (ContractViolation,
                                                    check_strategy_source)
        try:
            check_strategy_source(Path(mod_file))
        except ContractViolation as e:
            raise RunRejected(str(e)) from e
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr)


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
    ordered = sorted(partitions)                 # 分区路径含年月，字典序=时间序
    for part in ordered:
        entry = manifest["files"].get(part)
        if entry is None:
            raise RunRejected(f"分区 {part!r} 未在 manifest 登记")

    def tick_stream():
        # 逐分区流式产出（一次只驻留一个月），不做全量物化排序——
        # 分区内乱序/分区间重叠由引擎的单调性强制暴露。哈希校验与解析
        # 作用于**同一份字节**（读入内存后先验后用），消除"检查后文件
        # 被替换"的 TOCTOU（Codex 五审 2026-07-25）。
        import io
        for part in ordered:
            raw = (repo_root / "data" / part).read_bytes()
            if blake3(raw).hexdigest() != manifest["files"][part]["blake3"]:
                raise RunRejected(
                    f"分区 {part!r} 读取时与 manifest 哈希不符——数据被改动")
            df = pl.read_parquet(io.BytesIO(raw),
                                 columns=["ts_utc_ms", "bid", "ask"])
            del raw
            for t, b, a in df.iter_rows():
                yield Tick(t, b, a)

    return tick_stream(), manifest["manifest_hash"]


def validate_tick_partitions(partitions: list[str], symbol: str) -> None:
    """行情入口必须是非空且全部属于 config 声明的 symbol。

    只做 manifest 哈希绑定仍可能把 EURUSD tick 喂给 XAUUSD 的 registry /
    tick value / trading hours，得到形式可复现但经济语义完全错误的产物。
    """
    if not partitions:
        raise RunRejected("tick partitions 不得为空")
    if len(set(partitions)) != len(partitions):
        raise RunRejected(
            "tick partitions 含重复项——重复读取会双重计算行情")
    prefix = f"curated/ticks/{symbol}/"
    bad = [p for p in partitions if not p.startswith(prefix)]
    if bad:
        raise RunRejected(
            f"tick 分区与 config.symbol={symbol!r} 不符: {sorted(bad)}")


def _iter_tick_frames_bound(
        repo_root: Path, partitions: list[str],
        columns: list[str] | None = None) -> Iterator[tuple[str, object]]:
    """逐分区读取 manifest 绑定的 tick DataFrame。

    每次只驻留一个分区；哈希校验与 parquet 解析作用于同一份字节。该接口
    供 paranoid 的列式序列化通道使用，避免先构造全窗口 Python ``Tick``
    列表。返回的 DataFrame 不得跨迭代长期缓存。
    """
    import io

    import polars as pl

    manifest_path = Path(repo_root) / "data" / "manifest.json"
    if not manifest_path.exists():
        raise RunRejected("data/manifest.json 不存在——数据未登记不得读取")
    manifest = json.loads(manifest_path.read_text())
    for part in sorted(partitions):
        entry = manifest.get("files", {}).get(part)
        if entry is None:
            raise RunRejected(f"分区 {part!r} 未在 manifest 登记")
        raw = (Path(repo_root) / "data" / part).read_bytes()
        if blake3(raw).hexdigest() != entry["blake3"]:
            raise RunRejected(
                f"分区 {part!r} 内容与 manifest 哈希不符——数据被改动")
        df = pl.read_parquet(io.BytesIO(raw), columns=columns)
        del raw
        yield part, df


def _load_macro_bound(repo_root: Path,
                      features: dict[str, str]) -> tuple[dict, list[str]]:
    """特征名 → manifest 绑定的宏观三时间戳 frame（与 tick 同等强度：
    分区必须登记且内容哈希一致、契约列齐全）。返回 (frames, 分区键列表)
    ——宏观分区进 partitions_read，run_id 覆盖全部数据输入（M5）。"""
    import io

    import polars as pl

    from engine.data.macro import validate_macro_frame

    if not features:
        return {}, []
    manifest_path = repo_root / "data" / "manifest.json"
    if not manifest_path.exists():
        raise RunRejected("data/manifest.json 不存在——数据未登记不得回测")
    manifest = json.loads(manifest_path.read_text())
    frames: dict = {}
    parts: list[str] = []
    for name in sorted(features):
        part = features[name]
        entry = manifest["files"].get(part)
        if entry is None:
            raise RunRejected(f"宏观分区 {part!r} 未在 manifest 登记")
        raw = (repo_root / "data" / part).read_bytes()
        if blake3(raw).hexdigest() != entry["blake3"]:
            raise RunRejected(
                f"宏观分区 {part!r} 内容与 manifest 哈希不符——数据被改动")
        df = pl.read_parquet(io.BytesIO(raw))
        try:
            validate_macro_frame(df)
        except ValueError as e:
            raise RunRejected(f"宏观分区 {part!r} 违反三时间戳契约: {e}") from e
        frames[name] = df
        if part not in parts:
            parts.append(part)
    return frames, parts


def macro_series_from_frames(frames: dict) -> dict:
    """三时间戳 frame → point-in-time 状态序列。

    t 时刻先在 ``available_at <= t`` 的记录中选择最新 ``event_time``，
    再取该事件当时可得的最新 vintage。不能简单取最后发布的一行：旧事件
    的晚到修订不得覆盖已经发布的更新事件。
    """
    import numpy as np

    out = {}
    for name, df in frames.items():
        s = df.sort(
            ["available_at", "event_time", "ingested_at", "vintage"])
        avail_out: list[int] = []
        values_out: list[float] = []
        newest_event: int | None = None
        for available_at, event_time, _, _, value in s.select(
                ["available_at", "event_time", "ingested_at", "vintage",
                 "value"]).iter_rows():
            event_time = int(event_time)
            if newest_event is None or event_time > newest_event:
                newest_event = event_time
            elif event_time < newest_event:
                continue
            # 同一最新事件的后续 vintage 更新状态；同 available_at 多行时
            # 排序保证最新 event/vintage 位于最后，searchsorted(right) 取它。
            avail_out.append(int(available_at))
            values_out.append(float(value))
        out[name] = (np.asarray(avail_out, dtype=np.int64),
                     np.asarray(values_out, dtype=np.float64))
    return out


def _build_engine(repo_root: Path, cfg: RunConfig, feature_frames: dict | None = None):
    """engine/executor/cost 全部由 RunConfig 构造——config.yaml 声称的
    就是实际执行的，不接受预构造对象。feature_frames 仅供 paranoid
    子进程注入**已截断**的宏观数据（序列化通道）；缺省从 manifest
    绑定加载。"""
    from engine.backtest.engine import BacktestEngine
    from engine.backtest.fills import AccountConfig, RiskConfig, TickExecutor
    from engine.clock import load_symbol_clock
    from engine.cost import CostConfig, CostModel
    from engine.registry import load_symbol

    if feature_frames is None:
        feature_frames, _ = _load_macro_bound(repo_root, cfg.features)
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
                          vol_window=cfg.vol_window,
                          feature_series=macro_series_from_frames(feature_frames),
                          account_events_granularity=cfg.account_events_granularity)


def run_backtest(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
                 trial_id: str, hypothesis_id: str, stage: str,
                 config: RunConfig, partitions: list[str],
                 seeds: dict | None = None,
                 ) -> str:
    """回测的标准入口：闸门 → 由 config 构造引擎 → manifest 绑定的数据 →
    四件套 + metrics → 原子提交。engine/strategy/ticks 均由 config 与
    manifest 派生，**没有任何注入口**——策略只能来自 config.strategy_name
    的可导入路径（代码由 git_sha 绑定），消除"config 声称 A、实际执行 B"
    （Codex 四审 2026-07-25：删除 strategy_factory 覆盖参数）。
    绕开本入口直接跑引擎不产生 runs/ 条目——按铁律 3，没有产物的结论
    不存在。返回 run_id。"""
    from engine.backtest.artifacts import write_artifacts

    import copy

    if not isinstance(config, RunConfig):
        raise RunRejected("config 必须是 RunConfig（pydantic）实例")
    validate_tick_partitions(partitions, config.symbol)
    from engine.pipeline.gates import GateRejected, authorize_data_access
    try:
        authorize_data_access(
            repo_root=repo_root, stage=stage,
            partitions=list(partitions) + list(config.features.values()),
            hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    ticks, data_manifest_hash = _load_ticks_bound(repo_root, partitions)
    macro_parts = list(dict.fromkeys(config.features.values()))

    with start_run(repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
                   trial_id=trial_id, hypothesis_id=hypothesis_id, stage=stage,
                   config=config.canonical(), data_manifest_hash=data_manifest_hash,
                   partitions_read=list(partitions) + macro_parts,
                   seeds=seeds) as ctx:
        # 正式消费登记（S5 同时原子消费单次 holdout 使用权）后才读取数据。
        # 数据损坏/缺失会留下 failed 生命周期，而不是一次未登记的试跑。
        feature_frames, _ = _load_macro_bound(repo_root, config.features)
        # 模块 import、策略构造与引擎构建全部发生在 start_run **之后**
        # ——apply_seeds 已施加，模块顶层/构造期消耗随机数也可复现
        # （A′ 第 3 项）。params 深拷贝：工厂改自己的副本，不影响快照。
        factory = resolve_factory(config.strategy_name, repo_root=repo_root)
        engine = _build_engine(repo_root, config, feature_frames=feature_frames)
        strategy = factory(copy.deepcopy(config.strategy_params))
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
        # FTMO 模拟器要求的可信声明（M4 四审）：challenge 起点与初始资金
        # 由 run 产物携带，判定时与 account_events 首行核对——防 flat
        # 截断冒充开局
        "challenge_start_ts_utc_ms": (result.account_rows[0][0]
                                      if result.account_rows else None),
        "initial_balance_micro_usd": (result.account_rows[0][1]
                                      if result.account_rows else None),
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
                         meta["git_sha"], meta["env_hash"], meta["seeds"],
                         meta["partitions_read"], meta["stage"])
    if expect != meta["run_id"]:
        problems.append("run_id 与 meta 推导不符"
                        "（git_sha/manifest/seeds/partitions/stage 被改动？）")
    cfg = json.loads(cfg_bytes)
    if ("fill_model_version" in cfg
            and cfg["fill_model_version"] != meta.get("fill_model_version")):
        problems.append("config 与 meta 的 fill_model_version 不一致")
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
        try:
            ledger.verify_chain()            # 先验账本本身（Codex 四审）
        except LedgerError as e:
            problems.append(f"ledger 链校验失败: {e}")
        else:
            row = next((e for e in ledger.entries()
                        if e.get("run_id") == run_id
                        and e["status"] == "completed"), None)
            if row is None:
                problems.append("ledger 中没有该 run_id 的 completed 行")
            else:
                # 外部绑定：meta 的 trial/hypothesis/stage/config 必须与
                # completed 行一致——伪造 meta 字段被账本反证
                for k in ("trial_id", "hypothesis_id", "stage", "config_hash"):
                    if row.get(k) != meta.get(k):
                        problems.append(f"meta.{k} 与 ledger completed 行不符")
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
