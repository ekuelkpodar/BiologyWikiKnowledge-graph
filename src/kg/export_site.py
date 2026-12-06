"""Phase 5 — build the static explorer and the downloadable data bundle.

Reads ``data/processed/graph/{nodes,edges}.parquet`` and writes a self-contained site
to ``web/dist/`` that any static host (GitHub Pages, ``python -m http.server``) can serve:

* ``index.html``, ``app.js``, ``style.css``: copied from ``web/``.
* ``data/graph.json``: every node and relationship in a compact column layout.
* ``data/detail/NN.json``: Wikipedia intros and other long person fields, split into
  shards that the page fetches one at a time.
* ``download/biokg-graph.zip``: the graph as Parquet and CSV, plus the RDF export and
  the ontology when they exist, for people who want the data rather than the site.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pandas as pd

from kg.graph_model import NODE_LABELS, REL_TYPES, _clean

log = logging.getLogger(__name__)

STATIC_FILES = ("index.html", "app.js", "style.css")
DETAIL_SHARDS = 64
GENDER_CODES = {"male": 0, "female": 1}
BUNDLE_NAME = "biokg-graph"

BUNDLE_README = """\
Biology Wiki Knowledge Graph — data bundle
==========================================

nodes.parquet / nodes.csv.gz   one row per node; `id` is the Wikidata QID as wd:Q…
edges.parquet / edges.csv.gz   one row per relationship: src, dst, type and optional
                               start_year, end_year, year, n_statements, evidence
summary.json                   node and relationship counts, analytics headline numbers
bio_kg.ttl                     the RDFS/OWL ontology
bio_kg_data.ttl.gz             the graph as RDF (present when the RDF export was run)

List-valued columns (labels, occupation_names, anomaly_flags, evidence) are joined
with "|" in the CSV files.

Source: Wikidata (CC0) and English Wikipedia intros (CC BY-SA 4.0).
"""


def shard_of(qid: str) -> int:
    """Detail shard that holds a QID."""
    digits = "".join(ch for ch in qid if ch.isdigit())
    return int(digits or 0) % DETAIL_SHARDS


def _column(series: pd.Series) -> list[Any]:
    return [_clean(v) for v in series.tolist()]


def _label_mask(labels: Any) -> int:
    return sum(1 << NODE_LABELS.index(str(lbl)) for lbl in labels)


def graph_payload(nodes: pd.DataFrame, edges: pd.DataFrame) -> dict[str, Any]:
    """Compact column-oriented JSON for the explorer. People come first."""
    is_person = nodes["labels"].map(lambda ls: "Person" in list(ls))
    nodes = pd.concat([nodes[is_person], nodes[~is_person]], ignore_index=True)
    people = nodes[: int(is_person.sum())]
    index = {nid: i for i, nid in enumerate(nodes["id"])}

    categories = sorted({str(c) for c in people["biologist_category"].dropna()})
    school_names = {
        int(sid): str(name)
        for sid, name in zip(people["school_id"], people["school_name"], strict=True)
        if not pd.isna(sid)
    }

    def opt(frame: pd.DataFrame, col: str) -> list[Any]:
        return _column(frame[col]) if col in frame else [None] * len(frame)

    def rounded(frame: pd.DataFrame, col: str, digits: int) -> list[Any]:
        return [None if v is None else round(float(v), digits) for v in opt(frame, col)]

    node_cols = {
        "q": [str(q) for q in nodes["qid"]],
        "name": [str(n) for n in nodes["name"]],
        "lab": [_label_mask(ls) for ls in nodes["labels"]],
        "desc": opt(nodes, "description"),
        "deg": opt(nodes, "degree"),
        "lat": rounded(nodes, "lat", 3),
        "lon": rounded(nodes, "lon", 3),
    }
    person_cols = {
        "by": opt(people, "birth_year"),
        "dy": opt(people, "death_year"),
        "g": [GENDER_CODES.get(str(g), 2) if g else None for g in opt(people, "gender")],
        "bio": [None if b is None else int(bool(b)) for b in opt(people, "is_biologist")],
        "conf": rounded(people, "is_biologist_confidence", 2),
        "cat": [
            None if c is None else categories.index(str(c))
            for c in opt(people, "biologist_category")
        ],
        "sl": opt(people, "sitelinks"),
        "wiki": opt(people, "enwiki_title"),
        "inf": rounded(people, "influence_score", 3),
        "des": opt(people, "academic_descendants"),
        "gen": opt(people, "academic_generation"),
        "sch": opt(people, "school_id"),
    }

    edges = edges.sort_values(["type", "src", "dst"])
    span_start = edges["start_year"].fillna(edges["year"])
    edge_cols = {
        "s": [index[s] for s in edges["src"]],
        "t": [index[t] for t in edges["dst"]],
        "r": [REL_TYPES.index(str(t)) for t in edges["type"]],
        "a": _column(span_start),
        "b": _column(edges["end_year"]),
    }
    return {
        "labels": list(NODE_LABELS),
        "rels": list(REL_TYPES),
        "categories": categories,
        "schools": school_names,
        "people": int(len(people)),
        "nodes": node_cols,
        "persons": person_cols,
        "edges": edge_cols,
    }


def detail_shards(nodes: pd.DataFrame) -> dict[int, dict[str, dict[str, Any]]]:
    """Long person fields, keyed by shard then QID."""
    shards: dict[int, dict[str, dict[str, Any]]] = {i: {} for i in range(DETAIL_SHARDS)}
    people = nodes[nodes["labels"].map(lambda ls: "Person" in list(ls))]
    for r in people.to_dict("records"):
        d = {
            "intro": _clean(r.get("wikipedia_intro")),
            "born": _clean(r.get("birth_display")),
            "died": _clean(r.get("death_display")),
            "flags": _clean(r.get("anomaly_flags")) or None,
        }
        d = {k: v for k, v in d.items() if v is not None}
        if d:
            shards[shard_of(str(r["qid"]))][str(r["qid"])] = d
    return shards


def _csv_ready(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        if out[col].map(lambda v: hasattr(v, "__len__") and not isinstance(v, str)).any():
            out[col] = out[col].map(
                lambda v: "|".join(str(x) for x in v) if hasattr(v, "__len__") else v
            )
    return out


def build_bundle(graph_dir: Path, rdf: Path, ontology: Path, out_zip: Path) -> list[str]:
    """Write the downloadable zip and return the names of the files inside it."""
    nodes = pd.read_parquet(graph_dir / "nodes.parquet")
    edges = pd.read_parquet(graph_dir / "edges.parquet")
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{BUNDLE_NAME}/README.txt", BUNDLE_README)
        for name in ("nodes.parquet", "edges.parquet", "summary.json"):
            if (graph_dir / name).exists():
                z.write(graph_dir / name, f"{BUNDLE_NAME}/{name}")
        for name, df in (("nodes", nodes), ("edges", edges)):
            data = gzip.compress(_csv_ready(df).to_csv(index=False).encode(), mtime=0)
            z.writestr(f"{BUNDLE_NAME}/{name}.csv.gz", data)
        if ontology.exists():
            z.write(ontology, f"{BUNDLE_NAME}/{ontology.name}")
        if rdf.exists():
            z.writestr(f"{BUNDLE_NAME}/{rdf.name}.gz", gzip.compress(rdf.read_bytes(), mtime=0))
        else:
            log.warning("no RDF export at %s; the bundle will not include it", rdf)
        return sorted(z.namelist())


def run(graph_dir: Path, web_dir: Path, out_dir: Path, rdf: Path, ontology: Path) -> dict[str, Any]:
    """Build the whole site into ``out_dir`` and return a short report."""
    nodes = pd.read_parquet(graph_dir / "nodes.parquet")
    edges = pd.read_parquet(graph_dir / "edges.parquet")

    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "data" / "detail").mkdir(parents=True)
    for name in STATIC_FILES:
        shutil.copy2(web_dir / name, out_dir / name)
    (out_dir / ".nojekyll").write_text("")

    payload = graph_payload(nodes, edges)
    graph_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    (out_dir / "data" / "graph.json").write_text(graph_json, encoding="utf-8")
    for i, shard in detail_shards(nodes).items():
        (out_dir / "data" / "detail" / f"{i:02d}.json").write_text(
            json.dumps(shard, separators=(",", ":"), ensure_ascii=False), encoding="utf-8"
        )
    bundle = build_bundle(graph_dir, rdf, ontology, out_dir / "download" / f"{BUNDLE_NAME}.zip")

    report = {
        "nodes": int(len(nodes)),
        "edges": int(len(edges)),
        "graph_json_mb": round(len(graph_json.encode()) / 1e6, 2),
        "bundle_files": bundle,
        "out": str(out_dir),
    }
    log.info("site: %s", json.dumps(report))
    return report


def main() -> None:
    """CLI entry point."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--graph", type=Path, default=Path("data/processed/graph"))
    ap.add_argument("--web", type=Path, default=Path("web"))
    ap.add_argument("--out", type=Path, default=Path("web/dist"))
    ap.add_argument("--rdf", type=Path, default=Path("data/processed/rdf/bio_kg_data.ttl"))
    ap.add_argument("--ontology", type=Path, default=Path("ontology/bio_kg.ttl"))
    args = ap.parse_args()
    run(args.graph, args.web, args.out, args.rdf, args.ontology)


if __name__ == "__main__":
    main()
