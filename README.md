# BiologyWikiKnowledge-graph

A knowledge graph of biologists built from Wikidata and Wikipedia. The pipeline cleans and
deduplicates a raw list of people tagged *biologist*, enriches them from Wikidata (batched
SPARQL) and Wikipedia intros, checks whether each person really is a biologist, and loads the
result into **Neo4j**. It also exports the graph as **RDF/OWL**.

The loaded graph has **22,039 nodes** and **91,153 relationships**:

| Nodes | Count | Relationships | Count |
|---|---:|---|---:|
| Person | 8,090 | HAS_OCCUPATION | 24,310 |
| Institution | 4,015 | RECEIVED | 12,310 |
| Place | 3,607 | EDUCATED_AT | 10,661 |
| Award | 2,810 | EMPLOYED_BY | 9,405 |
| Field | 1,579 | LOCATED_IN | 7,702 |
| Occupation | 966 | WORKS_IN | 7,471 |
| Work | 784 | CITIZEN_OF | 7,080 |
| Country | 319 | BORN_IN / DIED_IN | 5,134 / 2,802 |
| | | ADVISED / STUDENT_OF / INFLUENCED | 2,401 / 667 / 419 |
| | | AUTHORED | 791 |

## Explore it without Neo4j

`make data && make serve` builds a static explorer and opens it at **http://localhost:8000**.
It needs no Docker and no database: the whole graph ships as one JSON file (about 4 MB, under
1 MB compressed) and everything runs in the browser.

- **Browse**: search any node by name; filter people by century of birth, citizenship, field,
  gender and whether the classifier accepts them as a biologist. Filters live in the URL, so a
  view can be shared as a link.
- **Entity pages**: the Wikipedia intro, a drawing of the node's connections, the academic
  lineage (teachers going back, students going forward) and every relationship with its years.
- **Rankings**: most influential people, largest academic families, largest schools, and the
  institutions, awards, fields and birthplaces with the most people.
- **Find a path**: the shortest chain between any two nodes, e.g. from a living geneticist to
  Charles Darwin through advisors and teachers.
- **About & data**: counts, sources, and a download of the graph as Parquet, CSV and RDF
  (`web/dist/download/biokg-graph.zip`).

To put it online, set *Settings → Pages → Source* to **GitHub Actions** and run the
`publish-site` workflow. It rebuilds the graph from Wikidata and deploys `web/dist`.

### Graph analytics

`make graph` also computes these and stores them as node properties, so they are available in
Neo4j, in the download and in the explorer:

| Property | On | Meaning |
|---|---|---|
| `degree` | every node | Number of relationships |
| `influence_score` | people with a mentorship link | PageRank over advisor, teacher and influence links; the mean is 1.0 |
| `academic_descendants` | same | Students, their students, and so on (advisor and teacher links only) |
| `academic_generation` | same | Longest recorded chain of teachers above the person |
| `school_id`, `school_name` | same | Louvain cluster in the mentorship network, named after its top member |

```cypher
MATCH (p:Person) WHERE p.influence_score IS NOT NULL
RETURN p.name, p.influence_score, p.academic_descendants, p.school_name
ORDER BY p.influence_score DESC LIMIT 20
```

Wikidata records mentorship unevenly, so these numbers describe who is best documented.

## Screenshots

### Charles Darwin and everything connected to him

Awards, works he wrote, places he studied, his occupations, and the people he influenced and
who influenced him.

```cypher
MATCH (p:Person {name: 'Charles Darwin'})-[r]-(x)
RETURN p, r, x LIMIT 75
```

![Charles Darwin's neighbourhood in Neo4j Browser](docs/images/darwin-neighbourhood.png)

### Academic family trees (advisor → student, up to 3 generations)

Clicking a node opens its details: Wikidata ID, biologist confidence, dates, Wikipedia intro.

```cypher
MATCH path = (a:Person)-[:ADVISED*1..3]->(b:Person)
RETURN path LIMIT 100
```

![Doctoral advisor lineages](docs/images/advisor-lineages.png)

### Verified biologists, where they studied and their fields

```cypher
MATCH (p:Person {is_biologist: true})-[r:EDUCATED_AT|WORKS_IN]->(x)
RETURN p, r, x LIMIT 150
```

![Biologists linked to institutions and fields](docs/images/biologists-institutions.png)

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/), Docker, and Python 3.11. Without Docker, run
`make data` instead of `make all`: it builds everything except the Neo4j load.

```bash
make setup                 # create .venv and install the package with dev tools
cp .env.example .env       # Neo4j credentials (local-dev defaults)
make all                   # clean → enrich → validate → graph → rdf → Neo4j up → load → queries → site
```

Then open Neo4j Browser at **http://localhost:7475** and connect to `neo4j://localhost:7688`
with user `neo4j` and the `NEO4J_PASSWORD` from `.env`.

> **Port clash?** If another Neo4j already uses those ports, set `NEO4J_HTTP_PORT`,
> `NEO4J_BOLT_PORT` and `NEO4J_URI` in `.env` to free ports and run `make neo4j-up` again.

Data files under `data/processed/` are gitignored. `make all` rebuilds them; Wikidata
responses are cached in `data/raw/wikidata_cache`, and `make enrich-offline` re-runs
enrichment from that cache alone.

## Pipeline

| Phase | Command | Module | Output |
|---|---|---|---|
| 1. Clean and dedupe the raw CSV | `make clean-data` | `kg.clean` | `data/interim/people_clean.parquet` |
| 2. Enrich from Wikidata and Wikipedia | `make enrich` | `kg.enrich` | `data/processed/persons.parquet` and related tables |
| 3. Biologist classifier, anomaly and entity checks | `make validate` | `kg.validate` | `persons_validated.parquet`, [`docs/data_quality.md`](docs/data_quality.md) |
| 4. Graph model and analytics | `make graph` | `kg.graph_model`, `kg.analytics` | `data/processed/graph/{nodes,edges}.parquet`, `summary.json` |
| 4. Load Neo4j (idempotent) | `make neo4j-up load` | `kg.load_neo4j` | `reports/neo4j_load.json` |
| 4. Export RDF | `make rdf` | `kg.export_rdf` | `data/processed/rdf/bio_kg_data.ttl` |
| 4. Example queries | `make queries` | `kg.run_queries` | [`docs/queries.md`](docs/queries.md) |
| 5. Explorer site and data bundle | `make site` | `kg.export_site` | `web/dist/` |

`make load` loads the graph twice and checks that the second pass changes nothing.

## Data quality

Every person in the source list carries the Wikidata occupation *biologist*, but that tag alone
proves little. The Phase 3 classifier finds that **6.8–10.5% of them aren't biologists**: comic
book characters, politicians, writers and footballers who once studied biology. Details and the
method are in [`docs/data_quality.md`](docs/data_quality.md).

## Ontology and queries

- [`ontology/bio_kg.ttl`](ontology/bio_kg.ttl) defines the schema in RDFS/OWL. The RDF export
  fails if the data uses a class or predicate that the ontology doesn't declare. See
  [`docs/ontology.md`](docs/ontology.md).
- [`queries/cypher/`](queries/cypher) holds 10 Cypher queries, including the largest academic
  families, Nobel laureate lineages, the shortest path to Darwin, migration flows, and women in
  biology by century.
- [`queries/sparql/`](queries/sparql) holds 5 SPARQL queries over the RDF export.
- [`docs/queries.md`](docs/queries.md) shows every query with its real results.

## Development

```bash
make test     # pytest
make lint     # ruff, black --check, mypy
make fmt      # auto-fix
make neo4j-down
```

## License

MIT
