.PHONY: setup hooks check test paranoid

setup: hooks
	uv sync

hooks:
	git config core.hooksPath .githooks
	chmod +x .githooks/pre-commit

check:
	uv run python tools/validate_registry.py symbols/
	uv run pytest -q

test:
	uv run pytest -q

paranoid:
	@echo "✗ --paranoid 未来函数检测在 M3 交付，当前不可用（防止误以为已检查）" >&2
	@exit 1
