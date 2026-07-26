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

STATS_HOLDOUT_VERSION = "hold-1.1.0"  # 缺声明时隐式锁最近 12 月；动态重算

_TICK_PART = re.compile(r"^curated/ticks/(?P<sym>[^/]+)/(?P<y>\d{4})/(?P<m>\d{2})\.parquet$")


class HoldoutError(Exception):
    pass


def _month_start_from_ms(ts_utc_ms: int) -> date:
    try:
        dt = datetime.fromtimestamp(int(ts_utc_ms) / 1000, tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError) as e:
        raise HoldoutError(
            f"locked_from_ts_utc_ms 不是合法 UTC ms: {ts_utc_ms!r}") from e
    return date(dt.year, dt.month, 1)


def _minus_months(d: date, n: int) -> date:
    total = d.year * 12 + d.month - 1 - n
    return date(total // 12, total % 12 + 1, 1)


def _tick_symbols(manifest_files: dict) -> set[str]:
    out: set[str] = set()
    for key in manifest_files:
        m = _TICK_PART.match(key)
        if m:
            out.add(m.group("sym"))
    return out


def effective_holdout_blocks(manifest: dict, months: int = 12) -> dict[str, dict]:
    """返回用于闸门判定的有效 holdout 块。

    显式声明存在时，锁定分区每次都从 ``locked_from_ts_utc_ms`` 与当前
    manifest.files 重算，避免后续新增月份未进入旧 ``locked_partitions``
    快照而 fail-open。某 symbol 尚未显式声明时，保守地把 manifest 中最新
    月份（含）向前 ``months`` 个自然月作为隐式 holdout；这样声明遗漏不会
    让最近数据裸奔。隐式边界会在返回值标记，供审计/CLI 提示。
    """
    if months < 1:
        raise HoldoutError(f"months 必须 ≥ 1: {months}")
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise HoldoutError("manifest.files 必须是映射")
    declared = manifest.get("holdout") or {}
    if not isinstance(declared, dict):
        raise HoldoutError("manifest.holdout 必须是映射")

    out: dict[str, dict] = {}
    for symbol in sorted(_tick_symbols(files)):
        block = declared.get(symbol)
        if block is not None:
            if not isinstance(block, dict) or "locked_from_ts_utc_ms" not in block:
                raise HoldoutError(
                    f"manifest.holdout.{symbol} 缺 locked_from_ts_utc_ms")
            locked_from = _month_start_from_ms(block["locked_from_ts_utc_ms"])
            implicit = False
            declared_on = block.get("declared_on")
        else:
            months_present = []
            for key in files:
                m = _TICK_PART.match(key)
                if m and m.group("sym") == symbol:
                    months_present.append(
                        date(int(m.group("y")), int(m.group("m")), 1))
            if not months_present:
                continue
            locked_from = _minus_months(max(months_present), months - 1)
            implicit = True
            declared_on = None
        locked_ms = int(datetime(locked_from.year, locked_from.month, 1,
                                 tzinfo=UTC).timestamp() * 1000)
        out[symbol] = {
            "locked_from_ts_utc_ms": locked_ms,
            "locked_partitions": locked_partitions_for(
                files, symbol, locked_from),
            "declared_on": declared_on,
            "implicit": implicit,
        }
    return out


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
    """请求分区与全部有效锁定集的交集（空 = 未触碰 holdout）。

    不信任 manifest 中可能过期的 ``locked_partitions`` 快照；有效集合由
    :func:`effective_holdout_blocks` 动态重算。
    """
    locked: set[str] = set()
    for block in effective_holdout_blocks(manifest).values():
        locked.update(block.get("locked_partitions", ()))
    return locked & set(partitions)
