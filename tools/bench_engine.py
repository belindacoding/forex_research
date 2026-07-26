#!/usr/bin/env python3
"""引擎吞吐与 account_events 行数评估（m5-backlog 4：大规模运行的
内存/性能立据工具）。

合成 tick 流（每分钟 n_ticks_per_min 个、持续 n_days 个交易日、始终
持有一手仓位——行数最坏情形），分别以 events / tick 粒度跑引擎，输出：
- ticks/秒（吞吐基线，供 chunk 化/numba 决策立据）
- account_events 行数与「行/日」（粒度选项的代价对比）

用法：
    uv run python tools/bench_engine.py [--days 5] [--ticks-per-min 60]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from engine.backtest import Open, Tick                            # noqa: E402
from engine.backtest.engine import BacktestEngine                 # noqa: E402
from engine.backtest.fills import (AccountConfig, RiskConfig,     # noqa: E402
                                   TickExecutor)
from engine.clock import load_symbol_clock                        # noqa: E402
from engine.cost import CostConfig, CostModel                     # noqa: E402
from engine.registry import load_symbol                           # noqa: E402


class _HoldForever:
    params_spec = {}
    declared_state = {"opened": False}

    def on_bar(self, ctx, state):
        if not state["opened"] and len(ctx.hist) >= 1:
            state["opened"] = True
            return [Open(1, 1.0, ctx.hist[0].close - 50.0, None, "bench")], state
        return [], state


def _synth_ticks(n_days: int, per_min: int) -> list[Tick]:
    # 2024-01-15（周一）起的连续交易日 14:00–20:00 UTC，价格缓慢锯齿
    from datetime import UTC, datetime, timedelta
    ticks = []
    d0 = datetime(2024, 1, 15, tzinfo=UTC)
    day = 0
    added = 0
    while added < n_days:
        d = d0 + timedelta(days=day)
        day += 1
        if d.weekday() >= 5:
            continue
        added += 1
        base = int(d.timestamp() * 1000) + 14 * 3600_000
        for m in range(6 * 60):
            for k in range(per_min):
                ts = base + m * 60_000 + k * (60_000 // per_min)
                px = 2000.0 + ((m * per_min + k) % 40) * 0.01 - 0.2
                ticks.append(Tick(ts, px, px + 0.05))
    return ticks


def _build(granularity: str) -> BacktestEngine:
    spec = load_symbol(REPO / "symbols" / "XAUUSD.yaml")
    cost = CostModel(CostConfig(commission_per_side_usd_per_lot=0.0,
                                slippage_k={"market": 0.0, "stop": 0.0}),
                     swap=spec.swap, tick_value=spec.tick_value,
                     tick_size=spec.tick_size)
    account = AccountConfig(balance_usd=100_000.0, leverage=100.0)
    executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
    return BacktestEngine(symbol="XAUUSD", executor=executor, account=account,
                          clock=load_symbol_clock("XAUUSD"),
                          account_events_granularity=granularity)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--ticks-per-min", type=int, default=60)
    args = ap.parse_args()

    ticks = _synth_ticks(args.days, args.ticks_per_min)
    print(f"合成 tick: {len(ticks):,}（{args.days} 交易日 × "
          f"{args.ticks_per_min}/min × 6h）")
    for gran in ("events", "tick"):
        eng = _build(gran)
        t0 = time.perf_counter()
        res = eng.run(iter(ticks), _HoldForever())
        dt = time.perf_counter() - t0
        rows = len(res.account_rows)
        print(f"granularity={gran:6s}: {len(ticks) / dt:>10,.0f} ticks/s  "
              f"account_events {rows:>9,} 行（{rows / args.days:,.0f} 行/日）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
