"""Holdout 锁定（PROJECT_SPEC.md §8.3）。

- 每个 symbol 锁定最近 12 个月数据；**锁定边界在 manifest 中声明**
  （`holdout` 块，由 tools/declare_holdout.py 写入，data-ingestor 角色）。
- manifest.holdout[symbol] = {locked_from_ts_utc_ms, locked_partitions,
  declared_on}——分区级锁：闸门按分区键集合判定，不读数据本体。
- 解锁是一次 ledger 事件（TrialLedger.unlock_holdout），每 hypothesis
  仅一次，重复在 ledger 层拒绝；S5 run 必须引用解锁记录（gates.py）。
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

STATS_HOLDOUT_VERSION = "hold-1.0.0"

_TICK_PART = re.compile(r"^curated/ticks/(?P<sym>[^/]+)/(?P<y>\d{4})/(?P<m>\d{2})\.parquet$")


class HoldoutError(Exception):
    pass


def locked_partitions_for(manifest_files: dict, symbol: str,
                          locked_from: date) -> list[str]:
    """从 manifest 已登记文件推导锁定分区集合：该 symbol 所有
    年月 ≥ locked_from 所在月的 tick 分区。"""
    out = []
    for key in manifest_files:
        m = _TICK_PART.match(key)
        if m and m.group("sym") == symbol:
            y, mo = int(m.group("y")), int(m.group("m"))
            if (y, mo) >= (locked_from.year, locked_from.month):
                out.append(key)
    return sorted(out)


def declare_holdout(manifest: dict, symbol: str, locked_from: date,
                    declared_on: date) -> dict:
    """把锁定边界写进 manifest 结构（调用方负责落盘）。滚动收紧允许
    （边界只能向后推移——已锁数据不得提前放出）。"""
    holdout = manifest.setdefault("holdout", {})
    prev = holdout.get(symbol)
    locked_ms = int(datetime(locked_from.year, locked_from.month,
                             locked_from.day, tzinfo=UTC).timestamp() * 1000)
    if prev is not None and locked_ms < prev["locked_from_ts_utc_ms"]:
        raise HoldoutError(
            f"{symbol} holdout 边界不得前移: 已锁 "
            f"{prev['locked_from_ts_utc_ms']} → 请求 {locked_ms}"
            "（提前放出锁定数据 = 重复使用样本外，§8.3）")
    holdout[symbol] = {
        "locked_from_ts_utc_ms": locked_ms,
        "locked_partitions": locked_partitions_for(
            manifest.get("files", {}), symbol, locked_from),
        "declared_on": declared_on.isoformat(),
    }
    return holdout[symbol]


def locked_overlap(manifest: dict, partitions: list[str]) -> set[str]:
    """请求分区与全部 symbol 锁定集的交集（空 = 未触碰 holdout）。"""
    locked: set[str] = set()
    for block in (manifest.get("holdout") or {}).values():
        locked.update(block.get("locked_partitions", ()))
    return locked & set(partitions)
