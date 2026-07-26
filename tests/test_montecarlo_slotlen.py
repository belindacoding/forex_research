"""M5：MC 的 DST 错位周剖面槽长匹配放置（mc-1.4.0，m5-backlog 4 第 2 项）。

场景：2026-10-25 是 25 小时布拉格日（欧洲回拨、美国未回拨的错位周），
其市场开市段（纽约周日 18:00 起 = 布拉格 23:00/24:00）产生 offs > 24h
的剖面。M4 冻结态：该剖面落 24h 槽 → fail-closed 报错。M5：按槽长
匹配放置——只落 25h 槽，24h 槽位重抽块；结构不相容时仍报错不静默。
"""

from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from engine.clock import MarketHours
from engine.clock.timebase import dt_to_utc_ms
from engine.ftmo import MonteCarloChallenge, MonteCarloConfig, load_ruleset

REPO = Path(__file__).resolve().parents[1]
PRG = ZoneInfo("Europe/Prague")
USD = 1_000_000
MH = MarketHours(ZoneInfo("America/New_York"), time(17, 0), time(18, 0))

_COLS = {"ts_utc_ms": pl.Int64, "balance_micro_usd": pl.Int64,
         "equity_micro_usd": pl.Int64, "open_fill_count": pl.Int64,
         "open_position_count": pl.Int64}


@pytest.fixture(scope="module")
def rs():
    return load_ruleset(
        REPO / "rulesets" / "ftmo_challenge_2026_two_step_standard.yaml")


def _ms(y, mo, d, hh, mm=0):
    return dt_to_utc_ms(datetime(y, mo, d, hh, mm, tzinfo=PRG))


def _df(rows) -> pl.DataFrame:
    return pl.DataFrame(
        {"ts_utc_ms": [r[0] for r in rows],
         "balance_micro_usd": [r[1] * USD for r in rows],
         "equity_micro_usd": [r[2] * USD for r in rows],
         "open_fill_count": [r[3] for r in rows],
         "open_position_count": [r[4] for r in rows]}, schema=_COLS)


def _dst_week_history() -> pl.DataFrame:
    """2026-10-19（周一）–10-23（周五）各一个 ±3k 平仓日 + 10-25（周日，
    25h 布拉格日）一个深夜成交日：23:30 布拉格墙钟 = reset 后 24.5h
    （offs > 24h），纽约周日 18:30（开市）。全部 flat-to-flat。"""
    rows = [(_ms(2026, 10, 19, 8), 100_000, 100_000, 0, 0)]   # 开局基准
    bal = 100_000
    for d, pnl in ((19, 3_000), (20, -3_000), (21, 3_000), (22, 3_000),
                   (23, 3_000)):
        rows.append((_ms(2026, 10, d, 9), bal, bal, 0, 0))
        rows.append((_ms(2026, 10, d, 12), bal + pnl, bal + pnl, 1, 0))
        bal += pnl
    # 周日 10-25：fold-back 之后 23:30（无歧义墙钟）→ offs ≈ 24.5h
    rows.append((_ms(2026, 10, 25, 23, 30), bal + 1_000, bal + 1_000, 1, 0))
    return _df(rows)


def test_25h_profile_exceeds_24h_and_sunday_slot_is_25h():
    """前置事实自检：该周日剖面 offs > 86_400_000，且目标窗内
    2026-10-25 槽长 = 25h。"""
    reset_sun = _ms(2026, 10, 25, 0)
    reset_mon = _ms(2026, 10, 26, 0)
    assert reset_mon - reset_sun == 25 * 3_600_000            # 25h 布拉格日
    offs = _ms(2026, 10, 25, 23, 30) - reset_sun
    assert offs > 24 * 3_600_000                              # 超 24h 槽长
    assert MH.is_open(_ms(2026, 10, 25, 23, 30))              # 纽约周日晚开市


def test_slotlen_matching_places_25h_profile_into_25h_slot(rs):
    """混合池（5×24h 日 + 1×25h 周日日）在含 2026-10-25 的窗口内完成
    模拟：25h 剖面只落 25h 槽（24h 槽位重抽），报告记录重抽计数——
    mc-1.3.0 在此场景直接 ValueError（冻结立据），mc-1.4.0 必须完成。"""
    cfg = MonteCarloConfig(n_paths=40, horizon_days=6,
                           block_len_mean_days=2.0, seed=11,
                           sim_start_date=date(2026, 10, 19))
    mc = MonteCarloChallenge(rs, _dst_week_history(), cfg, MH)
    rep = mc.report()                                          # 不再抛错
    cal = rep["calendar"]
    assert cal["slot_length_matching"] == "profile_span_within_slot"
    assert cal["slotlen_block_redraws"] > 0        # 确实发生过槽长重抽
    for name in ("phase1", "phase2"):
        blk = rep["phases"][name]
        assert blk["n_simulated"] >= 0             # 完成而非崩溃


def test_incompatible_pool_fails_closed_with_guidance(rs):
    """池里只有 25h 剖面、窗口内全是 24h 槽：任何位置都放不下——
    必须报错并指引换 sim_start_date（不得静默截断/丢弃）。"""
    rows = [(_ms(2026, 10, 25, 8), 100_000, 100_000, 0, 0),
            (_ms(2026, 10, 25, 23, 30), 101_000, 101_000, 1, 0)]
    cfg = MonteCarloConfig(n_paths=2, horizon_days=4,
                           block_len_mean_days=2.0, seed=1,
                           sim_start_date=date(2026, 1, 5))   # 普通周
    mc = MonteCarloChallenge(rs, _df(rows), cfg, MH)
    with pytest.raises(ValueError, match="无可放置|不相容"):
        mc.report()


def test_normal_history_unaffected_by_matching(rs):
    """全 24h 池 + 全 24h 槽：槽长匹配是恒真检查，结果与旧语义一致
    （回归保护：不因新机制改变正常路径统计）。"""
    rows = [(_ms(2026, 1, 5, 8), 100_000, 100_000, 0, 0)]
    bal = 100_000
    for d in (5, 6, 7, 8, 9):                                  # 周一–周五
        rows.append((_ms(2026, 1, d, 9), bal, bal, 0, 0))
        rows.append((_ms(2026, 1, d, 12), bal + 3_000, bal + 3_000, 1, 0))
        bal += 3_000
    cfg = MonteCarloConfig(n_paths=30, horizon_days=6,
                           block_len_mean_days=2.0, seed=7)
    rep = MonteCarloChallenge(rs, _df(rows), cfg, MH).report()
    assert rep["phases"]["phase1"]["pass_rate"] == 1.0
    assert rep["calendar"]["slotlen_block_redraws"] == 0
