"""Phase 4b — load the graph model into Neo4j with idempotent, batched ``MERGE``.

Running it twice leaves the database unchanged:

* every node is ``MERGE``d on ``(:Entity {id})``, which has a uniqueness constraint;
* every relationship is ``MERGE``d on ``(src)-[:TYPE]->(dst)``, so it has at most one
  instance per pair and type (``graph_model`` already aggregated qualifier spans);
* properties are overwritten with ``SET``, never appended.

``source_dataset`` is written only when a node is created, so it records the first
dataset that created the node. ``source_datasets`` accumulates every dataset that has
touched the node, which is how a merged Biology + Physics graph shows overlaps.

Connection settings come from ``NEO4J_URI``, ``NEO4J_USER`` and ``NEO4J_PASSWORD``
(see ``.env.example``).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, LiteralString, cast

import pandas as pd
from neo4j import Driver, GraphDatabase, ManagedTransaction

from kg.graph_model import NODE_LABELS, REL_TYPES, _clean

log = logging.getLogger(__name__)

BATCH = 2000

CONSTRAINTS = [
    "CREATE CONSTRAINT entity_id IF NOT EXISTS FOR (n:Entity) REQUIRE n.id IS UNIQUE",
    "CREATE CONSTRAINT person_qid IF NOT EXISTS FOR (n:Person) REQUIRE n.qid IS UNIQUE",
]

INDEXES = [
    "CREATE INDEX entity_qid IF NOT EXISTS FOR (n:Entity) ON (n.qid)",
    "CREATE INDEX entity_name IF NOT EXISTS FOR (n:Entity) ON (n.name)",
    "CREATE INDEX person_name IF NOT EXISTS FOR (n:Person) ON (n.name)",
    "CREATE INDEX person_birth_year IF NOT EXISTS FOR (n:Person) ON (n.birth_year)",
    "CREATE INDEX person_is_biologist IF NOT EXISTS FOR (n:Person) ON (n.is_biologist)",
    "CREATE INDEX person_category IF NOT EXISTS FOR (n:Person) ON (n.biologist_category)",
    "CREATE INDEX received_year IF NOT EXISTS FOR ()-[r:RECEIVED]-() ON (r.year)",
    (
        "CREATE FULLTEXT INDEX entity_text IF NOT EXISTS FOR (n:Person|Institution|Field|"
        "Award|Country|Place|Work|Occupation) ON EACH [n.name, n.description]"
    ),
]

NODE_QUERY = """
UNWIND $rows AS r
MERGE (n:Entity {{id: r.id}})
  ON CREATE SET n.source_dataset = r.source_dataset
SET n += r.props,
    n.source_datasets = CASE
      WHEN r.source_dataset IN coalesce(n.source_datasets, []) THEN n.source_datasets
      ELSE coalesce(n.source_datasets, []) + r.source_dataset END
SET n{labels}
"""

EDGE_QUERY = """
UNWIND $rows AS r
MATCH (a:Entity {{id: r.src}})
MATCH (b:Entity {{id: r.dst}})
MERGE (a)-[e:{rtype}]->(b)
SET e += r.props
"""


def load_dotenv(path: Path = Path(".env")) -> None:
    """Load ``KEY=value`` lines from a local ``.env`` (gitignored) without overriding env."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def driver_from_env() -> Driver:
    """Create a driver from ``NEO4J_*`` env vars or ``.env`` (defaults match docker-compose)."""
    load_dotenv()
    uri = os.environ.get("NEO4J_URI", "bolt://localhost:7688")
    user = os.environ.get("NEO4J_USER", "neo4j")
    pwd = os.environ.get("NEO4J_PASSWORD", "biokg-local-dev")
    return GraphDatabase.driver(uri, auth=(user, pwd))


def wait_for(driver: Driver, timeout: float = 120.0) -> None:
    """Block until Neo4j accepts connections."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            driver.verify_connectivity()
            return
        except Exception:  # noqa: BLE001 — any startup error means "not yet"
            if time.monotonic() > deadline:
                raise
            time.sleep(2)


def _chunks(rows: Sequence[dict[str, Any]], n: int = BATCH) -> Iterator[Sequence[dict[str, Any]]]:
    for i in range(0, len(rows), n):
        yield rows[i : i + n]


def _write(tx: ManagedTransaction, query: str, rows: list[dict[str, Any]]) -> None:
    """Run one batched write; queries are built only from whitelisted labels/types."""
    tx.run(cast(LiteralString, query), rows=rows).consume()


def node_rows(nodes: pd.DataFrame) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """Group node rows by label set; each row is ``{id, source_dataset, props}``."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    skip = {"id", "labels", "source_dataset"}
    for r in nodes.to_dict("records"):
        labels = tuple(sorted(str(x) for x in r["labels"]))
        bad = set(labels) - set(NODE_LABELS)
        if bad:
            raise ValueError(f"unknown labels {bad}")
        props = {k: _clean(v) for k, v in r.items() if k not in skip}
        props = {k: v for k, v in props.items() if v is not None}
        groups.setdefault(labels, []).append(
            {"id": r["id"], "source_dataset": r["source_dataset"], "props": props}
        )
    return groups


def edge_rows(edges: pd.DataFrame) -> dict[str, list[dict[str, Any]]]:
    """Group edge rows by relationship type; each row is ``{src, dst, props}``."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in edges.to_dict("records"):
        if r["type"] not in REL_TYPES:
            raise ValueError(f"unknown relationship type {r['type']}")
        props = {
            k: _clean(r.get(k))
            for k in ("start_year", "end_year", "year", "n_statements", "evidence")
        }
        props = {k: v for k, v in props.items() if v is not None}
        groups.setdefault(str(r["type"]), []).append(
            {"src": r["src"], "dst": r["dst"], "props": props}
        )
    return groups


def load(driver: Driver, nodes: pd.DataFrame, edges: pd.DataFrame, database: str = "neo4j") -> None:
    """Create the schema, then ``MERGE`` all nodes and relationships."""
    with driver.session(database=database) as s:
        for q in CONSTRAINTS + INDEXES:
            s.run(q).consume()
        s.run("CALL db.awaitIndexes(300)").consume()

        for labels, rows in node_rows(nodes).items():
            q = NODE_QUERY.format(labels="".join(f":{lbl}" for lbl in labels))
            for chunk in _chunks(rows):
                s.execute_write(_write, q, list(chunk))
            log.info("nodes %-28s %6d", ":".join(labels), len(rows))

        for rtype, rows in edge_rows(edges).items():
            q = EDGE_QUERY.format(rtype=rtype)
            for chunk in _chunks(rows):
                s.execute_write(_write, q, list(chunk))
            log.info("edges %-28s %6d", rtype, len(rows))


def db_counts(driver: Driver, database: str = "neo4j") -> dict[str, Any]:
    """Count nodes per label and relationships per type as stored in Neo4j."""
    with driver.session(database=database) as s:
        labels = {
            r["label"]: r["n"]
            for r in s.run(
                "MATCH (n:Entity) UNWIND labels(n) AS label "
                "WITH label, count(*) AS n WHERE label <> 'Entity' "
                "RETURN label, n ORDER BY n DESC"
            )
        }
        rels = {
            r["t"]: r["n"]
            for r in s.run("MATCH ()-[e]->() RETURN type(e) AS t, count(*) AS n ORDER BY n DESC")
        }
        total_nodes = s.run("MATCH (n:Entity) RETURN count(n) AS n").single()
        total_rels = s.run("MATCH ()-[e]->() RETURN count(e) AS n").single()
        missing_ds = s.run(
            "MATCH (n:Entity) WHERE n.source_dataset IS NULL RETURN count(n) AS n"
        ).single()
    return {
        "nodes": total_nodes["n"] if total_nodes else 0,
        "relationships": total_rels["n"] if total_rels else 0,
        "nodes_by_label": labels,
        "relationships_by_type": rels,
        "nodes_missing_source_dataset": missing_ds["n"] if missing_ds else 0,
    }


def run(graph_dir: Path, report: Path, twice: bool = False) -> dict[str, Any]:
    """Load ``graph_dir`` into Neo4j and write a load report with counts from the database.

    With ``twice=True`` the load runs a second time, and the report records whether the
    counts changed, as evidence that the load is idempotent.
    """
    nodes = pd.read_parquet(graph_dir / "nodes.parquet")
    edges = pd.read_parquet(graph_dir / "edges.parquet")
    driver = driver_from_env()
    try:
        wait_for(driver)
        t0 = time.monotonic()
        load(driver, nodes, edges)
        first = db_counts(driver)
        out: dict[str, Any] = {
            "load_seconds": round(time.monotonic() - t0, 1),
            "expected": {"nodes": int(len(nodes)), "relationships": int(len(edges))},
            **first,
        }
        if twice:
            load(driver, nodes, edges)
            second = db_counts(driver)
            out["idempotent"] = second == first
    finally:
        driver.close()
    out["matches_expected"] = (
        out["nodes"] == out["expected"]["nodes"]
        and out["relationships"] == out["expected"]["relationships"]
    )
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(out, indent=2) + "\n")
    log.info("load report: %s", json.dumps(out))
    return out


def main() -> None:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    logging.getLogger("neo4j").setLevel(logging.WARNING)
    ap.add_argument("--graph", type=Path, default=Path("data/processed/graph"))
    ap.add_argument("--report", type=Path, default=Path("reports/neo4j_load.json"))
    ap.add_argument("--twice", action="store_true", help="load twice and check idempotency")
    args = ap.parse_args()
    run(args.graph, args.report, args.twice)


if __name__ == "__main__":
    main()
