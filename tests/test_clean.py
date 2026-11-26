from pathlib import Path

import pandas as pd
import pytest

from kg.clean import (
    deduplicate,
    extract_qid,
    is_non_science_disambiguator,
    load_raw,
    normalise_wikipedia_url,
)
from kg.dates import choose_canonical, parse_date

HEADER = (
    '"explore href","item-link","tablescraper-selected-row","tablescraper-selected-row 2",'
    '"tablescraper-selected-row 3","item-link 2","item-link href 2"'
)


def row(q: str, label: str, b: str, d: str, url: str) -> str:
    return (
        f'"http://www.wikidata.org/entity/{q}","wd:{q}","{label}","{b}","{d}",' f'"<{url}>","{url}"'
    )


# ----------------------------------------------------------------- dates


def test_parse_day_precision() -> None:
    d = parse_date("25 April 1872")
    assert d and (d.year, d.month, d.day, d.precision) == (1872, 4, 25, "day")


def test_jan1_downgraded_to_year_precision() -> None:
    d = parse_date("1 January 1952")
    assert d and d.precision == "year" and d.year == 1952 and d.month is None
    assert d.jan1_downgraded and d.display() == "c. 1952"


def test_zero_padded_year() -> None:
    d = parse_date("1 December 0868")
    assert d and d.year == 868 and d.zero_padded_year and d.precision == "day"


@pytest.mark.parametrize(
    "raw,year", [("15 March 44 BCE", -44), ("3 May -44", -44), ("300 BC", -300)]
)
def test_bce(raw: str, year: int) -> None:
    d = parse_date(raw)
    assert d and d.year == year and d.is_bce


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_empty(raw: str | None) -> None:
    assert parse_date(raw) is None


def test_garbage_is_kept_as_unknown() -> None:
    d = parse_date("circa the 1800s")
    assert d and d.precision == "unknown" and d.year is None


def test_canonical_precision_conflict_prefers_day() -> None:
    cands = [parse_date("1 January 1947"), parse_date("23 June 1947")]
    best, kind = choose_canonical([c for c in cands if c])
    assert best and best.raw == "23 June 1947" and kind == "precision"


def test_canonical_hard_conflict() -> None:
    cands = [parse_date("5 May 1900"), parse_date("5 May 1901")]
    best, kind = choose_canonical([c for c in cands if c])
    assert best and best.year == 1900 and kind == "hard"


def test_canonical_two_exact_days_same_year_is_hard() -> None:
    cands = [parse_date("5 May 1900"), parse_date("6 May 1900")]
    _, kind = choose_canonical([c for c in cands if c])
    assert kind == "hard"


# ----------------------------------------------------------------- helpers


def test_extract_qid() -> None:
    assert extract_qid("http://www.wikidata.org/entity/Q183337") == "Q183337"
    assert extract_qid("wd:Q1") is None


def test_url_normalisation() -> None:
    enc = "https://en.wikipedia.org/wiki/Josef_Aloys_Fr%C3%B6lich"
    assert (
        normalise_wikipedia_url(f"<{enc}>") == "https://en.wikipedia.org/wiki/Josef_Aloys_Frölich"
    )
    assert normalise_wikipedia_url("http://www.wikidata.org/.well-known/genid/abc") is None


def test_disambiguator_hint() -> None:
    assert is_non_science_disambiguator("footballer,_born_1938")
    assert not is_non_science_disambiguator("biologist")
    assert not is_non_science_disambiguator(None)


# ----------------------------------------------------------------- dedupe


@pytest.fixture()
def raw_df(tmp_path: Path) -> pd.DataFrame:
    url = "https://en.wikipedia.org/wiki/Aaron_Louis_Treadwell"
    lines = [
        HEADER,
        row("Q1", "Aaron Louis Treadwell", "23 December 1866", "1 January 1947", url),
        row("Q1", "Aaron Louis Treadwell", "23 December 1866", "23 June 1947", url),
        row("Q2", "Q2", "", "", "https://en.wikipedia.org/wiki/X"),
        row("Q3", "Young Person", "4 May 1990", "", "https://en.wikipedia.org/wiki/Y_(footballer)"),
        row("Q4", "Old Person", "4 May 1850", "", "https://en.wikipedia.org/wiki/Z"),
    ]
    p = tmp_path / "raw.csv"
    p.write_text("\n".join(lines) + "\n")
    return load_raw(p)


def test_dedupe_one_row_per_qid(raw_df: pd.DataFrame) -> None:
    people, conflicts = deduplicate(raw_df)
    assert list(people["qid"]) == ["Q1", "Q2", "Q3", "Q4"]
    q1 = people.set_index("qid").loc["Q1"]
    assert q1["death_display"] == "1947-06-23"
    assert q1["death_conflict"] == "precision"
    assert len(q1["date_candidates"]["death"]) == 2
    assert q1["n_raw_rows"] == 2
    assert list(conflicts["qid"]) == ["Q1"]


def test_flags_and_vital_status(raw_df: pd.DataFrame) -> None:
    people, _ = deduplicate(raw_df)
    p = people.set_index("qid")
    assert pd.isna(p.loc["Q2", "label"])
    assert {"label_missing", "no_dates"} <= set(p.loc["Q2", "flags"])
    assert p.loc["Q3", "vital_status"] == "likely_living"
    assert "hint_non_science_disambiguator" in p.loc["Q3", "flags"]
    assert p.loc["Q4", "vital_status"] == "death_unknown"
    assert (people["source_dataset"] == "biology").all()
    assert p.loc["Q1", "node_id"] == "wd:Q1"


@pytest.mark.parametrize("raw", ["1 January 2000", "1 January 1901"])
def test_century_precision_suspect(raw: str) -> None:
    d = parse_date(raw)
    assert d and d.precision == "century" and d.display().startswith("20th c.")


def test_century_birth_excluded_from_lifespan(tmp_path: Path) -> None:
    p = tmp_path / "raw.csv"
    p.write_text(
        HEADER + "\n" + row("Q9", "Leah", "1 January 1901", "", "https://en.wikipedia.org/wiki/L")
    )
    people, _ = deduplicate(load_raw(p))
    r = people.iloc[0]
    assert pd.isna(r["birth_year"]) and r["birth_year_as_given"] == 1901
    assert r["vital_status"] == "unknown"
    assert "birth_century_precision_suspect" in r["flags"]


def test_implausible_recent_birth_and_zero_lifespan(tmp_path: Path) -> None:
    p = tmp_path / "raw.csv"
    p.write_text(
        HEADER
        + "\n"
        + row("Q5", "Karl", "19 July 2025", "", "https://en.wikipedia.org/wiki/K")
        + "\n"
        + row("Q6", "Gabe", "1 April 2018", "1 April 2018", "https://en.wikipedia.org/wiki/G")
    )
    people = deduplicate(load_raw(p))[0].set_index("qid")
    assert "birth_implausibly_recent" in people.loc["Q5", "flags"]
    assert people.loc["Q5", "vital_status"] == "unknown"
    assert "lifespan_implausibly_short" in people.loc["Q6", "flags"]
