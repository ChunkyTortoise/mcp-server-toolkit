.PHONY: all ci test lint fmt type-check install clean benchmark evals

all: lint test

ci: lint type-check test evals

install:
	pip install -U pip && pip install -e ".[all]" --group dev

test:
	python -m pytest tests/ -v --tb=short --cov=mcp_toolkit --cov-report=term-missing --cov-fail-under=80

lint:
	ruff check mcp_toolkit tests examples/servers

fmt:
	ruff format .

type-check:
	pyright mcp_toolkit examples/servers

benchmark:
	python benchmarks/bench_cache.py

evals:
	python evals/run_evals.py --verbose

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
