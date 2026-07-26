"""Run 产物落盘（PROJECT_SPEC.md §7.3.9 / §7.5 的 Arrow schema）。

全部整数量化域列（int64），parity 比对只在整数域进行。写入必须走
RunContext（原子协议）——本模块只负责把内存结果转成确定性 parquet。
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from engine.backtest.engine import EngineResult
from engine.data.store import write_parquet_deterministic

_DEC_SCHEMA = {"ts_utc_ms": pl.Int64, "seq": pl.Int64, "action": pl.Utf8,
               "tag": pl.Utf8, "direction": pl.Int8,
               "size_r_micro": pl.Int64, "sl_price_ticks": pl.Int64,
               "tp_price_ticks": pl.Int64, "reject_reason": pl.Utf8}

_TRD_SCHEMA = {"open_ts_utc_ms": pl.Int64, "close_ts_utc_ms": pl.Int64,
               "tag": pl.Utf8, "direction": pl.Int8, "volume_steps": pl.Int64,
               "open_price_ticks": pl.Int64, "close_price_ticks": pl.Int64,
               "sl_price_ticks": pl.Int64, "tp_price_ticks": pl.Int64,
               "commission_micro_usd": pl.Int64, "swap_micro_usd": pl.Int64,
               "pnl_micro_usd": pl.Int64}

_EQ_SCHEMA = {"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
              "equity_micro_usd": pl.Int64}

# account_events（M4 三审裁定）：三列账户路径 + 最小事件信息。
# open_fill_count = 该 ts 的 accepted open fill 数；open_position_count =
# 该事件后的持仓数。行集 = 开局基准行 + bar 收盘行 + 成交事件行 + 终态行。
_ACCT_SCHEMA = {**_EQ_SCHEMA, "open_fill_count": pl.Int64,
                "open_position_count": pl.Int64}


def write_artifacts(result: EngineResult, out_dir: Path) -> list[Path]:
    """decisions/trades/equity/account_events 四件套（字节确定性写入）。"""
    ex = result.exec_result
    decisions = pl.DataFrame(
        [{"ts_utc_ms": d.ts_utc_ms, "seq": d.seq, "action": d.action,
          "tag": d.tag, "direction": d.direction,
          "size_r_micro": d.size_r_micro, "sl_price_ticks": d.sl_price_ticks,
          "tp_price_ticks": d.tp_price_ticks, "reject_reason": d.reject_reason}
         for d in ex.decisions], schema=_DEC_SCHEMA)
    trades = pl.DataFrame(
        [{"open_ts_utc_ms": t.open_ts_utc_ms, "close_ts_utc_ms": t.close_ts_utc_ms,
          "tag": t.tag, "direction": t.direction, "volume_steps": t.volume_steps,
          "open_price_ticks": t.open_price_ticks,
          "close_price_ticks": t.close_price_ticks,
          "sl_price_ticks": t.sl_price_ticks, "tp_price_ticks": t.tp_price_ticks,
          "commission_micro_usd": t.commission_micro_usd,
          "swap_micro_usd": t.swap_micro_usd, "pnl_micro_usd": t.pnl_micro_usd}
         for t in ex.trades], schema=_TRD_SCHEMA)
    equity = pl.DataFrame(
        [{"ts_utc_ms": ts, "balance_micro_usd": b, "equity_micro_usd": e}
         for ts, b, e in result.equity_rows], schema=_EQ_SCHEMA)
    account = pl.DataFrame(
        [{"ts_utc_ms": ts, "balance_micro_usd": b, "equity_micro_usd": e,
          "open_fill_count": f, "open_position_count": p}
         for ts, b, e, f, p in result.account_rows], schema=_ACCT_SCHEMA)

    out = []
    for name, df in (("decisions.parquet", decisions),
                     ("trades.parquet", trades),
                     ("equity.parquet", equity),
                     ("account_events.parquet", account)):
        p = out_dir / name
        write_parquet_deterministic(df, p)
        out.append(p)
    return out
