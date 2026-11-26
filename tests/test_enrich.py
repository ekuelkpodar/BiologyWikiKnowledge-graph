import math

import pandas as pd

from kg.dates import from_wikidata, resolve_wikidata
from kg.enrich import mentorship_edges

RANK = "http://wikiba.se/ontology#"


def test_from_wikidata_precisions() -> None:
    d = from_wikidata("1872-04-25T00:00:00Z", "11", RANK + "NormalRank")
    assert d and (d.year, d.month, d.day, d.precision, d.rank) == (1872, 4, 25, "day", "normal")
    y = from_wikidata("1952-01-01T00:00:00Z", 9)
    assert y and y.precision == "year" and y.month is None and y.usable_year == 1952
    c = from_wikidata("2000-01-01T00:00:00Z", "7")
    assert c and c.precision == "century" and c.usable_year is None
    assert c.display() == "20th c."
    dec = from_wikidata("1950-01-01T00:00:00Z", "8")
    assert dec and dec.display() == "1950s"
    bce = from_wikidata("-0043-03-15T00:00:00Z", "11")
    assert bce and bce.year == -43 and bce.is_bce


def test_from_wikidata_missing_values() -> None:
    assert from_wikidata(None, None) is None
    assert from_wikidata(math.nan, math.nan) is None
    d = from_wikidata("1900-01-01T00:00:00Z", math.nan)
    assert d and d.precision == "unknown"


def test_julian_calendar() -> None:
    d = from_wikidata("1707-05-23T00:00:00Z", "11", None, "http://www.wikidata.org/entity/Q1985786")
    assert d and d.calendar == "julian"


def test_resolve_prefers_preferred_rank() -> None:
    a = from_wikidata("1924-09-04T00:00:00Z", "11", RANK + "NormalRank")
    b = from_wikidata("1924-12-07T00:00:00Z", "11", RANK + "PreferredRank")
    best, kind = resolve_wikidata([x for x in (a, b) if x])
    assert best and best.month == 12 and kind == "resolved_by_rank"


def test_resolve_drops_deprecated_and_reports_precision_conflict() -> None:
    a = from_wikidata("1947-01-01T00:00:00Z", "9", RANK + "NormalRank")
    b = from_wikidata("1947-06-23T00:00:00Z", "11", RANK + "NormalRank")
    z = from_wikidata("1800-06-23T00:00:00Z", "11", RANK + "DeprecatedRank")
    best, kind = resolve_wikidata([x for x in (a, b, z) if x])
    assert best and best.day == 23 and best.year == 1947 and kind == "precision"


def test_resolve_hard_conflict() -> None:
    a = from_wikidata("1900-05-05T00:00:00Z", "11", RANK + "NormalRank")
    b = from_wikidata("1901-05-05T00:00:00Z", "11", RANK + "NormalRank")
    best, kind = resolve_wikidata([x for x in (a, b) if x])
    assert best and best.year == 1900 and kind == "hard"


def test_mentorship_edges_normalised_and_deduplicated() -> None:
    claims = pd.DataFrame(
        [
            ("S", "P184", "A"),  # S's doctoral advisor is A  -> A advised S
            ("A", "P185", "S"),  # A's doctoral student is S  -> same edge
            ("S", "P737", "D"),  # S influenced by D          -> D influenced S
            ("S", "P1066", "Z"),  # Z outside node set         -> dropped
            ("S", "P184", "S"),  # self-loop                  -> dropped
        ],
        columns=["subject", "prop", "value"],
    ).replace({"S": "Q1", "A": "Q2", "D": "Q3", "Z": "Q99"})
    e = mentorship_edges(claims, {"Q1", "Q2", "Q3"})
    rows = {(r.source, r.target, r.relation) for r in e.itertuples()}
    assert rows == {("Q2", "Q1", "advised"), ("Q3", "Q1", "influenced")}
    adv = e[e["relation"] == "advised"].iloc[0]
    assert adv["evidence"] == ["Q1:P184", "Q2:P185"]
