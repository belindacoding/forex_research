"""S2 screen 执行器 + S3 向量化筛选证据（§4 S2/S3，m5-backlog 1）。

- run_screen：S2 条件分布分析经**完整 run 协议**产出产物（stage=S2，
  三件套：config.yaml / metrics.json / screen.parquet）。分析代码由
  strategy-agent 写在仓库内（research/…），经 resolve_factory 解析
  （契约静态检查 + 仓库内约束），收到的是 runner 提供的 manifest 绑定
  数据视图——没有自行开路读 raw 的必要与许可。
- run_vector_screen：S3 的前置证据。对 bar 序列跑向量化悲观筛选
  （engine.backtest.vectorized），结论落成证据工件 + ledger 登记；
  S3 tick 级 run 的闸门核验「同 trial 证据存在且未被改动」。

分析函数契约：
    def analysis(ctx: ScreenContext, params: dict) -> tuple[pl.DataFrame, dict]
    def signals(bars: list[Bar], params: dict) -> list[Signal]      # 向量化
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.backtest.run import (RunRejected, canonical_json_bytes,
                                 config_hash, resolve_factory, start_run,
                                 validate_params_tree, _load_macro_bound,
                                 _iter_tick_frames_bound,
                                 validate_tick_partitions)
from engine.backtest.strategy import Bar
from engine.ledger import TrialLedger
from engine.pipeline.evidence import write_evidence

SCREEN_VERSION = "screen-1.3.0"  # tick 分区强绑定 config.symbol


class ScreenConfig(BaseModel):
    """S2/向量化筛选的配置（canonical → config hash，与 RunConfig 同纪律）。"""
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    screen_name: str                       # "module:fn" 仓库内可导入路径
    screen_params: dict = Field(default_factory=dict)
    features: dict[str, str] = Field(default_factory=dict)
    timeframe_ms: int = Field(default=60_000, ge=1_000)
    screen_version: str = SCREEN_VERSION

    @field_validator("screen_params")
    @classmethod
    def _v_params(cls, v: dict) -> dict:
        return validate_params_tree(v, "screen_params")

    @field_validator("features")
    @classmethod
    def _v_features(cls, v: dict) -> dict:
        for k, part in v.items():
            if not isinstance(k, str) or not k:
                raise ValueError(f"特征名必须为非空 str: {k!r}")
            if not isinstance(part, str) or not part.startswith("curated/macro/"):
                raise ValueError(
                    f"特征 {k!r} 的数据源必须是 curated/macro/ 分区键: {part!r}")
        return dict(v)

    @field_validator("screen_version")
    @classmethod
    def _v_ver(cls, v: str) -> str:
        if v != SCREEN_VERSION:
            raise ValueError(f"screen_version 不可伪造: {v!r} != {SCREEN_VERSION}")
        return v

    def canonical(self) -> dict:
        return json.loads(self.model_dump_json())


@dataclass
class ScreenContext:
    """分析代码的全部数据入口（没有 raw 全量数据的其他通道）。"""
    symbol: str
    timeframe_ms: int
    partitions: list[str]
    _repo_root: Path
    macro: dict[str, pl.DataFrame]         # 三时间戳契约 frame（含修订史）

    def tick_frames(self) -> Iterator[tuple[str, pl.DataFrame]]:
        return _iter_tick_frames_bound(self._repo_root, self.partitions)


def run_screen(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
               trial_id: str, hypothesis_id: str, config: ScreenConfig,
               partitions: list[str], seeds: dict | None = None) -> str:
    """S2 screen 的标准入口（闸门/登记/产物协议与回测同构）。返回 run_id。"""
    if not isinstance(config, ScreenConfig):
        raise RunRejected("config 必须是 ScreenConfig（pydantic）实例")
    validate_tick_partitions(partitions, config.symbol)
    from engine.pipeline.gates import GateRejected, authorize_data_access
    try:
        authorize_data_access(
            repo_root=repo_root, stage="S2",
            partitions=list(partitions) + list(config.features.values()),
            hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    macro_frames, macro_parts = _load_macro_bound(repo_root, config.features)
    # data_manifest_hash 取 manifest 本体
    manifest_path = repo_root / "data" / "manifest.json"
    if not manifest_path.exists():
        raise RunRejected("data/manifest.json 不存在——数据未登记不得分析")
    manifest_hash = json.loads(manifest_path.read_text())["manifest_hash"]

    with start_run(repo_root=repo_root, runs_dir=runs_dir, ledger=ledger,
                   trial_id=trial_id, hypothesis_id=hypothesis_id, stage="S2",
                   config=config.canonical(), data_manifest_hash=manifest_hash,
                   partitions_read=list(partitions) + macro_parts,
                   seeds=seeds) as ctx:
        import copy
        fn: Callable = resolve_factory(config.screen_name, repo_root=repo_root)
        sctx = ScreenContext(symbol=config.symbol,
                             timeframe_ms=config.timeframe_ms,
                             partitions=list(partitions),
                             _repo_root=repo_root, macro=macro_frames)
        table, metrics = fn(sctx, copy.deepcopy(config.screen_params))
        if not isinstance(table, pl.DataFrame) or not isinstance(metrics, dict):
            raise RunRejected("screen 分析必须返回 (pl.DataFrame, dict)")
        from engine.data.store import write_parquet_deterministic
        write_parquet_deterministic(table, ctx.path("screen.parquet"))
        ctx.path("metrics.json").write_bytes(canonical_json_bytes(
            {**metrics, "n_rows": table.height,
             "screen_version": SCREEN_VERSION}) + b"\n")
    return ctx.run_id


# ---------- S3 向量化筛选证据 ----------

def build_bars(tick_frames: Iterator[tuple[str, pl.DataFrame]],
               timeframe_ms: int) -> list[Bar]:
    """从 manifest 绑定的 tick 流构建已收盘 bar 序列（与引擎 BarBuilder
    同口径：bar 只从 tick 生成，最后未收盘 bar 丢弃）。"""
    from engine.backtest.engine import BarBuilder
    from engine.backtest.fills import Tick

    builder = BarBuilder(timeframe_ms)
    bars: list[Bar] = []
    prev_ts = None
    for _, df in tick_frames:
        for t, b, a in df.select(["ts_utc_ms", "bid", "ask"]).iter_rows():
            if prev_ts is not None and t < prev_ts:
                raise RunRejected(f"tick 时间戳倒退: {t} < {prev_ts}")
            prev_ts = t
            closed = builder.update(Tick(t, b, a))
            if closed is not None:
                bars.append(closed)
    return bars


def run_vector_screen(*, repo_root: Path, runs_dir: Path, ledger: TrialLedger,
                      trial_id: str, hypothesis_id: str, config: ScreenConfig,
                      partitions: list[str], spread_ticks_pessimistic: int,
                      cost_ticks_roundturn: int,
                      holding_cost_ticks_per_bar: float,
                      max_hold_bars: int) -> dict:
    """S3 前置：向量化悲观筛选 → 证据工件 + ledger 登记（绑定 trial）。
    signals 函数从 config.screen_name 解析；成本参数必填（显式 0 也要
    写出来，vec-1.2.0 纪律）。"""
    from engine.backtest.vectorized import (VECTORIZED_VERSION,
                                            simulate_signals)
    from engine.registry import load_symbol

    from engine.pipeline.gates import (GateRejected, authorize_data_access,
                                       check_evidence_production_entry)
    validate_tick_partitions(partitions, config.symbol)
    try:
        registration = check_evidence_production_entry(
            stage="S3", hypothesis_id=hypothesis_id, trial_id=trial_id,
            ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    try:
        authorize_data_access(
            repo_root=repo_root, stage="S3", partitions=list(partitions),
            hypothesis_id=hypothesis_id, ledger=ledger)
    except GateRejected as e:
        raise RunRejected(str(e)) from e
    manifest = json.loads(
        (Path(repo_root) / "data" / "manifest.json").read_text())
    base_payload = {
        "vectorized_version": VECTORIZED_VERSION,
        "screen_version": SCREEN_VERSION,
        "config_hash": config_hash(config.canonical()),
        # 绑定待消费的正式 S3 run 配置；重新登记/换配置后旧筛选不得放行。
        "run_config_hash": registration["config_hash"],
        "data_manifest_hash": manifest["manifest_hash"],
        "partitions_read": sorted(partitions),
        "cost_params": {"spread_ticks_pessimistic": spread_ticks_pessimistic,
                        "cost_ticks_roundturn": cost_ticks_roundturn,
                        "holding_cost_ticks_per_bar": holding_cost_ticks_per_bar,
                        "max_hold_bars": max_hold_bars},
    }
    try:
        spec = load_symbol(repo_root / "symbols" / f"{config.symbol}.yaml")
        fn = resolve_factory(config.screen_name, repo_root=repo_root)
        bars = build_bars(_iter_tick_frames_bound(repo_root, partitions),
                          config.timeframe_ms)
        if not bars:
            raise RunRejected("分区内没有可构建的 bar——无法向量化筛选")
        import copy
        signals = fn(bars, copy.deepcopy(config.screen_params))
        outcomes = simulate_signals(
            bars, signals, tick_size=spec.tick_size,
            spread_ticks_pessimistic=spread_ticks_pessimistic,
            max_hold_bars=max_hold_bars,
            cost_ticks_roundturn=cost_ticks_roundturn,
            holding_cost_ticks_per_bar=holding_cost_ticks_per_bar)
        filled = [o for o in outcomes if o.entry_price is not None]
        pnl = [o.pnl_ticks for o in filled]
        reasons: dict[str, int] = {}
        for o in filled:
            reasons[o.exit_reason] = reasons.get(o.exit_reason, 0) + 1
        net_mean = (sum(pnl) / len(pnl)) if pnl else None
    except Exception as exc:
        write_evidence(
            runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
            hypothesis_id=hypothesis_id, stage="S3", kind="vector_screen",
            payload={**base_payload, "n_bars": 0, "n_signals": 0,
                     "n_filled": 0, "exit_reasons": {},
                     "pnl_ticks_total": 0, "pnl_ticks_mean": None,
                     "net_expectation_positive": False,
                     "error": f"{type(exc).__name__}: {exc}"})
        raise
    payload = {
        **base_payload,
        "n_bars": len(bars), "n_signals": len(signals),
        "n_filled": len(filled), "exit_reasons": reasons,
        "pnl_ticks_total": sum(pnl), "pnl_ticks_mean": net_mean,
        # §4 S3 晋级条件：悲观成本下净期望 > 0（这里给出结论字段，
        # 晋级判定仍以 S3 tick 级 run 为准——本证据只证明筛选做过且为正）
        "net_expectation_positive": bool(net_mean is not None and net_mean > 0),
    }
    write_evidence(runs_dir=runs_dir, ledger=ledger, trial_id=trial_id,
                   hypothesis_id=hypothesis_id, stage="S3",
                   kind="vector_screen", payload=payload)
    return payload
