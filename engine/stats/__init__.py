"""统计协议（PROJECT_SPEC.md §8）：只有名称没有公式的统计模块等于没有。

- dsr          Deflated Sharpe Ratio（Bailey & López de Prado 2014，§8.1）
- walkforward  anchored/rolling 折、purge/embargo、WF efficiency（§8.2）
- holdout      holdout 锁定边界（manifest 声明）与分区锁判定（§8.3）
- s2           S2 条件分布分析工具包（分层统计/bootstrap CI/置换检验）
"""

from engine.stats.dsr import (  # noqa: F401
    STATS_DSR_VERSION,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    probabilistic_sharpe_ratio,
    sharpe_moments,
)
from engine.stats.walkforward import (  # noqa: F401
    STATS_WF_VERSION,
    Fold,
    make_folds,
    walk_forward_efficiency,
)
