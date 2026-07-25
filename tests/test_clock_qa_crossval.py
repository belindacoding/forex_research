"""M2 验收：时钟层 vs 真实 tick 数据 / M1 QA 报告的交叉验证。

数据文件不入库，本文件的测试在 data/curated 缺失时自动 skip（CI 环境）。
本地验收必须实跑：uv run pytest tests/test_clock_qa_crossval.py -v
"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from engine.clock import load_symbol_clock
from engine.clock.timebase import utc_ms_to_dt
from engine.data.paths import CURATED_DIR

QA_JSON = CURATED_DIR / "_qa" / "XAUUSD.json"
TICKS_DIR = CURATED_DIR / "ticks" / "XAUUSD"

needs_qa_json = pytest.mark.skipif(not QA_JSON.exists(), reason="QA 报告不在本机")
needs_ticks = pytest.mark.skipif(not TICKS_DIR.exists(), reason="tick 数据不在本机")

MH = load_symbol_clock("XAUUSD").market_hours


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


@needs_qa_json
def test_quiet_hour_matches_predicted_maintenance_window():
    """QA 报告的 quiet_hour_utc 必须落在时钟层预测的维护窗口起始小时上。

    DST 切换月（3/11 月）整月存在两个合法维护小时，预测集合取
    {月初小时, 月末小时}；其余月份集合退化为单元素，即严格相等。
    quiet_hour_utc 为 None 的月份（维护小时整月零 tick，24 小时分组不足）
    由 tick 级测试覆盖。
    """
    rows = json.loads(QA_JSON.read_text())
    checked = 0
    for r in rows:
        if r["year"] < 2010 or r["quiet_hour_utc"] is None:
            continue
        first = date(r["year"], r["month"], 1)
        last = (date(r["year"] + (r["month"] == 12), r["month"] % 12 + 1, 1)
                - timedelta(days=1))
        predicted = {utc_ms_to_dt(MH.break_window_utc_ms(d)[0]).hour for d in (first, last)}
        assert r["quiet_hour_utc"] in predicted, \
            f"{r['year']}-{r['month']:02d}: quiet={r['quiet_hour_utc']} 预测={predicted}"
        checked += 1
    assert checked >= 50, f"有效样本过少: {checked}"


# Dukascopy feed 在 2011 年及以前的维护小时仍有 LP 报价（OTC 现货早年行为），
# 2012 年起维护窗口在数据中完全静默——tick 级验证从 2012 年起采样。
TICK_SAMPLE_MONTHS = [(2012, 1), (2013, 7), (2016, 3), (2018, 11),
                      (2021, 6), (2024, 1), (2025, 10)]


@needs_ticks
def test_maintenance_window_silent_in_real_ticks():
    """时钟层预测的 COMEX 维护窗口（17:00–18:00 ET 的 UTC 映射，随 DST 漂移）
    在真实 tick 数据中必须近乎无成交——逐日验证，含 3/11 月切换月。"""
    for y, m in TICK_SAMPLE_MONTHS:
        f = TICKS_DIR / f"{y}" / f"{m:02d}.parquet"
        ts = pl.read_parquet(f, columns=["ts_utc_ms"])["ts_utc_ms"]
        n_days = 0
        d = date(y, m, 1)
        while d.month == m:
            nxt = d + timedelta(days=1)
            # 只验证维护窗口两侧均正常开放的日子（周一至周四、无假日干扰）
            if (d.weekday() < 4 and not MH.is_full_close(d)
                    and MH.early_close_time(d) is None and not MH.is_full_close(nxt)):
                b0, b1 = MH.break_window_utc_ms(d)
                in_break = int(((ts >= b0) & (ts < b1)).sum())
                prior = int(((ts >= b0 - 3_600_000) & (ts < b0)).sum())
                if prior > 100:  # 该日确有数据
                    n_days += 1
                    assert in_break <= max(5, prior * 0.02), \
                        f"{d}: 维护窗口 {in_break} ticks（前一小时 {prior}）——窗口预测错位"
            d = nxt
        assert n_days >= 10, f"{y}-{m:02d} 可验证天数过少: {n_days}"


# 新日历下仍有 ≥60 流动分钟的大缺口——人工核对过的真实数据洞（不是日历误报）：
# 2013 圣诞晚间恢复迟约 3 小时；2014 年 Dukascopy 周日开盘首小时数次缺失。
KNOWN_REAL_HOLES = {"2013-12-24T18:29", "2014-03-14T20:59", "2014-03-28T20:59",
                    "2014-04-11T20:59", "2014-08-22T20:59"}


@needs_qa_json
def test_big_gaps_post_2009_are_calendar_false_positives():
    """M1 QA（UTC 近似规则）报告的 2009 后大缺口（>10 小时）在正式日历下
    流动分钟数 < 60，即全部为周末/假日边界误报——除已核对的真实数据洞。

    本测试验证的是 M1→M2 的切换正确性，依赖 M1 旧算法产出的报告。若
    QA 报告已被新日历算法重算（大缺口数骤降），历史对照已无从谈起，
    跳过而非误判（Codex 审查 2026-07-25）。"""
    rows = json.loads(QA_JSON.read_text())
    big = []
    for r in rows:
        if r["year"] < 2010:
            continue
        for g0, g1 in r["gaps"]:
            t0, t1 = _ms(g0), _ms(g1)
            if t1 - t0 > 600 * 60_000:
                big.append((g0, t0, t1))
    if len(big) < 500:
        pytest.skip(f"QA 报告已用 M2 日历重算（大缺口仅 {len(big)} 个），"
                    "M1 历史误报对照不再适用")
    n_explained = 0
    for g0, t0, t1 in big:
        if g0[:16] in KNOWN_REAL_HOLES:
            continue
        liquid_min = MH.liquid_ms_between(t0, t1) / 60_000
        assert liquid_min < 60, f"{g0}: 流动分钟 {liquid_min:.0f}"
        n_explained += 1
    assert n_explained == len(big) - len(KNOWN_REAL_HOLES)
