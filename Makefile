.PHONY: setup hooks check test paranoid

setup: hooks
	uv sync

hooks:
	git config core.hooksPath .githooks
	chmod +x .githooks/pre-commit

check:
	uv run python tools/validate_registry.py symbols/
	uv run python tools/check_rulesets.py rulesets/
	uv run python tools/validate_hypotheses.py
	uv run python tools/check_strategy_contract.py
	uv run python tools/ledger_anchor.py --verify-only
	uv run pytest -q

test:
	uv run pytest -q

# --paranoid 机制自检。生产入口（M5 起）：
#   uv run python -m engine.cli paranoid --config cfg.json --trial-id T-x \
#       --hypothesis-id H-xxx --partitions curated/ticks/...
# （子进程隔离 + 宏观 available_at 截断；S4 经 `crucible run` 自动前置。）
paranoid:
	uv run pytest tests/test_paranoid.py tests/test_pipeline_runner.py -q
