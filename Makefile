PY := uv run python
.PHONY: all setup clean-data test lint fmt

all: clean-data

setup:
	uv venv --python 3.11
	uv pip install -e ".[dev]"

## Phase 1 — clean + dedupe raw CSV
clean-data: data/interim/people_clean.parquet
data/interim/people_clean.parquet: data/raw/biologist.csv src/kg/clean.py src/kg/dates.py
	$(PY) -m kg.clean

test:
	uv run pytest -q

lint:
	uv run ruff check src tests
	uv run black --check src tests
	uv run mypy

fmt:
	uv run ruff check --fix src tests
	uv run black src tests
