"""M5：策略编写契约静态检查（随机性施种源、无时钟、无数据入口）。"""

from pathlib import Path

import pytest

from engine.pipeline.contract_check import (ContractViolation,
                                            check_strategy_source)


def _check(tmp_path: Path, src: str):
    p = tmp_path / "strat.py"
    p.write_text(src, encoding="utf-8")
    return check_strategy_source(p)


CLEAN = """
import random
import numpy as np
from engine.backtest import Open

def factory(params):
    class S:
        params_spec = {}
        declared_state = {}
        def on_bar(self, ctx, state):
            if random.random() < 0.5 and np.random.normal() > 0:
                return [Open(1, 1.0, ctx.hist[0].close - 1.0, None, "t")], state
            return [], state
    return S()
"""


def test_clean_strategy_passes(tmp_path):
    _check(tmp_path, CLEAN)                          # 不抛 = 通过


@pytest.mark.parametrize("snippet,pat", [
    ("import numpy as np\nrng = np.random.default_rng()", "default_rng"),
    ("from numpy.random import default_rng", "default_rng"),
    ("import numpy as np\ng = np.random.Generator(np.random.PCG64(1))", "PCG64|Generator"),
    ("import secrets\nx = secrets.token_hex(8)", "secrets"),
    ("import random\nr = random.Random(42)", "random.Random"),
    ("import random\nr = random.SystemRandom()", "SystemRandom"),
    ("from datetime import datetime\nt = datetime.now()", "datetime.now"),
    ("import time\nt = time.time()", "time"),
    ("import polars as pl\ndf = pl.read_parquet('data/x.parquet')", "read_parquet"),
    ("import polars as pl\nlf = pl.scan_parquet('data/x.parquet')", "scan_parquet"),
    ("f = open('data/curated/x.bin', 'rb')", "open"),
    ("import subprocess\nsubprocess.run(['ls'])", "subprocess"),
    ("import httpx", "httpx"),
    ("import os\nx = os.urandom(8)", "urandom"),
])
def test_violations_rejected(tmp_path, snippet, pat):
    with pytest.raises(ContractViolation, match=pat):
        _check(tmp_path, snippet)


def test_violation_reports_line_numbers(tmp_path):
    src = "import random\n\nx = random.SystemRandom()\n"
    with pytest.raises(ContractViolation, match="L3"):
        _check(tmp_path, src)
