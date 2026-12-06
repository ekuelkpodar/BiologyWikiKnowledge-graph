PY := uv run python
.PHONY: all data setup clean-data enrich enrich-offline validate graph neo4j-up neo4j-down load rdf queries site serve test lint fmt

all: clean-data enrich validate graph rdf neo4j-up load queries site

# Everything that needs no Docker: the graph tables, the RDF export and the explorer site.
data: clean-data enrich validate graph rdf site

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

## Phase 4 — graph model, Neo4j load (idempotent), RDF export, example queries
graph: data/processed/graph/nodes.parquet
data/processed/graph/nodes.parquet: data/processed/persons_validated.parquet src/kg/graph_model.py src/kg/analytics.py
	$(PY) -m kg.graph_model

neo4j-up:
	docker compose up -d --wait neo4j

neo4j-down:
	docker compose down

load: graph
	$(PY) -m kg.load_neo4j --twice

rdf: graph
	$(PY) -m kg.export_rdf

queries:
	$(PY) -m kg.run_queries

## Phase 5 — static explorer + downloadable bundle in web/dist (no Docker, no Neo4j)
site: graph
	$(PY) -m kg.export_site

serve: site
	$(PY) -m http.server 8000 --directory web/dist

test:
	uv run pytest -q

lint:
	uv run ruff check src tests
	uv run black --check src tests
	uv run mypy

fmt:
	uv run ruff check --fix src tests
	uv run black src tests
