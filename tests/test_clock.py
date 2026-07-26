"""M2 时钟层测试：DST 错位窗口 property test、会话日历、市场开放判定、
假日日历、broker 时区声明、接口不暴露裸 server hour（PROJECT_SPEC.md §7.9）。"""

from dataclasses import fields
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import engine.clock as clock
from engine.clock import load_symbol_clock
from engine.clock.broker import BrokerClock
from engine.clock.holidays import us_metal_holidays
from engine.clock.timebase import dt_to_utc_ms, prev_weekday_occurrence

LON = ZoneInfo("Europe/London")
NY = ZoneInfo("America/New_York")

CK = load_symbol_clock("XAUUSD")


def _ms(*args) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


# ---------- §7.9 验收：两个 DST 错位窗口的 property test ----------

def _assert_lbma_pm_correct(ts_utc: datetime):
    """在任意时刻，minutes_to_event(lbma_pm) 必须指向下一个工作日的伦敦 15:00。"""
    # 引擎时间基是 epoch ms（ts_utc_ms），把生成值截断到契约内精度
    ts_utc = ts_utc.replace(microsecond=ts_utc.microsecond // 1000 * 1000)
    ts_ms = dt_to_utc_ms(ts_utc)
    m = CK.events.minutes_to_event(ts_ms, "lbma_pm")
    assert m >= 0
    target = ts_utc + timedelta(minutes=m)
    local = target.astimezone(LON)
    assert local.time() == time(15, 0), f"{ts_utc} + {m}min → 伦敦 {local.time()}"
    assert local.weekday() < 5
    # 最小性：target 之前的上一个工作日伦敦 15:00 必须不晚于 ts（没有跳过一次事件）
    prev = prev_weekday_occurrence(target - timedelta(microseconds=1), time(15, 0), LON)
    assert prev <= ts_utc


@settings(max_examples=300, deadline=None)
@given(d=st.dates(date(2026, 3, 8), date(2026, 3, 29)), t=st.times())
def test_lbma_pm_march_misalignment_window(d, t):
    """美国已切夏令时（3-08）、欧洲未切（3-29）——每一天都必须指向伦敦 15:00。"""
    _assert_lbma_pm_correct(datetime.combine(d, t, tzinfo=UTC))


@settings(max_examples=300, deadline=None)
@given(d=st.dates(date(2026, 10, 25), date(2026, 11, 1)), t=st.times())
def test_lbma_pm_october_misalignment_window(d, t):
    """欧洲已回冬令时（10-25）、美国未回（11-01）——同上。"""
    _assert_lbma_pm_correct(datetime.combine(d, t, tzinfo=UTC))


@settings(max_examples=200, deadline=None)
@given(d=st.dates(date(2004, 1, 1), date(2030, 12, 31)), t=st.times())
def test_lbma_pm_any_date(d, t):
    """全时段兜底：排除"恰好在窗口内碰对"的实现（如硬编码 15:00 UTC）。"""
    _assert_lbma_pm_correct(datetime.combine(d, t, tzinfo=UTC))


def test_minutes_to_event_exact_and_weekend():
    at_event = dt_to_utc_ms(datetime(2026, 1, 6, 15, 0, tzinfo=LON))   # 周二
    assert CK.events.minutes_to_event(at_event, "lbma_pm") == 0.0
    # 周五 15:01 伦敦 → 下周一 15:00 伦敦
    fri = dt_to_utc_ms(datetime(2026, 1, 9, 15, 1, tzinfo=LON))
    assert CK.events.minutes_to_event(fri, "lbma_pm") == pytest.approx(3 * 1440 - 1)


def test_minutes_to_event_unknown_id():
    with pytest.raises(KeyError):
        CK.events.minutes_to_event(_ms(2026, 1, 6, 12), "nonexistent")


def test_unverified_event_not_exposed(tmp_path):
    """last_verified 为 null 的事件（§7.1：核实前不得被使用）不得进入
    事件日历（Codex 审查 2026-07-25）。机制用合成 yaml 测试，
    不依赖 symbols/XAUUSD.yaml 当前的核实进度。"""
    import yaml as _yaml
    from engine.clock.loader import SymbolClock
    cfg = {
        "symbol": "TESTSYM",
        "sessions": [],
        "structural_events": [
            {"id": "ok_event", "schedule": "15:00 Europe/London",
             "kind": "t", "source_url": "https://x", "last_verified": "2026-07-25"},
            {"id": "raw_event", "schedule": "13:30 America/New_York",
             "kind": "t", "source_url": "https://x", "last_verified": None},
        ],
        "futures_anchor": {"exchange": "X", "root": "X",
                           "settlement_window": "13:29:00-13:30:00 America/New_York",
                           "maintenance_break": "17:00-18:00 America/New_York"},
    }
    p = tmp_path / "TESTSYM.yaml"
    p.write_text(_yaml.safe_dump(cfg))
    ck = SymbolClock.from_yaml(p)
    assert ck.events.event_ids == ("ok_event",)
    assert ck.unverified_event_ids == ("raw_event",)
    with pytest.raises(KeyError):
        ck.events.minutes_to_event(_ms(2026, 7, 21, 10, 0), "raw_event")


def test_live_calendar_exposes_only_verified_events():
    """活数据不变式：XAUUSD 日历中暴露的每个事件在 yaml 里必须有
    非空 last_verified（与核实进度无关，永远成立）。"""
    import yaml as _yaml
    cfg = _yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "symbols/XAUUSD.yaml").read_text())
    verified = {e["id"] for e in cfg["structural_events"] if e.get("last_verified")}
    assert set(CK.events.event_ids) == verified
    assert not (set(CK.events.event_ids) & set(CK.unverified_event_ids))


def test_ny_timezone_event_math():
    """纽约时区事件的 DST 数学（用合成已核实事件，不碰未核实的 comex_settle）。"""
    from engine.clock import EventCalendar
    cal = EventCalendar.from_config([
        {"id": "ny_settle_test", "schedule": "13:30 America/New_York",
         "kind": "test", "last_verified": "2026-07-25"}])
    for month in (1, 7):                       # EST 与 EDT 各验一次
        ts = _ms(2026, month, 20, 10, 0)
        m = cal.minutes_to_event(ts, "ny_settle_test")
        target = datetime.fromtimestamp(ts / 1000 + m * 60, tz=UTC).astimezone(NY)
        assert target.time() == time(13, 30)


# ---------- 会话日历 ----------

def test_session_overlap_no_single_current_session():
    # 2024-01-16（周二）14:00 UTC：伦敦 14:00 GMT、纽约 09:00 EST → 两时段同时为真
    f = CK.sessions.flags(_ms(2024, 1, 16, 14, 0))
    assert set(f.active_ids()) == {"london", "ny"}
    assert f["london"].active and f["ny"].active and not f["asia"].active
    assert f["london"].minutes_to_close == pytest.approx(150.0)   # 16:30 London 收
    assert f["ny"].minutes_since_open == pytest.approx(60.0)      # 08:00 NY 开


def test_session_asia_dst_free():
    # 东京无夏令时：01:00 UTC = 10:00 JST，全年 asia 开盘后 60 分钟
    for month in (1, 7):
        f = CK.sessions.flags(_ms(2024, month, 16, 1, 0))
        assert f["asia"].active
        assert f["asia"].minutes_since_open == pytest.approx(60.0)


def test_session_weekend_all_inactive():
    f = CK.sessions.flags(_ms(2024, 1, 13, 12, 0))                # 周六
    assert f.active_ids() == ()
    st_ = f["london"]
    assert st_.minutes_to_open is not None and st_.minutes_to_open > 0
    assert st_.minutes_since_close is not None and st_.minutes_since_close > 0


def test_session_flags_expose_no_time_fields():
    """接口设计：SessionState 只有布尔与分钟数，拿不到任何时刻/小时。"""
    f = CK.sessions.flags(_ms(2024, 1, 16, 14, 0))
    for sid in ("asia", "london", "ny"):
        for fld in fields(f[sid]):
            v = getattr(f[sid], fld.name)
            assert isinstance(v, (bool, float, type(None))), (sid, fld.name, type(v))


def test_clock_namespace_exports_no_server_time():
    assert not any("broker" in n.lower() or "server" in n.lower()
                   for n in clock.__all__)


# ---------- 市场开放判定（COMEX 维护窗口随美国 DST 漂移）----------

MH = CK.market_hours

def test_weekend_boundaries_summer():
    # EDT：周五 17:00 ET = 21:00 UTC 收；周日 18:00 ET = 22:00 UTC 开
    assert MH.is_open(_ms(2024, 7, 19, 20, 59))
    assert not MH.is_open(_ms(2024, 7, 19, 21, 0))
    assert not MH.is_open(_ms(2024, 7, 21, 21, 59))
    assert MH.is_open(_ms(2024, 7, 21, 22, 0))


def test_weekend_boundaries_winter():
    # EST：周五 22:00 UTC 收；周日 23:00 UTC 开
    assert MH.is_open(_ms(2024, 1, 19, 21, 59))
    assert not MH.is_open(_ms(2024, 1, 19, 22, 0))
    assert not MH.is_open(_ms(2024, 1, 21, 22, 59))
    assert MH.is_open(_ms(2024, 1, 21, 23, 0))


def test_daily_maintenance_break_drifts_with_us_dst():
    assert not MH.is_open(_ms(2024, 1, 16, 22, 30))   # EST：22–23 UTC 闭
    assert MH.is_open(_ms(2024, 1, 16, 21, 30))
    assert not MH.is_open(_ms(2024, 7, 16, 21, 30))   # EDT：21–22 UTC 闭
    assert MH.is_open(_ms(2024, 7, 16, 20, 30))
    assert MH.is_open(_ms(2024, 7, 16, 22, 0))


def test_christmas_monday_sunday_evening_closed():
    # 2017-12-25 为周一全闭市：前一个周日晚不开盘（tick 数据已验证），当晚 18:00 ET 恢复
    assert not MH.is_open(_ms(2017, 12, 24, 23, 30))
    assert not MH.is_open(_ms(2017, 12, 25, 12, 0))
    assert not MH.is_open(_ms(2017, 12, 25, 22, 59))
    assert MH.is_open(_ms(2017, 12, 25, 23, 0))


def test_good_friday_full_close():
    assert not MH.is_open(_ms(2024, 3, 29, 12, 0))
    assert MH.is_open(_ms(2024, 3, 28, 12, 0))


def test_early_close_holidays():
    # MLK 2024-01-15：13:00 EST（18:00 UTC）起闭市，23:00 UTC 恢复
    assert MH.is_open(_ms(2024, 1, 15, 17, 59))
    assert not MH.is_open(_ms(2024, 1, 15, 18, 0))
    assert MH.is_open(_ms(2024, 1, 15, 23, 0))
    # 感恩节次日 2014-11-28：13:45 EST（18:45 UTC）起闭市
    assert MH.is_open(_ms(2014, 11, 28, 18, 44))
    assert not MH.is_open(_ms(2014, 11, 28, 18, 45))


def test_holiday_calendar_observance_rules():
    full_2021, _ = us_metal_holidays(2021)
    assert date(2021, 12, 24) in full_2021          # 圣诞落周六 → 补前一个周五
    full_2022, early_2022 = us_metal_holidays(2022)
    assert date(2022, 12, 26) in full_2022          # 圣诞落周日 → 补下周一
    assert date(2022, 6, 20) in early_2022          # Juneteenth 2022 起观察（周日补周一）
    _, early_2021 = us_metal_holidays(2021)
    assert date(2021, 6, 18) not in early_2021 and date(2021, 6, 21) not in early_2021
    full_2023, _ = us_metal_holidays(2023)
    assert date(2023, 1, 2) in full_2023            # 元旦落周日 → 补下周一
    full_2022b, _ = us_metal_holidays(2022)
    assert date(2022, 1, 1) not in full_2022b       # 元旦落周六 → 不补假


# ---------- broker 时区：只认配置声明 ----------

def test_broker_clock_ny_offset():
    bc = BrokerClock(ny_offset_hours=7)
    # server 午夜 = COMEX 17:00 ET 收盘（GMT+2/+3 跟随美国 DST 的意义所在）
    assert bc.server_naive_to_utc_ms(datetime(2024, 1, 16, 0, 0)) == _ms(2024, 1, 15, 22, 0)
    assert bc.server_naive_to_utc_ms(datetime(2024, 7, 16, 0, 0)) == _ms(2024, 7, 15, 21, 0)
    ts = _ms(2024, 7, 15, 21, 0)
    assert bc.utc_ms_to_server_naive(ts) == datetime(2024, 7, 16, 0, 0)


def test_broker_clock_iana_tz():
    bc = BrokerClock(tz_name="Europe/Prague")
    assert bc.server_naive_to_utc_ms(datetime(2024, 1, 16, 1, 0)) == _ms(2024, 1, 16, 0, 0)


def test_broker_clock_dst_fallback_ambiguity():
    """DST 回拨小时的 naive server 时间有歧义：fold 必须显式区分两个 UTC
    瞬间，且歧义可检测（Codex 审查 2026-07-25）。2024-11-03 NY 回拨，
    server(NY+7) 的 08:30 出现两次。"""
    bc = BrokerClock(ny_offset_hours=7)
    amb = datetime(2024, 11, 3, 8, 30)
    assert bc.server_naive_is_ambiguous(amb)
    t0 = bc.server_naive_to_utc_ms(amb, fold=0)
    t1 = bc.server_naive_to_utc_ms(amb, fold=1)
    assert t1 - t0 == 3_600_000                 # 两个瞬间恰差一小时
    # 往返：两个 UTC 瞬间都映射回同一 naive server 时刻（歧义的本质）
    assert bc.utc_ms_to_server_naive(t0) == amb
    assert bc.utc_ms_to_server_naive(t1) == amb
    assert not bc.server_naive_is_ambiguous(datetime(2024, 11, 3, 12, 30))


def test_broker_clock_requires_explicit_declaration():
    with pytest.raises(ValueError):
        BrokerClock()
    with pytest.raises(ValueError):
        BrokerClock(tz_name="Europe/Prague", ny_offset_hours=7)
    with pytest.raises(ValueError):
        BrokerClock(ny_offset_hours=7).server_naive_to_utc_ms(
            datetime(2024, 1, 16, tzinfo=UTC))    # aware 输入拒绝


# ---------- QA 切换到正式日历后的缺口行为 ----------

def _ticks(ts_list):
    n = len(ts_list)
    return pl.DataFrame({
        "ts_utc_ms": ts_list,
        "bid": [2000.0] * n, "ask": [2000.5] * n,
        "bid_vol": [1.0] * n, "ask_vol": [1.0] * n,
    })


def test_qa_weekend_gap_not_reported_summer():
    """夏令时周末（Fri 21:00 → Sun 22:00 UTC）不再是缺口——M1 近似规则的主要误报源。"""
    from engine.data.qa import month_qa
    ts = [_ms(2024, 7, 19, 20, 59), _ms(2024, 7, 21, 22, 0, 30)]
    assert month_qa(_ticks(ts), "XAUUSD", 2024, 7).n_gaps == 0


def test_qa_gap_after_sunday_open_is_reported():
    """周日开盘后的真实缺失仍然要报：闭市解释不了的部分按流动分钟计。"""
    from engine.data.qa import month_qa
    ts = [_ms(2024, 7, 19, 20, 0), _ms(2024, 7, 21, 23, 0)]   # 开盘后缺 60 分钟
    qa = month_qa(_ticks(ts), "XAUUSD", 2024, 7)
    assert qa.n_gaps == 1
    assert qa.gap_minutes_total == pytest.approx(60.0, abs=1.5)


def test_qa_gap_fully_inside_preclose_band_tolerated():
    """完全落在收盘前宽容带内部的空档不计缺口——旧实现只在查询区间跨过
    收盘时才裁带，带内 10 分钟空档被误报（Codex 审查 2026-07-25）。
    2024-01-16（周二）21:10–21:20 UTC = 16:10–16:20 EST，位于 17:00 EST
    收盘前 60 分钟带内。"""
    from engine.data.qa import month_qa
    ts = [_ms(2024, 1, 16, 21, 10), _ms(2024, 1, 16, 21, 20)]
    assert month_qa(_ticks(ts), "XAUUSD", 2024, 1).n_gaps == 0
