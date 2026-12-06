from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pandas as pd

from kg import analytics, export_site

ROOT = Path(__file__).resolve().parents[1]


def _graph() -> tuple[pd.DataFrame, pd.DataFrame]:
    """A -> B -> C by advising, D a student of B, E influenced by A, F alone, U a university."""
    people = ["A", "B", "C", "D", "E", "F"]
    nodes = pd.DataFrame(
        [
            {
                "id": f"wd:Q{i}",
                "qid": f"Q{i}",
                "labels": ["Person"],
                "name": name,
                "description": None,
                "birth_year": 1800 + 10 * i,
                "is_biologist": True,
                "biologist_category": "verified_biologist",
                "wikipedia_intro": f"{name} intro" if name == "A" else None,
                "source_dataset": "biology",
            }
            for i, name in enumerate(people, start=1)
        ]
        + [
            {
                "id": "wd:Q9",
                "qid": "Q9",
                "labels": ["Institution"],
                "name": "U",
                "lat": 1.0,
                "lon": 2.0,
                "source_dataset": "biology",
            }
        ]
    )
    nodes["birth_year"] = nodes["birth_year"].astype("Int64")
    edges = pd.DataFrame(
        [
            {"src": "wd:Q1", "dst": "wd:Q2", "type": "ADVISED"},
            {"src": "wd:Q2", "dst": "wd:Q3", "type": "ADVISED"},
            {"src": "wd:Q4", "dst": "wd:Q2", "type": "STUDENT_OF"},
            {"src": "wd:Q1", "dst": "wd:Q5", "type": "INFLUENCED"},
            {"src": "wd:Q1", "dst": "wd:Q9", "type": "EDUCATED_AT", "start_year": 1820},
        ]
    )
    for col in ("start_year", "end_year", "year", "n_statements"):
        if col not in edges:
            edges[col] = None
        edges[col] = edges[col].astype("Int64")
    return nodes, edges


def _by_name(nodes: pd.DataFrame) -> pd.DataFrame:
    return nodes.set_index("name")


def test_descendants_and_generation() -> None:
    nodes, edges = _graph()
    m = _by_name(analytics.add_metrics(nodes, edges))
    assert m.loc["A", "academic_descendants"] == 3  # B, C, D; influence does not count
    assert m.loc["B", "academic_descendants"] == 2
    assert m.loc["E", "academic_descendants"] == 0
    assert [m.loc[p, "academic_generation"] for p in "ABCD"] == [0, 1, 2, 2]


def test_influence_flows_to_mentors() -> None:
    nodes, edges = _graph()
    m = _by_name(analytics.add_metrics(nodes, edges))
    assert (
        m.loc["A", "influence_score"]
        > m.loc["B", "influence_score"]
        > m.loc["C", "influence_score"]
    )
    ranked = m["influence_score"].dropna()
    assert abs(ranked.mean() - 1.0) < 1e-3


def test_unconnected_people_are_not_ranked() -> None:
    nodes, edges = _graph()
    m = _by_name(analytics.add_metrics(nodes, edges))
    for col in analytics.PERSON_METRICS:
        assert pd.isna(m.loc["F", col]) and pd.isna(m.loc["U", col])
    assert m.loc["F", "degree"] == 0 and m.loc["A", "degree"] == 3 and m.loc["U", "degree"] == 1


def test_schools_are_named_and_deterministic() -> None:
    nodes, edges = _graph()
    a = analytics.add_metrics(nodes, edges)
    b = analytics.add_metrics(a, edges)  # running twice replaces the columns
    assert list(a.columns) == list(b.columns)
    pd.testing.assert_frame_equal(a, b)
    m = _by_name(a)
    assert m.loc["A", "school_name"] == "A"  # A outranks everyone in its own school
    ids = sorted(m["school_id"].dropna().unique())
    assert ids == list(range(1, len(ids) + 1))


def test_mentorship_cycle_does_not_break_metrics() -> None:
    nodes, edges = _graph()
    loop = pd.DataFrame([{"src": "wd:Q3", "dst": "wd:Q1", "type": "ADVISED"}])
    m = _by_name(analytics.add_metrics(nodes, pd.concat([edges, loop], ignore_index=True)))
    assert m.loc["A", "academic_generation"] == m.loc["C", "academic_generation"] == 0
    assert m.loc["A", "academic_descendants"] == 3  # B, C and D


def test_site_payload_layout() -> None:
    nodes, edges = _graph()
    nodes = analytics.add_metrics(nodes, edges)
    p = export_site.graph_payload(nodes, edges)
    assert p["people"] == 6 and len(p["nodes"]["q"]) == 7
    assert p["nodes"]["q"][-1] == "Q9"  # people first, other nodes after
    assert all(len(col) == 6 for col in p["persons"].values())
    assert all(len(col) == 5 for col in p["edges"].values())
    e = p["edges"]
    k = e["r"].index(p["rels"].index("EDUCATED_AT"))
    assert (p["nodes"]["name"][e["s"][k]], p["nodes"]["name"][e["t"][k]], e["a"][k]) == (
        "A",
        "U",
        1820,
    )
    assert p["nodes"]["lab"][-1] == 1 << p["labels"].index("Institution")
    json.dumps(p)  # everything is plain JSON


def test_site_build(tmp_path: Path) -> None:
    nodes, edges = _graph()
    nodes = analytics.add_metrics(nodes, edges)
    graph_dir = tmp_path / "graph"
    graph_dir.mkdir()
    nodes.to_parquet(graph_dir / "nodes.parquet", index=False)
    edges.to_parquet(graph_dir / "edges.parquet", index=False)
    out = tmp_path / "dist"
    report = export_site.run(
        graph_dir, ROOT / "web", out, tmp_path / "missing.ttl", ROOT / "ontology" / "bio_kg.ttl"
    )
    assert report["nodes"] == 7
    for name in export_site.STATIC_FILES:
        assert (out / name).exists()
    shard = json.loads(
        (out / "data" / "detail" / f"{export_site.shard_of('Q1'):02d}.json").read_text()
    )
    assert shard["Q1"]["intro"] == "A intro"
    with zipfile.ZipFile(out / "download" / "biokg-graph.zip") as z:
        names = set(z.namelist())
    assert {
        "biokg-graph/nodes.parquet",
        "biokg-graph/edges.csv.gz",
        "biokg-graph/bio_kg.ttl",
    } <= names
