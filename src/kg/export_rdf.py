"""Phase 4c — export the graph model as RDF (Turtle) conforming to ``ontology/bio_kg.ttl``.

* Instances use Wikidata entity IRIs (``wd:Q…``), so the export can be merged with
  Wikidata or with a sibling dataset without any identity mapping.
* Each edge becomes a direct triple (``wd:Q1035 bkg:educatedAt wd:Q35794``). Edges that
  carry time qualifiers also get a ``bkg:QualifiedRelation`` node holding the
  start/end/point-in-time years. This mirrors Wikidata's statement model and keeps
  simple queries simple.
* ``check_against_ontology`` verifies that every class and predicate used in the data
  is declared in the ontology. CI runs it on a small fixture.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pandas as pd
from rdflib import RDF, RDFS, XSD, Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL

from kg.graph_model import _clean

log = logging.getLogger(__name__)

BKG = Namespace("http://example.org/biokg/ontology#")
BKGS = Namespace("http://example.org/biokg/statement/")
WD = Namespace("http://www.wikidata.org/entity/")
SCHEMA = Namespace("https://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

REL_TO_PREDICATE: dict[str, URIRef] = {
    "ADVISED": BKG.advised,
    "STUDENT_OF": BKG.studentOf,
    "INFLUENCED": BKG.influenced,
    "EDUCATED_AT": BKG.educatedAt,
    "EMPLOYED_BY": BKG.employedBy,
    "WORKS_IN": BKG.worksIn,
    "RECEIVED": BKG.received,
    "CITIZEN_OF": BKG.citizenOf,
    "BORN_IN": BKG.bornIn,
    "DIED_IN": BKG.diedIn,
    "LOCATED_IN": BKG.locatedIn,
    "AUTHORED": BKG.authored,
    "HAS_OCCUPATION": BKG.hasOccupation,
}

#: person property -> (predicate, xsd datatype or None for plain string)
PERSON_LITERALS: dict[str, tuple[URIRef, URIRef | None]] = {
    "birth_year": (BKG.birthYear, XSD.integer),
    "death_year": (BKG.deathYear, XSD.integer),
    "birth_precision": (BKG.birthPrecision, None),
    "death_precision": (BKG.deathPrecision, None),
    "vital_status": (BKG.vitalStatus, None),
    "gender": (BKG.gender, None),
    "sitelinks": (BKG.sitelinks, XSD.integer),
    "in_seed": (BKG.inSeed, XSD.boolean),
    "is_biologist": (BKG.isBiologist, XSD.boolean),
    "is_biologist_confidence": (BKG.biologistConfidence, XSD.decimal),
    "biologist_category": (BKG.biologistCategory, None),
}

QUALIFIER_LITERALS = {
    "start_year": BKG.startYear,
    "end_year": BKG.endYear,
    "year": BKG.year,
    "n_statements": BKG.statementCount,
}


def entity_iri(node_id: str) -> URIRef:
    """``wd:Q42`` -> ``http://www.wikidata.org/entity/Q42``."""
    prefix, _, local = node_id.partition(":")
    if prefix != "wd" or not local:
        raise ValueError(f"unexpected node id {node_id!r}")
    return WD[local]


def statement_iri(src: str, rtype: str, dst: str) -> URIRef:
    """Deterministic IRI for a qualified-relation node, so re-exports are stable."""
    h = hashlib.sha1(f"{src}|{rtype}|{dst}".encode()).hexdigest()[:16]
    return BKGS[h]


def new_graph() -> Graph:
    """Return an empty graph with the project's namespace prefixes bound."""
    g = Graph()
    g.bind("bkg", BKG)
    g.bind("bkgs", BKGS)
    g.bind("wd", WD)
    g.bind("schema", SCHEMA)
    g.bind("geo", GEO)
    g.bind("owl", OWL)
    return g


def _lit(value: Any, datatype: URIRef | None) -> Literal:
    if datatype == XSD.integer:
        return Literal(int(value), datatype=XSD.integer)
    if datatype == XSD.boolean:
        return Literal(bool(value), datatype=XSD.boolean)
    if datatype == XSD.decimal:
        return Literal(round(float(value), 4), datatype=XSD.decimal)
    return Literal(str(value))


def add_nodes(g: Graph, nodes: pd.DataFrame) -> None:
    """Add type, label, description, provenance and attribute triples for every node."""
    for r in nodes.to_dict("records"):
        s = entity_iri(r["id"])
        for lbl in r["labels"]:
            g.add((s, RDF.type, BKG[str(lbl)]))
        g.add((s, RDFS.label, Literal(str(r["name"]), lang="en")))
        desc = _clean(r.get("description"))
        if desc:
            g.add((s, SCHEMA.description, Literal(str(desc), lang="en")))
        g.add((s, BKG.sourceDataset, Literal(str(r["source_dataset"]))))
        if "Person" in list(r["labels"]):
            for col, (pred, dt) in PERSON_LITERALS.items():
                v = _clean(r.get(col))
                if v is not None:
                    g.add((s, pred, _lit(v, dt)))
            for flag in _clean(r.get("anomaly_flags")) or []:
                g.add((s, BKG.anomalyFlag, Literal(str(flag))))
            url = _clean(r.get("enwiki_url"))
            if url:
                g.add((s, SCHEMA.url, URIRef(str(url).replace(" ", "_"))))
            intro = _clean(r.get("wikipedia_intro"))
            if intro:
                g.add((s, SCHEMA.abstract, Literal(str(intro), lang="en")))
        else:
            lat, lon = _clean(r.get("lat")), _clean(r.get("lon"))
            if lat is not None and lon is not None:
                g.add((s, GEO.lat, Literal(float(lat), datatype=XSD.decimal)))
                g.add((s, GEO.long, Literal(float(lon), datatype=XSD.decimal)))


def add_edges(g: Graph, edges: pd.DataFrame) -> int:
    """Add a direct triple per edge, plus a QualifiedRelation node where qualifiers exist.

    Returns the number of qualified-relation nodes created.
    """
    n_qualified = 0
    for r in edges.to_dict("records"):
        s, o = entity_iri(r["src"]), entity_iri(r["dst"])
        pred = REL_TO_PREDICATE[str(r["type"])]
        g.add((s, pred, o))
        quals = {k: _clean(r.get(k)) for k in QUALIFIER_LITERALS}
        has_time = any(quals[k] is not None for k in ("start_year", "end_year", "year"))
        if not has_time:
            continue
        st = statement_iri(r["src"], str(r["type"]), r["dst"])
        g.add((st, RDF.type, BKG.QualifiedRelation))
        g.add((st, BKG.qualifies, s))
        g.add((st, BKG.relation, pred))
        g.add((st, BKG.target, o))
        for k, p in QUALIFIER_LITERALS.items():
            if quals[k] is not None:
                g.add((st, p, Literal(int(quals[k]), datatype=XSD.integer)))
        n_qualified += 1
    return n_qualified


def check_against_ontology(data: Graph, ontology: Graph) -> dict[str, list[str]]:
    """Return classes and ``bkg:`` predicates used in ``data`` but not declared in ``ontology``."""
    declared = set(ontology.subjects())
    preds = {p for p in data.predicates() if str(p).startswith(str(BKG))}
    classes = {o for o in data.objects(None, RDF.type) if str(o).startswith(str(BKG))}
    return {
        "undeclared_predicates": sorted(str(p) for p in preds - declared),
        "undeclared_classes": sorted(str(c) for c in classes - declared),
    }


def build_graph(nodes: pd.DataFrame, edges: pd.DataFrame) -> tuple[Graph, int]:
    """Build the full RDF data graph; returns ``(graph, n_qualified_relations)``."""
    g = new_graph()
    add_nodes(g, nodes)
    n_q = add_edges(g, edges)
    return g, n_q


def run(graph_dir: Path, ontology_path: Path, out: Path, report: Path) -> dict[str, Any]:
    """Export to Turtle, check against the ontology and write a JSON report."""
    nodes = pd.read_parquet(graph_dir / "nodes.parquet")
    edges = pd.read_parquet(graph_dir / "edges.parquet")
    g, n_q = build_graph(nodes, edges)
    onto = Graph().parse(ontology_path, format="turtle")
    problems = check_against_ontology(g, onto)
    out.parent.mkdir(parents=True, exist_ok=True)
    g.serialize(out, format="turtle", encoding="utf-8")
    stats = {
        "triples": len(g),
        "ontology_triples": len(onto),
        "qualified_relation_nodes": n_q,
        "subjects": len(set(g.subjects())),
        "output": str(out),
        "output_bytes": out.stat().st_size,
        **problems,
    }
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(stats, indent=2) + "\n")
    log.info("rdf export: %s", json.dumps(stats))
    if problems["undeclared_predicates"] or problems["undeclared_classes"]:
        raise SystemExit(f"data uses terms missing from the ontology: {problems}")
    return stats


def main() -> None:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--graph", type=Path, default=Path("data/processed/graph"))
    ap.add_argument("--ontology", type=Path, default=Path("ontology/bio_kg.ttl"))
    ap.add_argument("--out", type=Path, default=Path("data/processed/rdf/bio_kg_data.ttl"))
    ap.add_argument("--report", type=Path, default=Path("reports/rdf_export.json"))
    args = ap.parse_args()
    run(args.graph, args.ontology, args.out, args.report)


if __name__ == "__main__":
    main()
