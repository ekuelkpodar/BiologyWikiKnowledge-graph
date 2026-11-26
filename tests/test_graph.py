from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from rdflib import RDF, Graph

from kg import export_rdf, graph_model, load_neo4j, run_queries

ROOT = Path(__file__).resolve().parents[1]


def _fixture() -> dict[str, pd.DataFrame]:
    persons = pd.DataFrame(
        {
            "qid": ["Q1", "Q2", "Q3"],
            "label": ["Ada Mentor", "Ben Student", "Cy Patron"],
            "description": ["British zoologist", "American geneticist", None],
            "sitelinks": [10.0, 3.0, np.nan],
            "enwiki_url": ["https://en.wikipedia.org/wiki/Ada", None, None],
            "enwiki_title": ["Ada", None, None],
            "sex_or_gender": [np.array(["Q6581072"]), np.array([]), np.array(["Q6581097"])],
            "occupation": [np.array(["Q350979"]), np.array([]), np.array([])],
            "birth_year": [1850.0, 1880.0, np.nan],
            "death_year": [1920.0, np.nan, np.nan],
            "birth_display": ["1850", "1880", None],
            "death_display": ["1920", None, None],
            "birth_precision": ["year", "year", "unknown"],
            "death_precision": ["year", "unknown", "unknown"],
            "lifespan_years": [70.0, np.nan, np.nan],
            "vital_status": ["deceased", "death_unknown", "unknown"],
            "in_seed": [True, True, False],
            "is_human": [True, True, True],
            "is_biologist": [True, True, False],
            "is_biologist_confidence": [0.9, 0.7, 0.1],
            "biologist_category": ["verified_biologist", "verified_biologist", "unverified"],
            "anomaly_flags": [np.array([]), np.array(["x"]), np.array([])],
        }
    )
    claims = pd.DataFrame(
        {
            "subject": ["Q1", "Q1", "Q2", "Q1", "Q1"],
            "prop": ["P101", "P19", "P27", "P19", "P106"],
            "value": ["Q420", "Q84", "Q30", "Q84", "Q350979"],
        }
    )
    qualified = pd.DataFrame(
        {
            "subject": ["Q1", "Q1", "Q1", "Q2", "Q2"],
            "prop": ["P108", "P108", "P166", "P69", "P108"],
            "value": ["Q35794", "Q35794", "Q15631401", "Q35794", "Q3"],
            "start_year": pd.array([1880, 1900, None, 1898, 1910], dtype="Int64"),
            "end_year": pd.array([1890, 1915, None, None, None], dtype="Int64"),
            "year": pd.array([None, None, 1901, None, None], dtype="Int64"),
            "rank": ["NormalRank"] * 5,
        }
    )
    mentorship = pd.DataFrame(
        {
            "source": ["Q1", "Q1", "Q3"],
            "target": ["Q2", "Q2", "Q1"],
            "relation": ["advised", "taught", "influenced"],
            "evidence": [np.array(["Q2:P184"]), np.array(["Q2:P1066"]), np.array(["Q1:P737"])],
        }
    )
    entities = pd.DataFrame(
        {
            "qid": ["Q420", "Q84", "Q30", "Q35794", "Q15631401", "Q145", "Q350979"],
            "label": ["biology", "London", "United States", "Cambridge", "FRS", "UK", "zoologist"],
            "description": [None] * 7,
            "types": [np.array([])] * 7,
            "countries": [
                np.array([]),
                np.array(["Q145"]),
                np.array(["Q30"]),
                np.array(["Q145"]),
                np.array([]),
                np.array(["Q145"]),
                np.array([]),
            ],
            "lat": [np.nan, 51.5, np.nan, 52.2, np.nan, np.nan, np.nan],
            "lon": [np.nan, -0.1, np.nan, 0.1, np.nan, np.nan, np.nan],
        }
    )
    intros = pd.DataFrame({"qid": ["Q1"], "title": ["Ada"], "intro": ["Ada was a zoologist."]})
    return {
        "persons": persons,
        "claims": claims,
        "qualified": qualified,
        "mentorship": mentorship,
        "entities": entities,
        "intros": intros,
    }


def _build() -> tuple[pd.DataFrame, pd.DataFrame]:
    f = _fixture()
    pq = set(f["persons"]["qid"])
    edges, roles = graph_model.build_edges(
        f["claims"], f["qualified"], f["mentorship"], f["entities"], pq
    )
    names = dict(zip(f["entities"]["qid"], f["entities"]["label"], strict=True))
    people = graph_model.build_person_nodes(f["persons"], f["intros"], names)
    others = graph_model.build_entity_nodes(f["entities"], roles)
    return pd.concat([people, others], ignore_index=True), edges


def _edge(edges: pd.DataFrame, src: str, rtype: str, dst: str) -> pd.Series:
    m = edges[(edges.src == src) & (edges.type == rtype) & (edges.dst == dst)]
    assert len(m) == 1, (src, rtype, dst)
    return m.iloc[0]


def test_mentorship_directions() -> None:
    _, edges = _build()
    _edge(edges, "wd:Q1", "ADVISED", "wd:Q2")  # advisor -> student
    _edge(edges, "wd:Q2", "STUDENT_OF", "wd:Q1")  # student -> teacher (reversed)
    _edge(edges, "wd:Q3", "INFLUENCED", "wd:Q1")


def test_qualified_spans_are_aggregated() -> None:
    _, edges = _build()
    e = _edge(edges, "wd:Q1", "EMPLOYED_BY", "wd:Q35794")
    assert (e.start_year, e.end_year, e.n_statements) == (1880, 1915, 2)
    r = _edge(edges, "wd:Q1", "RECEIVED", "wd:Q15631401")
    assert r.year == 1901 and pd.isna(r.start_year)


def test_person_valued_employer_is_dropped() -> None:
    _, edges = _build()
    assert not ((edges.type == "EMPLOYED_BY") & (edges.dst == "wd:Q3")).any()


def test_duplicate_claims_and_located_in() -> None:
    nodes, edges = _build()
    assert len(edges[(edges.type == "BORN_IN") & (edges.src == "wd:Q1")]) == 1
    _edge(edges, "wd:Q84", "LOCATED_IN", "wd:Q145")
    _edge(edges, "wd:Q35794", "LOCATED_IN", "wd:Q145")
    labels = dict(zip(nodes.qid, nodes.labels, strict=True))
    assert labels["Q35794"] == ["Institution"]
    assert labels["Q145"] == ["Country"]
    assert sorted(labels["Q30"]) == ["Country"]
    assert labels["Q350979"] == ["Occupation"]


def test_person_node_properties() -> None:
    nodes, _ = _build()
    ada = nodes[nodes.qid == "Q1"].iloc[0]
    assert ada.gender == "female"
    assert ada.birth_year == 1850 and str(nodes["birth_year"].dtype) == "Int64"
    assert ada.wikipedia_intro.startswith("Ada")
    assert list(ada.occupation_names) == ["zoologist"]
    assert (nodes.source_dataset == "biology").all()
    assert nodes.id.str.startswith("wd:Q").all()


def test_gender_label() -> None:
    assert graph_model.gender_label([], {}) is None
    assert graph_model.gender_label(["Q1052281"], {"Q1052281": "trans woman"}) == "trans woman"


def test_neo4j_row_grouping() -> None:
    nodes, edges = _build()
    groups = load_neo4j.node_rows(nodes)
    assert ("Person",) in groups and ("Institution",) in groups
    row = groups[("Person",)][0]
    assert "labels" not in row["props"] and "id" not in row["props"]
    assert all(v is not None for v in row["props"].values())
    egroups = load_neo4j.edge_rows(edges)
    assert set(egroups) <= set(graph_model.REL_TYPES)
    emp = egroups["EMPLOYED_BY"][0]["props"]
    assert isinstance(emp["start_year"], int)


def test_neo4j_rejects_unknown_labels() -> None:
    bad = pd.DataFrame(
        [{"id": "wd:Q9", "labels": ["Robot"], "source_dataset": "biology", "name": "x"}]
    )
    with pytest.raises(ValueError):
        load_neo4j.node_rows(bad)


def test_rdf_export_conforms_to_ontology() -> None:
    nodes, edges = _build()
    g, n_q = export_rdf.build_graph(nodes, edges)
    onto = Graph().parse(ROOT / "ontology" / "bio_kg.ttl", format="turtle")
    problems = export_rdf.check_against_ontology(g, onto)
    assert problems == {"undeclared_predicates": [], "undeclared_classes": []}
    assert n_q == 3  # employment, education, award with time qualifiers
    ada = export_rdf.WD["Q1"]
    assert (ada, RDF.type, export_rdf.BKG.Person) in g
    assert (ada, export_rdf.BKG.advised, export_rdf.WD["Q2"]) in g
    q = g.query(
        """PREFIX bkg: <http://example.org/biokg/ontology#>
        SELECT ?s WHERE { ?st bkg:qualifies ?p ; bkg:relation bkg:employedBy ; bkg:startYear ?s }"""
    )
    assert {int(r[0]) for r in q} == {1880}  # Q2's person-valued employer was dropped


def test_statement_iri_is_deterministic() -> None:
    a = export_rdf.statement_iri("wd:Q1", "EMPLOYED_BY", "wd:Q2")
    assert a == export_rdf.statement_iri("wd:Q1", "EMPLOYED_BY", "wd:Q2")
    assert a != export_rdf.statement_iri("wd:Q2", "EMPLOYED_BY", "wd:Q1")
    with pytest.raises(ValueError):
        export_rdf.entity_iri("Q1")


def test_example_queries_have_headers() -> None:
    cy = sorted((ROOT / "queries" / "cypher").glob("*.cypher"))
    rq = sorted((ROOT / "queries" / "sparql").glob("*.rq"))
    assert len(cy) == 10 and len(rq) == 5
    for f in cy + rq:
        h = run_queries.parse_header(f.read_text())
        assert h.get("title") and h.get("question"), f


def test_sparql_examples_parse() -> None:
    from rdflib.plugins.sparql import prepareQuery

    for f in sorted((ROOT / "queries" / "sparql").glob("*.rq")):
        prepareQuery(f.read_text())


def test_fill_counts() -> None:
    doc = "a\n<!-- counts:start -->\nold\n<!-- counts:end -->\nb"
    rep = {
        "nodes": 2,
        "relationships": 1,
        "idempotent": True,
        "nodes_by_label": {"Person": 2},
        "relationships_by_type": {"ADVISED": 1},
    }
    out = run_queries.fill_counts(doc, rep)
    assert "old" not in out and "`:ADVISED` | 1" in out and out.endswith("b")
    assert run_queries.fill_counts(out, rep) == out


def test_neo4j_load_is_idempotent_if_available() -> None:
    """Integration test against a live Neo4j; skipped when none is reachable."""
    if not Path(ROOT / "data/processed/graph/nodes.parquet").exists():
        pytest.skip("graph tables not built")
    import json

    driver = load_neo4j.driver_from_env()
    try:
        try:
            driver.verify_connectivity()
        except Exception:  # noqa: BLE001
            pytest.skip("Neo4j not reachable")
        live = load_neo4j.db_counts(driver)
    finally:
        driver.close()
    rep = json.loads((ROOT / "reports/neo4j_load.json").read_text())
    assert rep["matches_expected"] and rep["idempotent"]
    assert live["nodes"] == rep["nodes"] and live["relationships"] == rep["relationships"]
    assert live["nodes_missing_source_dataset"] == 0
