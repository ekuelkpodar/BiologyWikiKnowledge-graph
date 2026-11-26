import pandas as pd

from kg.validate import (
    GENERIC_BIOLOGIST,
    OCCUPATION_ROOTS,
    bounded_ancestors,
    categorise,
    classify,
    first_sentence,
    mentorship_temporal_anomalies,
    normalise_name,
    possible_duplicates,
)

BIO = (GENERIC_BIOLOGIST, "biology")
BOTANIST = ("Q2374149", "biology")
POLITICIAN = ("Q82955", "politics_law_military")
ASTRONOMER = ("Q11063", "other_science")


def test_fictional_and_non_human() -> None:
    v = classify(False, True, [BIO], 0, "fictional character in Marvel Comics", None)
    assert v.category == "fictional" and v.confidence == 0.0
    assert classify(False, False, [BIO], 0, None, None).category == "non_human"


def test_missing_p31_is_treated_as_human() -> None:
    v = classify(None, False, [BIO, BOTANIST], 1, "Austrian botanist", None)
    assert v.category == "verified_biologist"
    assert "P31 missing; assumed human" in v.evidence


def test_clear_biologist_is_verified() -> None:
    v = classify(
        True,
        False,
        [BIO, BOTANIST],
        2,
        "Dutch botanist (1895–1966)",
        "X was a Dutch botanist and academic.",
    )
    assert v.category == "verified_biologist" and v.confidence == 0.95


def test_politician_with_only_generic_tag_is_not_biologist() -> None:
    v = classify(True, False, [BIO, POLITICIAN], 0, "ninth president of Latvia", None)
    assert v.category == "non_biologist" and v.confidence < 0.35


def test_mixed_career_requires_biology_in_text() -> None:
    # strong tags but nothing in description or lead -> not a biologist
    tags_only = classify(
        True,
        False,
        [BIO, BOTANIST, POLITICIAN],
        1,
        "Latvian politician",
        "X is a Latvian politician.",
    )
    assert tags_only.category == "non_biologist"
    # same tags, but the Wikipedia lead says botanist -> mixed career
    mixed = classify(
        True,
        False,
        [BIO, BOTANIST, POLITICIAN],
        1,
        "Finnish politician",
        "X was prime minister. He became a botanist.",
    )
    assert mixed.category == "mixed_career"


def test_other_scientist_unless_lead_says_biology() -> None:
    astro = classify(
        True, False, [BIO, ASTRONOMER, ASTRONOMER], 0, "Italian astronomer", "X was an astronomer."
    )
    assert astro.category == "other_scientist"
    doc = classify(
        True,
        False,
        [BIO, BOTANIST],
        1,
        "American physician",
        "X was a physician, human geneticist and embryologist.",
    )
    assert doc.category != "other_scientist"


def test_absence_of_evidence_is_unverified_not_negative() -> None:
    v = classify(True, False, [BIO], 0, None, None)
    assert v.category == "unverified"


def test_categorise_precedence() -> None:
    # biologist is a subclass of scientist: biology wins
    assert categorise({"Q864503", "Q901"}, OCCUPATION_ROOTS)[0] == "biology"
    assert categorise(set(), OCCUPATION_ROOTS) == []


def test_first_sentence() -> None:
    assert first_sentence("A was a botanist. He was born in B.") == "A was a botanist."
    assert first_sentence(None) == ""


def test_normalise_name() -> None:
    assert normalise_name("Jan Evangelista Purkyně") == "jan evangelista purkyne"
    assert normalise_name(float("nan")) == ""


def test_possible_duplicates() -> None:
    p = pd.DataFrame(
        {
            "qid": ["Q1", "Q2", "Q3"],
            "label": ["Ann Lee", "Ann  Lée", "Ann Lee"],
            "birth_year": [1900, 1900, 1950],
        }
    )
    d = possible_duplicates(p)
    assert list(zip(d["qid"], d["duplicate_qid"], strict=True)) == [("Q1", "Q2")]


def test_mentor_younger_than_mentee() -> None:
    edges = pd.DataFrame(
        {
            "source": ["A", "B"],
            "target": ["S", "S"],
            "relation": ["advised", "influenced"],
            "evidence": [[], []],
        }
    )
    persons = pd.DataFrame({"qid": ["A", "B", "S"], "birth_year": [1950, 1990, 1940]})
    bad = mentorship_temporal_anomalies(edges, persons)
    assert list(bad["source"]) == ["A"]  # influence edges are exempt


class FakeWD:
    """Minimal stand-in for WikidataSparql.run_batched over a parent table."""

    def __init__(self, parents: dict[str, list[str]]) -> None:
        self.parents = parents

    def run_batched(self, name: str, qids, batch_size: int = 200, extra=None):  # noqa: ANN001
        return [{"item": q, "parent": p} for q in qids for p in self.parents.get(q, [])]


def test_bounded_ancestors_depth_limit() -> None:
    wd = FakeWD(
        {
            "botany": ["biology"],
            "deep": ["a"],
            "a": ["b"],
            "b": ["c"],
            "c": ["d"],
            "d": ["biology"],
            "physics": ["science"],
        }
    )
    out = bounded_ancestors(wd, ["botany", "deep", "physics"], {"biology"}, max_depth=4)  # type: ignore[arg-type]
    assert out["botany"] == {"biology"}
    assert out["deep"] == set()  # 5 hops away
    assert out["physics"] == set()
