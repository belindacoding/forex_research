"""M3 --paranoid 测试（验收硬条款）：诚实策略通过；故意含未来函数的
策略——"全样本标准化"型泄漏——被截断重跑捕获（铁律 2 第 3 层）。"""

from datetime import UTC, datetime

from engine.backtest import AccountConfig, Open, RiskConfig, Tick, TickExecutor
from engine.backtest.engine import BacktestEngine
from engine.backtest.paranoid import default_probes, paranoid_check
from engine.clock import load_symbol_clock
from engine.cost import CostConfig, CostModel
from engine.registry import SymbolSpec


def _ms(*args) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def _spec() -> SymbolSpec:
    return SymbolSpec.model_validate({
        "symbol": "TEST", "asset_class": "metal",
        "base_ccy": "XAU", "quote_ccy": "USD", "profit_ccy": "USD", "margin_ccy": "USD",
        "tick_size": 0.01, "tick_value": 1.0, "contract_size": 100,
        "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100.0,
        "stops_level_points": 0, "freeze_level_points": 0,
        "filling_modes": ["IOC"], "account_margin_mode": "hedging",
        "swap": {"mode": "points", "long": -10.0, "short": 5.0,
                 "triple_day": "wednesday",
                 "charge_time": "17:00 America/New_York"},
        "spec_valid_from": "2026-01-01", "broker_aliases": {"ftmo": "TEST"},
        "sessions": [], "structural_events": [], "regime_breaks": [],
        "data_sources": {"tick": {"provider": "dukascopy", "symbol": "TEST",
                                  "start": "2020-01-01"}},
        "market_structure_doc": "docs/market-structure/test.md",
    })


T0 = _ms(2024, 1, 16, 8, 0)
S = 1000


def _ticks(n_bars: int = 12) -> list[Tick]:
    """每分钟两个 tick，收盘价线性上行 2000, 2001, …——均值随截断点移动，
    全样本标准化型泄漏必然改变早期决策。"""
    ticks = []
    for i in range(n_bars):
        px = 2000.0 + i
        ticks.append(Tick(T0 + i * 60 * S, px, px + 0.05))
        ticks.append(Tick(T0 + i * 60 * S + 30 * S, px, px + 0.05))
    ticks.append(Tick(T0 + n_bars * 60 * S, 2000.0 + n_bars, 2000.05 + n_bars))
    return ticks


def _run_with(strategy_factory):
    """契约：每次调用从给定 ticks 重建引擎、策略与特征。"""
    def run_fn(ticks: list[Tick]):
        spec = _spec()
        cost = CostModel(CostConfig(commission_per_side_usd_per_lot=0.0),
                         swap=spec.swap, tick_value=spec.tick_value,
                         tick_size=spec.tick_size)
        account = AccountConfig(balance_usd=1_000_000.0, leverage=100.0)
        executor = TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account)
        eng = BacktestEngine(symbol="TEST", executor=executor, account=account,
                             clock=load_symbol_clock("XAUUSD"))
        res = eng.run(ticks, strategy_factory(ticks))
        return res.exec_result.decisions
    return run_fn


class HonestStrategy:
    """在线均值（只用已收盘 bar）——无未来函数。"""
    params: dict = {}
    declared_state: dict = {}

    def __init__(self, _ticks_unused) -> None:
        pass

    def on_bar(self, ctx, state):
        closes = [ctx.hist[i].close for i in range(len(ctx.hist))]
        mean = sum(closes) / len(closes)
        if ctx.hist[0].close > mean and not ctx.positions:
            return [Open(1, 1.0, ctx.hist[0].close - 1.0, None,
                         f"h{len(ctx.hist)}")], state
        return [], state


class FullSampleLeak:
    """故意的未来函数：阈值 = 全样本收盘均值（在构造时用整段数据计算）。
    截断重跑时均值改变 → 早期决策翻转 → 必须被 paranoid 捕获。"""
    params: dict = {}
    declared_state: dict = {}

    def __init__(self, ticks: list[Tick]) -> None:
        self._threshold = sum(t.bid for t in ticks) / len(ticks)   # 泄漏点

    def on_bar(self, ctx, state):
        if ctx.hist[0].close > self._threshold and not ctx.positions:
            return [Open(1, 1.0, ctx.hist[0].close - 1.0, None,
                         f"l{len(ctx.hist)}")], state
        return [], state


def test_honest_strategy_passes_paranoid():
    ticks = _ticks()
    report = paranoid_check(_run_with(HonestStrategy), ticks,
                            default_probes(ticks, n=3))
    assert report.passed, report.violations
    assert report.n_probes == 3


def test_full_sample_normalization_leak_caught():
    ticks = _ticks()
    report = paranoid_check(_run_with(FullSampleLeak), ticks,
                            default_probes(ticks, n=3))
    assert not report.passed
    v = report.violations[0]
    assert v.full_decision != v.truncated_decision       # 分歧证据可指认


def test_nondeterministic_run_fn_caught():
    """确定性预检：同输入两次运行结果不同（跨 run 状态污染/隐藏随机源）
    必须直接判不通过。"""
    ticks = _ticks()
    calls = {"n": 0}

    def flaky_run_fn(ts):
        calls["n"] += 1
        # 第二次调用凭空多出一个决策——模拟状态污染
        strategy_cls = HonestStrategy if calls["n"] == 1 else FullSampleLeak
        return _run_with(lambda t: strategy_cls(t))(ts)

    report = paranoid_check(flaky_run_fn, ticks, default_probes(ticks, n=2))
    assert not report.passed
    assert not report.deterministic


def test_strategy_level_interface_denies_data_channel():
    """paranoid_check_strategy：工厂零参数——被检策略在构造时没有数据
    通道，"构造时捕获全样本预计算值"无法经合规接口表达（Codex 三审：
    闭包走私由接口收缩 + S5 adversary 负责，而非假装进程内可全防）。"""
    from engine.backtest.paranoid import paranoid_check_strategy
    from engine.backtest import AccountConfig, RiskConfig, TickExecutor
    from engine.backtest.engine import BacktestEngine
    from engine.cost import CostConfig, CostModel
    from engine.clock import load_symbol_clock

    def build_engine():
        spec = _spec()
        cost = CostModel(CostConfig(commission_per_side_usd_per_lot=0.0),
                         swap=spec.swap, tick_value=spec.tick_value,
                         tick_size=spec.tick_size)
        account = AccountConfig(balance_usd=1_000_000.0, leverage=100.0)
        return BacktestEngine(
            symbol="TEST", account=account, clock=load_symbol_clock("XAUUSD"),
            executor=TickExecutor(spec, cost, RiskConfig(usd_per_r=100.0), account))

    ticks = _ticks()
    report = paranoid_check_strategy(build_engine, lambda: HonestStrategy(None),
                                     ticks, default_probes(ticks, n=2))
    assert report.passed and report.deterministic


def test_empty_probes_fail():
    """零次检查不等于通过（Codex 四审）。"""
    report = paranoid_check(lambda ts: [], _ticks(), [])
    assert not report.passed and report.n_probes == 0
