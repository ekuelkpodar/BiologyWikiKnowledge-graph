"""Phase 4a — turn the processed Wikidata tables into a typed property-graph model.

This module is the single source of truth for the schema. It writes two tables to
``data/processed/graph/``:

* ``nodes.parquet``: one row per node, with ``id`` (``wd:Q…``), ``qid``, ``labels`` (the
  node's Neo4j labels), ``name`` and the label-specific properties.
* ``edges.parquet``: one row per relationship, with ``src``, ``dst``, ``type`` and
  optional ``start_year``, ``end_year``, ``year``, ``n_statements`` and ``evidence``.

``kg.load_neo4j`` and ``kg.export_rdf`` both read these tables, so the property graph
and the RDF graph cannot drift apart.

Design choices (see ``docs/ontology.md``):

* Node identity is the Wikidata QID, namespaced as ``wd:Q…``. A sibling dataset (for
  example PhysicsWikiKnowledge-graph) that uses the same convention merges cleanly:
  the same person becomes the same node. ``source_dataset`` records the first dataset
  that created a node, and ``source_datasets`` accumulates every dataset that touched it.
* An entity's type comes from the role it plays in a claim, not from its Wikidata
  ``P31``. Whatever someone was *educated at* is an Institution, whatever was *received*
  is an Award, and so on. An entity can carry several labels, e.g. a city-state can be
  both Place and Country.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from kg import SOURCE_DATASET, analytics

log = logging.getLogger(__name__)

NODE_LABELS = (
    "Person",
    "Institution",
    "Field",
    "Award",
    "Country",
    "Place",
    "Work",
    "Occupation",
)

#: claim property -> (relationship type, label of the target node)
SIMPLE_CLAIM_EDGES: dict[str, tuple[str, str]] = {
    "P101": ("WORKS_IN", "Field"),
    "P27": ("CITIZEN_OF", "Country"),
    "P19": ("BORN_IN", "Place"),
    "P20": ("DIED_IN", "Place"),
    "P800": ("AUTHORED", "Work"),
    "P106": ("HAS_OCCUPATION", "Occupation"),
}

#: qualified property -> (relationship type, label of the target node)
QUALIFIED_EDGES: dict[str, tuple[str, str]] = {
    "P69": ("EDUCATED_AT", "Institution"),
    "P108": ("EMPLOYED_BY", "Institution"),
    "P166": ("RECEIVED", "Award"),
}

#: normalised mentorship relation -> (relationship type, reverse direction?)
#: ``mentorship_edges`` rows always run mentor -> mentee (source -> target).
MENTORSHIP_EDGES: dict[str, tuple[str, bool]] = {
    "advised": ("ADVISED", False),  # doctoral advisor -> doctoral student (P184/P185)
    "taught": ("STUDENT_OF", True),  # student -> teacher (P1066/P802)
    "influenced": ("INFLUENCED", False),  # influencer -> influenced (P737)
}

REL_TYPES = (
    "ADVISED",
    "STUDENT_OF",
    "INFLUENCED",
    "EDUCATED_AT",
    "EMPLOYED_BY",
    "WORKS_IN",
    "RECEIVED",
    "CITIZEN_OF",
    "BORN_IN",
    "DIED_IN",
    "LOCATED_IN",
    "AUTHORED",
    "HAS_OCCUPATION",
)

GENDER_LABELS = {"Q6581097": "male", "Q6581072": "female"}

PERSON_PROPS = [
    "qid",
    "name",
    "description",
    "sitelinks",
    "enwiki_url",
    "enwiki_title",
    "wikipedia_intro",
    "gender",
    "birth_year",
    "death_year",
    "birth_display",
    "death_display",
    "birth_precision",
    "death_precision",
    "lifespan_years",
    "vital_status",
    "in_seed",
    "is_human",
    "is_biologist",
    "is_biologist_confidence",
    "biologist_category",
    "occupation_names",
    "anomaly_flags",
]


def node_id(qid: str) -> str:
    """Namespaced, dataset-independent node id for a Wikidata QID."""
    return f"wd:{qid}"


def _as_list(v: Any) -> list[str]:
    if isinstance(v, list | tuple | np.ndarray):
        return [str(x) for x in v]
    return []


def _clean(v: Any) -> Any:
    """Convert pandas/numpy scalars to plain Python; NaN/NA -> None."""
    if isinstance(v, np.ndarray):
        return [_clean(x) for x in v.tolist()]
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if v is None or v is pd.NA:
        return None
    if isinstance(v, float) and np.isnan(v):
        return None
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return None if np.isnan(v) else float(v)
    if isinstance(v, np.bool_):
        return bool(v)
    return v


def _int_or_none(v: Any) -> int | None:
    v = _clean(v)
    return None if v is None else int(v)


def gender_label(qids: Iterable[str], names: dict[str, str]) -> str | None:
    """Collapse Wikidata P21 values to one readable label (``None`` if missing)."""
    qs = list(qids)
    if not qs:
        return None
    labels = [GENDER_LABELS.get(q) or names.get(q) or q for q in qs]
    return labels[0] if len(labels) == 1 else " / ".join(sorted(set(labels)))


def build_person_nodes(
    persons: pd.DataFrame, intros: pd.DataFrame, entity_names: dict[str, str]
) -> pd.DataFrame:
    """Person nodes: every seed person plus one-hop people reached by mentorship."""
    intro = dict(zip(intros["qid"], intros["intro"], strict=True))
    rows = []
    for r in persons.to_dict("records"):
        occ = _as_list(r.get("occupation"))
        rows.append(
            {
                "id": node_id(r["qid"]),
                "labels": ["Person"],
                "qid": r["qid"],
                "name": _clean(r.get("label")) or r["qid"],
                "description": _clean(r.get("description")),
                "sitelinks": _int_or_none(r.get("sitelinks")),
                "enwiki_url": _clean(r.get("enwiki_url")),
                "enwiki_title": _clean(r.get("enwiki_title")),
                "wikipedia_intro": intro.get(r["qid"]),
                "gender": gender_label(_as_list(r.get("sex_or_gender")), entity_names),
                "birth_year": _int_or_none(r.get("birth_year")),
                "death_year": _int_or_none(r.get("death_year")),
                "birth_display": _clean(r.get("birth_display")),
                "death_display": _clean(r.get("death_display")),
                "birth_precision": _clean(r.get("birth_precision")),
                "death_precision": _clean(r.get("death_precision")),
                "lifespan_years": _int_or_none(r.get("lifespan_years")),
                "vital_status": _clean(r.get("vital_status")),
                "in_seed": bool(r.get("in_seed")),
                "is_human": bool(r.get("is_human")),
                "is_biologist": bool(r.get("is_biologist")),
                "is_biologist_confidence": _clean(r.get("is_biologist_confidence")),
                "biologist_category": _clean(r.get("biologist_category")),
                "occupation_names": sorted({entity_names.get(q, q) for q in occ}),
                "anomaly_flags": _as_list(r.get("anomaly_flags")),
                "source_dataset": SOURCE_DATASET,
            }
        )
    df = pd.DataFrame(rows)
    for col in ("sitelinks", "birth_year", "death_year", "lifespan_years"):
        df[col] = df[col].astype("Int64")
    return df


def _span(group: pd.DataFrame) -> dict[str, Any]:
    starts = group["start_year"].dropna()
    ends = group["end_year"].dropna()
    years = group["year"].dropna()
    return {
        "start_year": int(starts.min()) if len(starts) else None,
        "end_year": int(ends.max()) if len(ends) else None,
        "year": int(years.min()) if len(years) else None,
        "n_statements": int(len(group)),
    }


def build_edges(
    claims: pd.DataFrame,
    qualified: pd.DataFrame,
    mentorship: pd.DataFrame,
    entities: pd.DataFrame,
    person_qids: set[str],
) -> tuple[pd.DataFrame, dict[str, set[str]]]:
    """Build every relationship and record the role-based label of each target entity.

    Returns ``(edges, roles)``, where ``roles`` maps each non-person QID to the set of
    node labels it earned by appearing as the object of a typed claim.
    """
    roles: dict[str, set[str]] = {}
    out: list[dict[str, Any]] = []

    def add_role(qid: str, label: str) -> None:
        roles.setdefault(qid, set()).add(label)

    claims = claims[claims["subject"].isin(person_qids)]
    for prop, (rtype, label) in SIMPLE_CLAIM_EDGES.items():
        sub = claims[claims["prop"] == prop].drop_duplicates(["subject", "value"])
        sub = sub[~sub["value"].isin(person_qids)]
        for s, v in zip(sub["subject"], sub["value"], strict=True):
            add_role(v, label)
            out.append({"src": node_id(s), "dst": node_id(v), "type": rtype})

    qualified = qualified[qualified["subject"].isin(person_qids)]
    # A handful of P108 values are people (e.g. Robert Boyle as Hooke's employer); the
    # schema reserves EMPLOYED_BY/EDUCATED_AT/RECEIVED for non-person targets.
    qualified = qualified[~qualified["value"].isin(person_qids)]
    for prop, (rtype, label) in QUALIFIED_EDGES.items():
        sub = qualified[qualified["prop"] == prop]
        for (s, v), g in sub.groupby(["subject", "value"], sort=True):
            add_role(str(v), label)
            span = _span(g)
            if rtype == "RECEIVED":
                span = {"year": span["year"], "n_statements": span["n_statements"]}
            else:
                span.pop("year")
            out.append({"src": node_id(str(s)), "dst": node_id(str(v)), "type": rtype, **span})

    for r in mentorship.to_dict("records"):
        rtype, reverse = MENTORSHIP_EDGES[r["relation"]]
        a, b = (r["target"], r["source"]) if reverse else (r["source"], r["target"])
        out.append(
            {
                "src": node_id(a),
                "dst": node_id(b),
                "type": rtype,
                "evidence": sorted(_as_list(r.get("evidence"))),
            }
        )

    # Countries named as P17 of an institution/place, plus LOCATED_IN edges to them.
    ent_countries = dict(zip(entities["qid"], entities["countries"], strict=True))
    for qid, labels in list(roles.items()):
        if not labels & {"Institution", "Place"}:
            continue
        for c in _as_list(ent_countries.get(qid)):
            if c == qid:
                continue
            add_role(c, "Country")
            out.append({"src": node_id(qid), "dst": node_id(c), "type": "LOCATED_IN"})

    edges = pd.DataFrame(out)
    for col in ("start_year", "end_year", "year", "n_statements"):
        if col not in edges:
            edges[col] = None
        edges[col] = edges[col].astype("Int64")
    if "evidence" not in edges:
        edges["evidence"] = None
    edges = edges.drop_duplicates(["src", "dst", "type"]).reset_index(drop=True)
    return edges, roles


def build_entity_nodes(entities: pd.DataFrame, roles: dict[str, set[str]]) -> pd.DataFrame:
    """Non-person nodes, labelled by role; entities unused by any edge are dropped."""
    meta = entities.set_index("qid")
    rows = []
    for qid in sorted(roles):
        m = meta.loc[qid] if qid in meta.index else None
        name = _clean(m["label"]) if m is not None else None
        rows.append(
            {
                "id": node_id(qid),
                "labels": sorted(roles[qid]),
                "qid": qid,
                "name": name or qid,
                "description": _clean(m["description"]) if m is not None else None,
                "lat": _clean(m["lat"]) if m is not None else None,
                "lon": _clean(m["lon"]) if m is not None else None,
                "source_dataset": SOURCE_DATASET,
            }
        )
    return pd.DataFrame(rows)


def build(processed: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build ``(nodes, edges)`` from the Phase 2 and Phase 3 outputs."""
    persons = pd.read_parquet(processed / "persons_validated.parquet")
    claims = pd.read_parquet(processed / "claims.parquet")
    qualified = pd.read_parquet(processed / "qualified.parquet")
    mentorship = pd.read_parquet(processed / "mentorship_edges.parquet")
    entities = pd.read_parquet(processed / "entities.parquet")
    intros = pd.read_parquet(processed / "wikipedia_intros.parquet")

    names = {
        q: str(lbl)
        for q, lbl in zip(entities["qid"], entities["label"], strict=True)
        if isinstance(lbl, str)
    }
    person_qids = set(persons["qid"])
    edges, roles = build_edges(claims, qualified, mentorship, entities, person_qids)
    people = build_person_nodes(persons, intros, names)
    others = build_entity_nodes(entities, roles)
    nodes = pd.concat([people, others], ignore_index=True)

    assert nodes["id"].is_unique, "node ids must be unique"
    known = set(nodes["id"])
    dangling = ~(edges["src"].isin(known) & edges["dst"].isin(known))
    if dangling.any():
        log.warning("dropping %d edges with an unknown endpoint", int(dangling.sum()))
        edges = edges[~dangling].reset_index(drop=True)
    nodes = analytics.add_metrics(nodes, edges)
    return nodes, edges


def summary(nodes: pd.DataFrame, edges: pd.DataFrame) -> dict[str, Any]:
    """Count nodes by label and edges by relationship type."""
    by_label: dict[str, int] = {}
    for labels in nodes["labels"]:
        for lbl in labels:
            by_label[lbl] = by_label.get(lbl, 0) + 1
    return {
        "nodes": int(len(nodes)),
        "edges": int(len(edges)),
        "nodes_by_label": dict(sorted(by_label.items(), key=lambda kv: -kv[1])),
        "multi_label_entities": int(nodes["labels"].map(len).gt(1).sum()),
        "edges_by_type": {str(k): int(v) for k, v in edges["type"].value_counts().items()},
    }


def run(processed: Path, out_dir: Path) -> dict[str, Any]:
    """Build the graph tables, write them as parquet, and return the summary."""
    nodes, edges = build(processed)
    out_dir.mkdir(parents=True, exist_ok=True)
    nodes.to_parquet(out_dir / "nodes.parquet", index=False)
    edges.to_parquet(out_dir / "edges.parquet", index=False)
    s = summary(nodes, edges)
    s["analytics"] = analytics.summary(nodes)
    (out_dir / "summary.json").write_text(json.dumps(s, indent=2) + "\n")
    log.info("graph model: %s", json.dumps(s))
    return s


def main() -> None:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--processed", type=Path, default=Path("data/processed"))
    ap.add_argument("--out", type=Path, default=Path("data/processed/graph"))
    args = ap.parse_args()
    run(args.processed, args.out)


if __name__ == "__main__":
    main()
