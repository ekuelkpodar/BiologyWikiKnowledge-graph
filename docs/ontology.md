# Ontology and graph schema

The graph exists in two forms, both built from the same tables
(`data/processed/graph/{nodes,edges}.parquet`, made by `kg.graph_model`):

| Form | Built by | Used for |
|---|---|---|
| **Neo4j property graph** | `python -m kg.load_neo4j` | analytics, graph ML, GraphRAG (text-to-Cypher), web app |
| **RDF / OWL** (Turtle) | `python -m kg.export_rdf` | linked-data interoperability, SPARQL, reasoning |

The schema is defined in [`ontology/bio_kg.ttl`](../ontology/bio_kg.ttl), written in RDFS/OWL. The
RDF export fails if the data uses any class or predicate that the ontology does not declare.

## Schema diagram

```mermaid
graph LR
  P((Person))
  I[Institution]
  F[Field]
  A[Award]
  C[Country]
  PL[Place]
  W[Work]
  O[Occupation]

  P -- "ADVISED" --> P
  P -- "STUDENT_OF" --> P
  P -- "INFLUENCED" --> P
  P -- "EDUCATED_AT {start_year, end_year}" --> I
  P -- "EMPLOYED_BY {start_year, end_year}" --> I
  P -- "RECEIVED {year}" --> A
  P -- "WORKS_IN" --> F
  P -- "AUTHORED" --> W
  P -- "HAS_OCCUPATION" --> O
  P -- "CITIZEN_OF" --> C
  P -- "BORN_IN" --> PL
  P -- "DIED_IN" --> PL
  I -- "LOCATED_IN" --> C
  PL -- "LOCATED_IN" --> C
```

## Current counts

<!-- counts:start -->
From `reports/neo4j_load.json`: **22,039 nodes** and **91,153 relationships**. Idempotent reload: `True`.

| Node label | Count |
|---|---|
| `:Person` | 8,090 |
| `:Institution` | 4,015 |
| `:Place` | 3,607 |
| `:Award` | 2,810 |
| `:Field` | 1,579 |
| `:Occupation` | 966 |
| `:Work` | 784 |
| `:Country` | 319 |

| Relationship | Count |
|---|---|
| `:HAS_OCCUPATION` | 24,310 |
| `:RECEIVED` | 12,310 |
| `:EDUCATED_AT` | 10,661 |
| `:EMPLOYED_BY` | 9,405 |
| `:LOCATED_IN` | 7,702 |
| `:WORKS_IN` | 7,471 |
| `:CITIZEN_OF` | 7,080 |
| `:BORN_IN` | 5,134 |
| `:DIED_IN` | 2,802 |
| `:ADVISED` | 2,401 |
| `:AUTHORED` | 791 |
| `:STUDENT_OF` | 667 |
| `:INFLUENCED` | 419 |
<!-- counts:end -->

## Design decisions

**1. Identity is the Wikidata QID, namespaced (`id = "wd:Q1035"`).**
Every node carries the shared label `:Entity`, with a uniqueness constraint on `id`. In RDF,
instances use the Wikidata IRIs directly (`http://www.wikidata.org/entity/Q1035`). This has two
consequences:
- The sibling *PhysicsWikiKnowledge-graph* dataset can be loaded into the same database
  without any entity-resolution step. A scientist who appears in both lists becomes **one node**.
- The RDF can be federated with Wikidata as is.

**2. Provenance is stored on every node.**
- `source_dataset` is set only when a node is created (`ON CREATE SET`). It records which
  dataset introduced the node.
- `source_datasets` is a set that every load appends to without duplicates.

After a Biology + Physics merge, `WHERE size(n.source_datasets) > 1` lists the overlap. The load
report checks that `nodes_missing_source_dataset = 0`.

**3. Node types come from roles, not from `P31`.**
Wikidata's `instance of` is noisy: a university can be typed as "public research university",
"organization" or "building". A node is therefore labelled by **the role it plays in a claim**:
- whatever someone was *educated at* or *employed by* is an `:Institution`;
- the object of `P166` is an `:Award`;
- and so on for the other node types.

A node can carry several labels. For example, Kenya is both `:Place` (recorded as someone's
birthplace) and `:Country` (a citizenship). 129 entities carry more than one label, most often
Country + Place (66) or Field + Occupation (36). In RDF this is expressed as several `rdf:type` triples, and `bkg:Country
rdfs:subClassOf bkg:Place`.

**4. Mentorship has a single, consistent direction.**
Wikidata records advising from both ends: `P184` (doctoral advisor) and `P185` (doctoral
student). Phase 2 normalises both ends into one edge per pair:

| Neo4j edge | Direction | Wikidata sources | OWL |
|---|---|---|---|
| `ADVISED` | advisor → student | P184 (reversed), P185 | `bkg:advised ≡ wdt:P185`, inverse `bkg:advisedBy ≡ wdt:P184` |
| `STUDENT_OF` | student → teacher | P1066, P802 (reversed) | `bkg:studentOf ≡ wdt:P1066`, inverse `bkg:hadStudent ≡ wdt:P802` |
| `INFLUENCED` | influencer → influenced | P737 (reversed) | inverse `bkg:influencedBy ≡ wdt:P737` |

The ontology also declares `bkg:mentored`, an `owl:TransitiveProperty` with `bkg:advised` and
`bkg:hadStudent` as sub-properties. An OWL reasoner can use it to materialise the full academic
descendant tree. Cypher gets the same result with `[:ADVISED*1..]`.

**5. Time qualifiers are edge properties in Neo4j and n-ary nodes in RDF.**
`EDUCATED_AT` and `EMPLOYED_BY` carry `start_year` and `end_year`, and `RECEIVED` carries `year`.
When Wikidata has several statements for the same person→institution pair (for example two
stints), they are collapsed into one edge:
- `start_year` is the earliest start, and `end_year` is the latest end;
- `n_statements` records how many statements were merged.

This keeps `MERGE` idempotent. In RDF the plain triple is always asserted, and edges with
qualifiers also get a `bkg:QualifiedRelation` node (`bkg:qualifies`, `bkg:relation`,
`bkg:target`, `bkg:startYear`, …). This mirrors Wikidata's statement model and works in plain
RDF 1.1, without RDF-star.

**6. Classifier output and data-quality flags are first-class properties.**
These properties all come from Phase 3 (see [data_quality.md](data_quality.md)):
- `is_biologist`, `is_biologist_confidence` and `biologist_category`;
- `anomaly_flags`;
- `birth_precision`, so that "c. 1885" is never treated as exact.

Queries can filter on them, e.g. `MATCH (p:Person {is_biologist: true})`.

**7. People who are only connected by mentorship are included but marked.**
The 5,379 seed people plus 2,711 one-hop mentors and students make 8,090 `:Person` nodes. Seed
people have `in_seed = true`. Population analytics filter on it, while lineage queries use
everyone.

## What is deliberately *not* modelled (yet)

- **Institution → city.** Only `LOCATED_IN` → country is modelled, from `P17`. City-level
  geography is available for birth and death places through their coordinates.
- **Organisation hierarchy**, such as "Harvard Medical School is part of Harvard University".
  This is why Harvard and Harvard Medical School show up as separate rows in the alma-mater
  query.
- **Statement-level references** (Wikidata `prov:wasDerivedFrom`). Provenance is kept at the
  dataset level only.

## Indexes and constraints (Neo4j)

| Kind | Target |
|---|---|
| uniqueness constraint | `(:Entity).id`, `(:Person).qid` |
| range index | `Entity.qid`, `Entity.name`, `Person.name`, `Person.birth_year`, `Person.is_biologist`, `Person.biologist_category`, `[:RECEIVED].year` |
| full-text index `entity_text` | `name` and `description` on every typed label (used for entity linking in GraphRAG) |

## Example queries

[`docs/queries.md`](queries.md) has 10 Cypher and 5 SPARQL queries with their real results.
