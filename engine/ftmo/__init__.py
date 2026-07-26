"""engine.ftmo — FTMO 规则模拟器（PROJECT_SPEC.md §7.8，M4）。

输入口径是账户路径 account_events.parquet（ts_utc_ms, balance_micro_usd,
equity_micro_usd），不是 closed trades。规则由 rulesets/ 下的 YAML 声明，
经 pydantic schema fail-closed 校验；Monte Carlo 按 §8.4 做日剖面
stationary block bootstrap + 路径级重放。
"""

from engine.ftmo.montecarlo import (FTMO_MC_VERSION, MonteCarloChallenge,
                                    MonteCarloConfig)
from engine.ftmo.ruleset import (FTMO_RULESET_SCHEMA_VERSION, Ruleset,
                                 age_warnings, load_ruleset, pct_amount_micro,
                                 ruleset_hash)
from engine.ftmo.simulator import (FTMO_SIM_VERSION, RULE_MAX_DAILY_LOSS,
                                   RULE_MAX_TOTAL_LOSS, AccountPathError,
                                   Breached, ChallengeSimulator, Incomplete,
                                   Passed)

__all__ = [
    "AccountPathError",
    "Breached",
    "ChallengeSimulator",
    "FTMO_MC_VERSION",
    "FTMO_RULESET_SCHEMA_VERSION",
    "FTMO_SIM_VERSION",
    "Incomplete",
    "MonteCarloChallenge",
    "MonteCarloConfig",
    "Passed",
    "RULE_MAX_DAILY_LOSS",
    "RULE_MAX_TOTAL_LOSS",
    "Ruleset",
    "age_warnings",
    "load_ruleset",
    "pct_amount_micro",
    "ruleset_hash",
]
