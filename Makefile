PY := uv run python
.PHONY: all setup clean-data enrich enrich-offline validate test lint fmt

all: clean-data enrich validate

setup:
	uv venv --python 3.11
	uv pip install -e ".[dev]"

## Phase 1 — clean + dedupe raw CSV
clean-data: data/interim/people_clean.parquet
data/interim/people_clean.parquet: data/raw/biologist.csv src/kg/clean.py src/kg/dates.py
	$(PY) -m kg.clean

## Phase 2 — Wikidata + Wikipedia enrichment (cached in data/raw/wikidata_cache)
enrich: data/processed/persons.parquet
data/processed/persons.parquet: data/interim/people_clean.parquet src/kg/enrich.py src/kg/wikiclient.py $(wildcard sparql/*.rq)
	$(PY) -m kg.enrich

enrich-offline:
	$(PY) -m kg.enrich --offline

## Phase 3 — biologist classifier, anomalies, entity checks, docs/data_quality.md
validate: data/processed/persons_validated.parquet
data/processed/persons_validated.parquet: data/processed/persons.parquet src/kg/validate.py data/gold/biologist_gold.csv
	$(PY) -m kg.validate

test:
	uv run pytest -q

lint:
	uv run ruff check src tests
	uv run black --check src tests
	uv run mypy

fmt:
	uv run ruff check --fix src tests
	uv run black src tests
