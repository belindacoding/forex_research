.PHONY: setup hooks check test paranoid

setup: hooks
	uv sync

hooks:
	git config core.hooksPath .githooks
	chmod +x .githooks/pre-commit

check:
	uv run python tools/validate_registry.py symbols/
	uv run python tools/check_rulesets.py rulesets/
	uv run pytest -q

test:
	uv run pytest -q

# --paranoid 机制自检（engine/backtest/paranoid.py：截断→重建→重跑→比对）。
# 按策略逐一跑 paranoid 的工具入口随 M5 假设流水线交付；在那之前，
# 策略侧调用 paranoid_check(run_fn, ticks, default_probes(ticks)) 自查。
paranoid:
	uv run pytest tests/test_paranoid.py -q
