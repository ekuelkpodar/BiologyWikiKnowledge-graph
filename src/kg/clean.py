"""Phase 1 — clean, normalise and deduplicate the scraped Wikidata biologist list.

Input : ``data/raw/biologist.csv`` (scraper export with meaningless headers)
Output: ``data/interim/people_clean.parquet`` — one row per Wikidata entity
        ``reports/data_quality.json``         — before/after counts for every issue
        ``reports/date_conflicts.csv``        — every entity with conflicting dates

Run: ``python -m kg.clean`` (or ``make clean-data``).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from kg import SOURCE_DATASET, WD_ENTITY_PREFIX
from kg.dates import MONTHS, ParsedDate, choose_canonical, parse_date

log = logging.getLogger(__name__)

RAW_COLUMNS: dict[str, str] = {
    "explore href": "wd_uri",
    "item-link": "wd_prefixed",
    "tablescraper-selected-row": "label",
    "tablescraper-selected-row 2": "birth_raw",
    "tablescraper-selected-row 3": "death_raw",
    "item-link 2": "wikipedia_url_bracketed",
    "item-link href 2": "wikipedia_url",
}

QID_RE = re.compile(r"Q[1-9]\d*")
URI_QID_RE = re.compile(r"^https?://www\.wikidata\.org/entity/(Q[1-9]\d*)$")
WIKI_RE = re.compile(r"^https?://en\.wikipedia\.org/wiki/(?P<title>.+)$")
DISAMBIG_RE = re.compile(r"_\((?P<d>[^)]+)\)$")

# No death date and born on/after this year -> plausibly alive (age <= 100 in 2026).
LIKELY_LIVING_MIN_BIRTH_YEAR = 1926
MAX_PLAUSIBLE_LIFESPAN = 115
MIN_PLAUSIBLE_LIFESPAN = 15
MIN_PLAUSIBLE_AGE_LIVING = 22  # younger than this in REFERENCE_YEAR -> suspect birth date
REFERENCE_YEAR = 2026

# Wikipedia title disambiguators that clearly denote a non-science occupation.
# A *hint only* — the authoritative classifier (Phase 3) uses Wikidata P106/P31.
NON_SCIENCE_DISAMBIGUATOR_TOKENS: tuple[str, ...] = (
    "politician",
    "footballer",
    "football",
    "linebacker",
    "swimmer",
    "composer",
    "musician",
    "lyricist",
    "comedian",
    "character",
    "archie_comics",
    "youtuber",
    "tv_presenter",
    "javelin_thrower",
    "mountaineer",
    "climber",
    "bishop",
    "evangelist",
    "chaplain",
    "jesuit",
    "raja",
    "printer",
    "publisher",
    "photographer",
    "weapons_expert",
    "whistleblower",
    "activist",
)


# --------------------------------------------------------------------------- helpers


def extract_qid(uri: str) -> str | None:
    """Return the Q-id from a Wikidata entity URI, or ``None`` if malformed."""
    m = URI_QID_RE.match(uri.strip())
    return m.group(1) if m else None


def normalise_wikipedia_url(url: str) -> str | None:
    """Strip ``<>``, percent-decode and validate an English Wikipedia URL.

    Returns ``None`` for anything that is not an en.wikipedia.org article URL — e.g.
    Wikidata blank-node ``.well-known/genid`` IRIs that leak in for "unknown value".
    """
    s = url.strip().strip("<>").strip()
    if not s:
        return None
    s = urllib.parse.unquote(s)
    if not WIKI_RE.match(s):
        return None
    return s.replace("http://", "https://", 1)


def wikipedia_disambiguator(url: str | None) -> str | None:
    """Return the ``(…)`` disambiguator of a Wikipedia title, lower-cased."""
    if not url:
        return None
    m = DISAMBIG_RE.search(url)
    return m.group("d").lower() if m else None


def is_non_science_disambiguator(d: str | None) -> bool:
    """Return True if a title disambiguator names a clearly non-scientific occupation."""
    if not d:
        return False
    return any(tok in d for tok in NON_SCIENCE_DISAMBIGUATOR_TOKENS)


def _date_dict(d: ParsedDate | None) -> dict[str, Any] | None:
    if d is None:
        return None
    return {
        "raw": d.raw,
        "year": d.year,
        "month": d.month,
        "day": d.day,
        "precision": d.precision,
        "is_bce": d.is_bce,
    }


@dataclass(frozen=True)
class LifeFacts:
    """Point-estimate years, vital status and plausibility flags derived from dates."""

    birth_year: int | None
    death_year: int | None
    vital: str
    lifespan: int | None
    flags: list[str]


def life_facts(birth: ParsedDate | None, death: ParsedDate | None) -> LifeFacts:
    """Derive usable years, vital status and plausibility flags from canonical dates.

    Only day/month/year precision dates yield point-estimate years; coarser values
    (decade, century, …) are kept elsewhere but not used for lifespan or living status.
    """
    flags: list[str] = []
    by = birth.usable_year if birth else None
    dy = death.usable_year if death else None
    recent = by is not None and by > REFERENCE_YEAR - MIN_PLAUSIBLE_AGE_LIVING
    if recent:
        flags.append("birth_implausibly_recent")
    if death is not None:
        vital = "deceased"
    elif recent:
        vital = "unknown"
    elif by is not None and by >= LIKELY_LIVING_MIN_BIRTH_YEAR:
        vital = "likely_living"
    elif by is not None:
        vital = "death_unknown"
        flags.append("death_missing_presumed_deceased")
    else:
        vital = "unknown"

    lifespan = dy - by if (by is not None and dy is not None) else None
    if lifespan is not None and lifespan < 0:
        flags.append("death_before_birth")
    if lifespan is not None and 0 <= lifespan < MIN_PLAUSIBLE_LIFESPAN:
        flags.append("lifespan_implausibly_short")
    if lifespan is not None and lifespan > MAX_PLAUSIBLE_LIFESPAN:
        flags.append("lifespan_implausible")
    return LifeFacts(by, dy, vital, lifespan, flags)


# --------------------------------------------------------------------------- core


def load_raw(path: Path) -> pd.DataFrame:
    """Read the raw scraper CSV as strings and rename columns to meaningful names."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = set(RAW_COLUMNS) - set(df.columns)
    if missing:
        raise ValueError(f"Unexpected CSV schema, missing columns: {sorted(missing)}")
    df = df.rename(columns=RAW_COLUMNS)[list(RAW_COLUMNS.values())]
    df = df.apply(lambda c: c.str.strip())
    df["qid"] = df["wd_uri"].map(extract_qid)
    return df


def deduplicate(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Collapse rows to one per QID, keeping every conflicting date as a candidate.

    Returns ``(people, conflicts)``. The scraper emitted the cross product of every
    birth × death value Wikidata holds, so duplicates are re-assembled from the
    distinct non-empty values per entity.
    """
    records: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for qid, g in df.groupby("qid", sort=True):
        labels = sorted({v for v in g["label"] if v})
        label = next((v for v in labels if not QID_RE.fullmatch(v)), None)

        urls = sorted(
            {u for u in map(normalise_wikipedia_url, g["wikipedia_url"]) if u}
            | {u for u in map(normalise_wikipedia_url, g["wikipedia_url_bracketed"]) if u}
        )
        invalid_urls = sorted(
            {u for u in g["wikipedia_url"] if u and normalise_wikipedia_url(u) is None}
        )

        births = [p for p in map(parse_date, sorted(set(g["birth_raw"]))) if p]
        deaths = [p for p in map(parse_date, sorted(set(g["death_raw"]))) if p]
        birth, birth_conflict = choose_canonical(births)
        death, death_conflict = choose_canonical(deaths)

        flags: list[str] = []
        if label is None:
            flags.append("label_missing")
        if not urls:
            flags.append("wikipedia_url_missing")
        if invalid_urls:
            flags.append("wikipedia_url_invalid_value")
        if birth is None and death is None:
            flags.append("no_dates")
        elif birth is None:
            flags.append("birth_missing")
        if birth is not None and birth.jan1_downgraded:
            flags.append("birth_jan1_year_precision")
        if death is not None and death.jan1_downgraded:
            flags.append("death_jan1_year_precision")
        if birth is not None and birth.precision == "century":
            flags.append("birth_century_precision_suspect")
        if death is not None and death.precision == "century":
            flags.append("death_century_precision_suspect")
        if any(d.precision == "unknown" for d in births + deaths):
            flags.append("date_unparseable")
        if birth_conflict != "none":
            flags.append(f"birth_conflict_{birth_conflict}")
        if death_conflict != "none":
            flags.append(f"death_conflict_{death_conflict}")

        life = life_facts(birth, death)
        flags.extend(life.flags)
        by, dy, vital, lifespan = life.birth_year, life.death_year, life.vital, life.lifespan

        canonical_url = urls[0] if urls else None
        disamb = wikipedia_disambiguator(canonical_url)
        if is_non_science_disambiguator(disamb):
            flags.append("hint_non_science_disambiguator")

        records.append(
            {
                "qid": qid,
                "node_id": f"wd:{qid}",
                "wd_uri": f"{WD_ENTITY_PREFIX}{qid}",
                "label": label,
                "wikipedia_url": canonical_url,
                "wikipedia_urls_all": urls,
                "wikipedia_disambiguator": disamb,
                "birth_year": by,
                "birth_year_as_given": birth.year if birth else None,
                "birth_month": birth.month if birth else None,
                "birth_day": birth.day if birth else None,
                "birth_precision": birth.precision if birth else "unknown",
                "birth_display": birth.display() if birth else None,
                "death_year": dy,
                "death_year_as_given": death.year if death else None,
                "death_month": death.month if death else None,
                "death_day": death.day if death else None,
                "death_precision": death.precision if death else "unknown",
                "death_display": death.display() if death else None,
                "date_candidates": {
                    "birth": [_date_dict(d) for d in births],
                    "death": [_date_dict(d) for d in deaths],
                },
                "birth_conflict": birth_conflict,
                "death_conflict": death_conflict,
                "date_resolution": "heuristic_pre_enrichment",
                "lifespan_years": lifespan,
                "vital_status": vital,
                "n_raw_rows": len(g),
                "flags": flags,
                "source_dataset": SOURCE_DATASET,
            }
        )
        if birth_conflict != "none" or death_conflict != "none":
            conflicts.append(
                {
                    "qid": qid,
                    "label": label,
                    "n_raw_rows": len(g),
                    "birth_candidates": " | ".join(d.raw for d in births),
                    "birth_canonical": birth.raw if birth else None,
                    "birth_conflict": birth_conflict,
                    "death_candidates": " | ".join(d.raw for d in deaths),
                    "death_canonical": death.raw if death else None,
                    "death_conflict": death_conflict,
                }
            )
            log.debug("date conflict %s %s", qid, conflicts[-1])

    return pd.DataFrame.from_records(records), pd.DataFrame.from_records(conflicts)


# --------------------------------------------------------------------------- report


def _month_distribution(raw: pd.Series) -> dict[str, int]:
    months = raw[raw != ""].str.extract(r"^\d{1,2} ([A-Z][a-z]+) ")[0].dropna()
    counts = Counter(months)
    return {m: int(counts.get(m, 0)) for m in MONTHS}


def build_report(raw: pd.DataFrame, people: pd.DataFrame) -> dict[str, Any]:
    """Assemble before/after data-quality counts. Every number is computed here."""
    per_q = raw.groupby("qid")
    n_birth_vals = per_q["birth_raw"].agg(lambda s: len({v for v in s if v}))
    n_death_vals = per_q["death_raw"].agg(lambda s: len({v for v in s if v}))
    has_any_date = (raw["birth_raw"] != "") | (raw["death_raw"] != "")
    no_dates_entity = ~has_any_date.groupby(raw["qid"]).any()
    jan1_birth_entity = raw["birth_raw"].str.startswith("1 January ").groupby(raw["qid"]).any()
    years = raw["birth_raw"].str.extract(r"(\d{1,4})$")[0].dropna().astype(int)
    dyears = raw["death_raw"].str.extract(r"(\d{1,4})$")[0].dropna().astype(int)
    all_years = pd.concat([years, dyears])
    birth_months = _month_distribution(raw["birth_raw"])
    other_months = [v for k, v in birth_months.items() if k != "January"]

    flag_counts = Counter(f for fl in people["flags"] for f in fl)
    no_death = (people["death_precision"] == "unknown") & people["birth_year"].notna()
    disamb_hits = people.loc[
        people["flags"].map(lambda f: "hint_non_science_disambiguator" in f),
        ["qid", "label", "wikipedia_disambiguator"],
    ]

    def vc(s: pd.Series) -> dict[str, int]:
        return {str(k): int(v) for k, v in s.value_counts().sort_index().items()}

    return {
        "source_file": "data/raw/biologist.csv",
        "before": {
            "raw_rows": int(len(raw)),
            "unique_entities": int(raw["qid"].nunique()),
            "rows_with_malformed_uri": int(raw["qid"].isna().sum()),
            "duplicate_rows": int(len(raw) - raw["qid"].nunique()),
            "max_rows_per_entity": int(per_q.size().max()),
            "label_is_bare_qid_rows": int(raw["label"].str.fullmatch(QID_RE.pattern).sum()),
            "rows_with_no_dates": int(((raw["birth_raw"] == "") & (raw["death_raw"] == "")).sum()),
            "rows_with_no_birth": int((raw["birth_raw"] == "").sum()),
            "rows_with_no_death": int((raw["death_raw"] == "").sum()),
            "rows_birth_on_1_january": int(raw["birth_raw"].str.startswith("1 January ").sum()),
            "rows_death_on_1_january": int(raw["death_raw"].str.startswith("1 January ").sum()),
            "birth_month_distribution_rows": birth_months,
            "january_vs_mean_other_month_ratio": round(
                birth_months["January"] / (sum(other_months) / len(other_months)), 2
            ),
            "year_min": int(all_years.min()),
            "year_max": int(all_years.max()),
            "zero_padded_year_values": int(
                pd.concat([raw["birth_raw"], raw["death_raw"]]).str.contains(r" 0\d{3}$").sum()
            ),
            "bce_values": int(
                pd.concat([raw["birth_raw"], raw["death_raw"]])
                .str.contains(r"(?:BCE?|^-|\s-\d)", regex=True)
                .sum()
            ),
            "wikipedia_url_columns_differ_raw": int(
                (raw["wikipedia_url_bracketed"].str.strip("<>") != raw["wikipedia_url"]).sum()
            ),
            "wikipedia_url_columns_differ_after_percent_decoding": int(
                (
                    raw["wikipedia_url_bracketed"].str.strip("<>").map(urllib.parse.unquote)
                    != raw["wikipedia_url"].map(urllib.parse.unquote)
                ).sum()
            ),
            "entities_with_2plus_birth_dates": int((n_birth_vals >= 2).sum()),
            "entities_with_2plus_death_dates": int((n_death_vals >= 2).sum()),
            "entities_with_no_dates": int(no_dates_entity.sum()),
            "entities_with_any_birth_on_1_january": int(jan1_birth_entity.sum()),
        },
        "after": {
            "people": int(len(people)),
            "label_missing": int(flag_counts["label_missing"]),
            "wikipedia_url_missing": int(flag_counts["wikipedia_url_missing"]),
            "wikipedia_url_invalid_value": int(flag_counts["wikipedia_url_invalid_value"]),
            "no_dates": int(flag_counts["no_dates"]),
            "birth_missing_but_death_present": int(flag_counts["birth_missing"]),
            "birth_precision": vc(people["birth_precision"]),
            "death_precision": vc(people["death_precision"]),
            "birth_jan1_downgraded_to_year_or_century_precision": int(
                flag_counts["birth_jan1_year_precision"]
            ),
            "birth_century_precision_suspect": int(flag_counts["birth_century_precision_suspect"]),
            "death_century_precision_suspect": int(flag_counts["death_century_precision_suspect"]),
            "birth_jan1_by_year_top10": {
                str(int(k)): int(v)
                for k, v in people.loc[
                    people["flags"].map(lambda f: "birth_jan1_year_precision" in f),
                    "birth_year_as_given",
                ]
                .value_counts()
                .head(10)
                .items()
            },
            "death_jan1_downgraded_to_year_or_century_precision": int(
                flag_counts["death_jan1_year_precision"]
            ),
            "birth_conflicts": vc(people.loc[people["birth_conflict"] != "none", "birth_conflict"]),
            "death_conflicts": vc(people.loc[people["death_conflict"] != "none", "death_conflict"]),
            "entities_with_any_date_conflict": int(
                ((people["birth_conflict"] != "none") | (people["death_conflict"] != "none")).sum()
            ),
            "date_unparseable": int(flag_counts["date_unparseable"]),
            "canonical_birth_year_min": int(people["birth_year"].min()),
            "canonical_birth_year_max": int(people["birth_year"].max()),
            "vital_status": vc(people["vital_status"]),
            "no_death_date": int(no_death.sum()),
            "no_death_date_born_ge_1926": int(
                (no_death & (people["birth_year"] >= LIKELY_LIVING_MIN_BIRTH_YEAR)).sum()
            ),
            "death_before_birth": int(flag_counts["death_before_birth"]),
            "lifespan_gt_115": int(flag_counts["lifespan_implausible"]),
            "lifespan_lt_15": int(flag_counts["lifespan_implausibly_short"]),
            "birth_implausibly_recent": int(flag_counts["birth_implausibly_recent"]),
            "implausible_date_examples": people.loc[
                people["flags"].map(
                    lambda f: bool(
                        {"birth_implausibly_recent", "lifespan_implausibly_short"} & set(f)
                    )
                ),
                ["qid", "label", "birth_display", "death_display"],
            ].to_dict(orient="records"),
            "births_by_century": vc((people["birth_year"].dropna() // 100 * 100).astype(int)),
        },
        "preliminary_non_biologist_hints": {
            "note": (
                "Wikipedia title disambiguators naming a non-science occupation. A hint "
                "only; Phase 3 classifies using Wikidata P31/P106/P101."
            ),
            "count": int(len(disamb_hits)),
            "examples": disamb_hits.head(40).to_dict(orient="records"),
            "all_disambiguators": dict(
                Counter(people["wikipedia_disambiguator"].dropna()).most_common()
            ),
        },
        "notes": {
            "jan1_rule": "1 January dates are treated as year precision until Phase 2 "
            "enrichment retrieves Wikidata's explicit time precision.",
            "canonical_date_rule": "Pre-enrichment: best precision, then earliest. "
            "'precision' conflicts = same year, one value is a 1-January placeholder; "
            "'hard' conflicts = different years or different exact days.",
            "century_rule": "1 January in a year ending 00/01 (e.g. 2000, 1901) is "
            "treated as a suspected Wikidata century-precision value: kept in "
            "date_candidates and *_year_as_given but excluded from birth_year/death_year, "
            "lifespan and vital status. Decade-precision values (e.g. 1 January 1950) "
            "cannot be told apart from year precision until Phase 2.",
            "likely_living_rule": (
                f"No death date and birth year >= {LIKELY_LIVING_MIN_BIRTH_YEAR} "
                f"(age <= {REFERENCE_YEAR - LIKELY_LIVING_MIN_BIRTH_YEAR})."
            ),
        },
    }


# --------------------------------------------------------------------------- cli


def _json_safe(obj: Any) -> Any:
    """Recursively replace float NaN (pandas missing values) with ``None``."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float) and obj != obj:
        return None
    return obj


def run(raw_path: Path, out_parquet: Path, report_path: Path, conflicts_path: Path) -> dict:
    """Execute Phase 1 end to end and return the data-quality report."""
    raw = load_raw(raw_path)
    people, conflicts = deduplicate(raw)
    report = build_report(raw, people)

    for p in (out_parquet, report_path, conflicts_path):
        p.parent.mkdir(parents=True, exist_ok=True)
    people.to_parquet(out_parquet, index=False)
    conflicts.to_csv(conflicts_path, index=False)
    report_path.write_text(
        json.dumps(_json_safe(report), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    log.info(
        "%d raw rows -> %d people; %d with date conflicts",
        len(raw),
        len(people),
        len(conflicts),
    )
    return report


def main() -> None:
    """CLI entry point."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--raw", type=Path, default=Path("data/raw/biologist.csv"))
    ap.add_argument("--out", type=Path, default=Path("data/interim/people_clean.parquet"))
    ap.add_argument("--report", type=Path, default=Path("reports/data_quality.json"))
    ap.add_argument("--conflicts", type=Path, default=Path("reports/date_conflicts.csv"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.raw, args.out, args.report, args.conflicts)


if __name__ == "__main__":
    main()
