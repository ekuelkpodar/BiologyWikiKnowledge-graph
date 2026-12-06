"""Phase 5 — graph analytics stored as node properties.

``add_metrics`` is called by ``kg.graph_model`` before the node table is written, so the
same numbers reach Neo4j, the release bundle and the static explorer.

Every node gets:

* ``degree``: number of relationships touching the node.

A Person with at least one mentorship relationship (``ADVISED``, ``STUDENT_OF`` or
``INFLUENCED``) also gets:

* ``influence_score``: PageRank on the mentorship graph with every edge pointing from
  the learner to the mentor, scaled so the mean over ranked people is 1.0. Someone who
  taught many people who themselves taught many people scores high.
* ``academic_descendants``: how many people sit below this person in the advisor and
  teacher tree, at any depth. ``INFLUENCED`` is left out: it is a much looser claim.
* ``academic_generation``: length of the longest advisor/teacher chain above this
  person (0 = nobody recorded above them).
* ``school_id``: Louvain community in the undirected mentorship graph, numbered from 1
  by size (1 = the largest school). ``school_name`` names it after its
  highest-scoring member.
"""

from __future__ import annotations

from typing import Any

import networkx as nx
import pandas as pd

#: relationship type -> does the edge already run learner -> mentor?
MENTORSHIP_DIRECTION: dict[str, bool] = {
    "ADVISED": False,  # advisor -> student
    "STUDENT_OF": True,  # student -> teacher
    "INFLUENCED": False,  # influencer -> influenced
}
#: relationships that define the academic family tree
TREE_TYPES = ("ADVISED", "STUDENT_OF")

PERSON_METRICS = (
    "influence_score",
    "academic_descendants",
    "academic_generation",
    "school_id",
    "school_name",
)
LOUVAIN_SEED = 7


def mentorship_graph(edges: pd.DataFrame, types: tuple[str, ...] | None = None) -> nx.DiGraph:
    """Directed graph of people with every edge running learner -> mentor."""
    g: nx.DiGraph = nx.DiGraph()
    wanted = types or tuple(MENTORSHIP_DIRECTION)
    sub = edges[edges["type"].isin(wanted)].sort_values(["src", "dst", "type"])
    for src, dst, rtype in zip(sub["src"], sub["dst"], sub["type"], strict=True):
        learner, mentor = (src, dst) if MENTORSHIP_DIRECTION[rtype] else (dst, src)
        if learner != mentor:
            g.add_edge(learner, mentor)
    return g


def influence_scores(g: nx.DiGraph, alpha: float = 0.85, tol: float = 1e-12) -> dict[str, float]:
    """PageRank over learner -> mentor edges, scaled to a mean of 1.0.

    Plain power iteration: the graph has a few thousand people, so this needs no SciPy.
    """
    order = sorted(g.nodes)
    n = len(order)
    if n == 0:
        return {}
    pos = {p: i for i, p in enumerate(order)}
    out = [[pos[m] for m in sorted(g.successors(p))] for p in order]
    rank = [1.0 / n] * n
    for _ in range(500):
        dangling = sum(rank[i] for i in range(n) if not out[i])
        nxt = [(1 - alpha) / n + alpha * dangling / n] * n
        for i, mentors in enumerate(out):
            if mentors:
                share = alpha * rank[i] / len(mentors)
                for m in mentors:
                    nxt[m] += share
        moved = sum(abs(a - b) for a, b in zip(nxt, rank, strict=True))
        rank = nxt
        if moved < tol:
            break
    return {p: round(rank[i] * n, 4) for i, p in enumerate(order)}


def tree_metrics(tree: nx.DiGraph) -> tuple[dict[str, int], dict[str, int]]:
    """Return ``(descendants, generation)`` for the advisor/teacher tree.

    The data has a few cycles (two people each recorded as the other's teacher), so
    both numbers are computed on the condensation: people in one cycle share a
    generation and count each other as descendants.
    """
    cond = nx.condensation(tree)  # edges still run learner -> mentor
    members: dict[int, set[str]] = {c: set(d["members"]) for c, d in cond.nodes(data=True)}
    order = list(nx.topological_sort(cond))  # learners before their mentors

    below: dict[int, set[str]] = {c: set() for c in cond}
    for c in order:
        for mentor in cond.successors(c):
            below[mentor] |= below[c] | members[c]
    depth: dict[int, int] = {c: 0 for c in cond}
    for c in reversed(order):  # mentors before their learners
        for learner in cond.predecessors(c):
            depth[learner] = max(depth[learner], depth[c] + 1)

    descendants: dict[str, int] = {}
    generation: dict[str, int] = {}
    for c, people in members.items():
        for p in people:
            descendants[p] = len(below[c]) + len(people) - 1
            generation[p] = depth[c]
    return descendants, generation


def schools(g: nx.DiGraph, scores: dict[str, float]) -> tuple[dict[str, int], dict[int, str]]:
    """Louvain communities of the undirected mentorship graph, largest first.

    Returns ``(person -> school id, school id -> id of its highest-scoring member)``.
    """
    if g.number_of_nodes() == 0:
        return {}, {}
    und = nx.Graph()
    und.add_nodes_from(sorted(g.nodes))
    und.add_edges_from(sorted(tuple(sorted(e)) for e in g.edges))
    found = nx.community.louvain_communities(und, seed=LOUVAIN_SEED)
    ranked = sorted(found, key=lambda c: (-len(c), min(c)))
    member: dict[str, int] = {}
    head: dict[int, str] = {}
    for i, people in enumerate(ranked, start=1):
        for p in people:
            member[p] = i
        head[i] = max(sorted(people), key=lambda p: scores.get(p, 0.0))
    return member, head


def compute(nodes: pd.DataFrame, edges: pd.DataFrame) -> pd.DataFrame:
    """Return one row of metrics per node id (``id`` plus the metric columns)."""
    deg = pd.concat([edges["src"], edges["dst"]]).value_counts()
    out = pd.DataFrame({"id": nodes["id"]})
    out["degree"] = out["id"].map(deg).fillna(0).astype("Int64")

    full = mentorship_graph(edges)
    scores = influence_scores(full)
    descendants, generation = tree_metrics(mentorship_graph(edges, TREE_TYPES))
    member, head = schools(full, scores)
    names = dict(zip(nodes["id"], nodes["name"], strict=True))

    def school_name(node: str) -> Any:
        sid = member.get(node)
        return None if sid is None else str(names.get(head[sid], head[sid]))

    ranked = out["id"].isin(set(full.nodes))
    out["influence_score"] = out["id"].map(scores).astype("Float64")
    out["academic_descendants"] = (
        out["id"].map(descendants).where(ranked).fillna(0).where(ranked).astype("Int64")
    )
    out["academic_generation"] = (
        out["id"].map(generation).where(ranked).fillna(0).where(ranked).astype("Int64")
    )
    out["school_id"] = out["id"].map(member).astype("Int64")
    out["school_name"] = out["id"].map(school_name).astype("object")
    return out


def add_metrics(nodes: pd.DataFrame, edges: pd.DataFrame) -> pd.DataFrame:
    """Return ``nodes`` with the metric columns added (replacing any older ones)."""
    metrics = compute(nodes, edges)
    keep = [c for c in nodes.columns if c == "id" or c not in metrics.columns]
    return nodes[keep].merge(metrics, on="id", how="left", validate="one_to_one")


def summary(nodes: pd.DataFrame) -> dict[str, Any]:
    """Headline numbers for the build report."""
    ranked = nodes[nodes["influence_score"].notna()]
    top = ranked.sort_values(["influence_score", "id"], ascending=[False, True]).head(10)
    return {
        "people_in_mentorship_graph": int(len(ranked)),
        "schools": int(ranked["school_id"].nunique()),
        "largest_school": int(ranked["school_id"].value_counts().max()) if len(ranked) else 0,
        "deepest_generation": (int(ranked["academic_generation"].max()) if len(ranked) else 0),
        "top_influence": [
            {"name": str(n), "influence_score": float(s)}
            for n, s in zip(top["name"], top["influence_score"], strict=True)
        ],
    }
