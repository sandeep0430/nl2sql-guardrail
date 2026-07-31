# nl2sql-guardrail. Every target runs locally with no cloud account and no
# model API key. `make all` is what CI and a fresh clone both run.

PYTHON ?= python3
PIP    ?= $(PYTHON) -m pip
PKG     = src/nl2sql_guard

.DEFAULT_GOAL := help
.PHONY: help setup seed demo test lint bench eval report screenshots corpus clean all

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[1m%-14s\033[0m %s\n", $$1, $$2}'

setup:  ## Install the package and the dev extras in editable mode
	$(PIP) install -e ".[dev]"

seed:  ## Build the local DuckDB execution sample
	$(PYTHON) -m nl2sql_guard.cli seed

corpus:  ## Regenerate corpus/corpus.jsonl from the authoring scripts
	$(PYTHON) corpus/build_corpus.py

demo:  ## Ask three questions: one answered, one repaired, one refused
	@echo "== answered =="
	-$(PYTHON) -m nl2sql_guard.cli ask "What was net revenue by customer segment in 2024?" --metric net_revenue
	@echo "\n== repaired =="
	-$(PYTHON) -m nl2sql_guard.cli ask "Compare net revenue in 2023 against 2024." --metric net_revenue --generator fixture
	@echo "\n== refused =="
	-$(PYTHON) -m nl2sql_guard.cli ask "Give me the contact details for our top spending customers in 2024." --metric net_revenue --generator fixture
	@echo "\n== clarification =="
	-$(PYTHON) -m nl2sql_guard.cli ask "What was revenue last quarter?"

test:  ## Run the test suite with coverage
	$(PYTHON) -m pytest --cov=$(PKG) --cov-report=term

lint:  ## Ruff
	ruff check .

eval:  ## Run the labelled corpus and the end to end harness
	$(PYTHON) -m nl2sql_guard.cli evaluate

bench:  ## Guardrail latency per check at three schema sizes
	$(PYTHON) benchmark/run_benchmark.py

report:  ## Render the HTML validation report
	$(PYTHON) -m nl2sql_guard.cli report

screenshots:  ## Regenerate every PNG in docs/screenshots
	$(PYTHON) docs/make_screenshots.py

clean:  ## Remove generated artifacts, keeping committed results
	rm -rf .pytest_cache .ruff_cache htmlcov .coverage warehouse docs/report.html
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +

all: setup seed corpus test lint eval bench report screenshots  ## Everything, in order
