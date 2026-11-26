"""Phase 3 — validate people, score "is this really a biologist?", resolve entities.

Input : ``data/processed/{persons,claims,entities,wikipedia_intros,mentorship_edges}.parquet``
Output: ``data/processed/persons_validated.parquet``  persons + confidence, category, flags
        ``reports/anomalies.csv``                    one row per flagged seed person
        ``reports/validation.json``                  every number used in the write-up
        ``docs/data_quality.md``                     generated narrative (numbers from JSON)

Classifier design (rule-based, transparent, every point is explained in ``evidence``):

* Occupations (P106) and instance-of types (P31) are mapped to curated *root classes*
  via ``wdt:P279*`` on WDQS; fields of work (P101) via subclass-of/part-of chains of
  at most 4 hops, closed locally (the unbounded path times out on WDQS).
* Non-human items that descend from *fictional entity* / *character* are ``fictional``.
* Because the source list was built from "occupation = biologist", nearly everyone
  carries that tag; it is weak evidence. Stronger evidence is a *specific* biology
  occupation, a biology field of work, and how Wikidata/Wikipedia *describe* the person.
* Non-science occupations (politics, sport, arts, religion, business) and a non-science
  description are counter-evidence.

Run: ``python -m kg.validate`` (``--offline`` to require the cache).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from kg.clean import _json_safe
from kg.wikiclient import CachedClient, WikidataSparql

log = logging.getLogger(__name__)

GENERIC_BIOLOGIST = "Q864503"

# Root classes, verified by label against Wikidata on 2026-11-25.
OCCUPATION_ROOTS: dict[str, dict[str, str]] = {
    "biology": {
        "Q864503": "biologist",
        "Q18805": "naturalist",
        "Q2919046": "biochemist",
        "Q3126128": "geneticist",
        "Q2374149": "botanist",
        "Q350979": "zoologist",
    },
    "other_science": {
        "Q901": "scientist",
        "Q1650915": "researcher",
        "Q39631": "physician",
        "Q593644": "chemist",
        "Q169470": "physicist",
        "Q170790": "mathematician",
        "Q2732142": "statistician",
        "Q4773904": "anthropologist",
        "Q11063": "astronomer",
        "Q81096": "engineer",
        "Q3621491": "archaeologist",
    },
    "academic": {
        "Q1622272": "university teacher",
        "Q3400985": "academic",
        "Q1569495": "lecturer",
        "Q36180": "writer",
        "Q4964182": "philosopher",
        "Q201788": "historian",
    },
    "politics_law_military": {
        "Q82955": "politician",
        "Q193391": "diplomat",
        "Q16533": "judge",
        "Q40348": "lawyer",
        "Q1097498": "ruler",
        "Q116": "monarch",
        "Q2478141": "aristocrat",
        "Q47064": "military personnel",
        "Q15253558": "activist",
    },
    "sport": {"Q2066131": "athlete", "Q9149093": "mountaineer"},
    "arts_media": {
        "Q639669": "musician",
        "Q36834": "composer",
        "Q177220": "singer",
        "Q33999": "actor",
        "Q245068": "comedian",
        "Q1414443": "filmmaker",
        "Q483501": "artist",
        "Q1930187": "journalist",
    },
    "religion": {"Q2259532": "cleric", "Q42603": "priest", "Q1234713": "theologian"},
    "business": {"Q43845": "businessperson", "Q131524": "entrepreneur"},
}
NON_SCIENCE = ("politics_law_military", "sport", "arts_media", "religion", "business")
# Category precedence when an occupation reaches several roots (biologist -> scientist).
PRECEDENCE = ("biology", "other_science", *NON_SCIENCE, "academic")

TYPE_ROOTS: dict[str, str] = {
    "Q14897293": "fictional entity",
    "Q95074": "character",
    "Q15632617": "fictional human",
    "Q1114461": "comics character",
    "Q3658341": "literary character",
    "Q15773347": "film character",
    "Q4271324": "mythical character",
}

FIELD_ROOTS: dict[str, dict[str, str]] = {
    "biology": {"Q420": "biology", "Q864928": "life sciences"},
    "medicine": {"Q11190": "medicine"},
}

BIO_TEXT = re.compile(
    r"\b(?:\w*biolog\w*|botan\w*|zoolog\w*|ecolog\w*|entomolog\w*|ornitholog\w*|"
    r"geneti\w*|naturalist\w*|mycolog\w*|herpetolog\w*|ichthyolog\w*|physiolog\w*|"
    r"biochemi\w*|neuroscien\w*|virolog\w*|immunolog\w*|primatolog\w*|malacolog\w*|"
    r"lichenolog\w*|phycolog\w*|bryolog\w*|arachnolog\w*|taxonom\w*|anatom\w*|"
    r"embryolog\w*|life scien\w*|bacteriolog\w*|parasitolog\w*|ethol\w*|"
    r"paleontolog\w*|palaeontolog\w*|evolution\w*|conservation\w*|mammalog\w*|"
    r"limnolog\w*|oceanograph\w*|pharmacolog\w*|biophysic\w*|bioinformatic\w*|"
    r"geneticist|microb\w*|cell\w* scien\w*|plant scien\w*|marine scien\w*|"
    r"medical scien\w*|biomedic\w*|patholog\w*)\b",
    re.IGNORECASE,
)
NON_SCIENCE_TEXT = re.compile(
    r"\b(?:politician|member of (?:the )?(?:parliament|bundestag|house|senate|legislative)|"
    r"\bMP\b|mayor|minister|footballer|football player|(?:basketball|baseball|hockey|"
    r"tennis|volleyball|cricket|rugby) player|athlete|swimmer|cyclist|boxer|wrestler|"
    r"linebacker|olympi\w*|singer|actor|actress|musician|composer|rapper|comedian|"
    r"youtuber|television presenter|tv presenter|bishop|priest|evangelist|missionary|"
    r"businessman|businesswoman|entrepreneur|fictional|character|superhero|villain|"
    r"president|prime minister|head of state|governor|senator|diplomat|"
    r"journalist|activist|philanthropist|suffragist|human rights|"
    r"writer|novelist|poet|playwright|screenwriter|author|film director|painter|"
    r"broadcaster|podcaster|monarch|king|queen|prince|princess|emperor)\b",
    re.IGNORECASE,
)
OTHER_SCIENCE_TEXT = re.compile(
    r"\b(?:mathematician|astronomer|physicist|chemist|engineer|astronaut|cosmonaut|"
    r"sociologist|philosopher|psychologist|psychiatrist|physician|surgeon|geologist|"
    r"economist|historian|archaeologist|egyptologist|linguist|geographer|"
    r"statistician|computer scientist|pedagogue|educator)\b",
    re.IGNORECASE,
)

THRESHOLD_BIOLOGIST = 0.35
THRESHOLD_VERIFIED = 0.6
# Biology evidence at/above which a person with a non-science identity is "mixed".
BIO_EVIDENCE_STRONG = 0.45
NOT_BIOLOGIST_CATEGORIES = ("fictional", "non_human", "non_biologist", "other_scientist")


# --------------------------------------------------------------------------- hierarchy


def fetch_root_map(
    wd: WikidataSparql, template: str, qids: list[str], roots: dict[str, str]
) -> dict[str, set[str]]:
    """Return ``{item: {root qids it descends from}}`` via a hierarchy query."""
    rows = wd.run_batched(
        template,
        qids,
        batch_size=100,
        extra={"ROOTS": " ".join(f"wd:{r}" for r in sorted(roots))},
    )
    out: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        out[r["item"]].add(r["root"])
    return out


def bounded_ancestors(
    wd: WikidataSparql, qids: list[str], roots: set[str], max_depth: int = 4
) -> dict[str, set[str]]:
    """Return ``{item: roots reachable via P279/P361 within max_depth hops}``.

    Breadth-first over direct parents fetched in batches; the local closure avoids WDQS
    timeouts on unbounded ``(wdt:P279|wdt:P361)*`` paths.
    """
    parents: dict[str, set[str]] = defaultdict(set)
    frontier, seen = set(qids), set(qids)
    for _ in range(max_depth):
        if not frontier:
            break
        for r in wd.run_batched("parents", sorted(frontier), batch_size=200):
            parents[r["item"]].add(r["parent"])
        nxt = {p for q in frontier for p in parents.get(q, set())} - seen
        seen |= nxt
        frontier = nxt - roots  # no need to climb above a root

    out: dict[str, set[str]] = {}
    for q in qids:
        hit: set[str] = set()
        level, visited = {q}, {q}
        for _ in range(max_depth + 1):
            hit |= level & roots
            level = {p for x in level for p in parents.get(x, set())} - visited
            visited |= level
        out[q] = hit
    return out


def categorise(roots: set[str], table: dict[str, dict[str, str]]) -> list[str]:
    """Map a set of root QIDs to category names, ordered by :data:`PRECEDENCE`."""
    cats = {c for c, members in table.items() if roots & set(members)}
    order = [c for c in PRECEDENCE if c in cats] + sorted(cats - set(PRECEDENCE))
    return order


# --------------------------------------------------------------------------- classifier


@dataclass
class Verdict:
    """Classifier output for one person."""

    confidence: float
    category: str
    evidence: list[str] = field(default_factory=list)


def first_sentence(text: str | None) -> str:
    """Return the first sentence of a Wikipedia intro (cheap heuristic)."""
    if not text:
        return ""
    m = re.match(r"(.+?[.!?])(?:\s+[A-Z]|\s*$)", text.strip(), re.DOTALL)
    return (m.group(1) if m else text)[:600]


def classify(
    is_human: bool | None,
    is_fictional: bool,
    occupations: list[tuple[str, str]],
    bio_fields: int,
    description: str | None,
    intro: str | None,
) -> Verdict:
    """Score how likely a person is a biologist.

    Two separate signals:

    * ``bio_evidence`` — positive evidence only (occupations, fields, description,
      Wikipedia first sentence), in ``[0, 1]``;
    * ``identity_elsewhere`` — the description is non-science (and not biology), or
      non-science occupations outnumber biology ones without the description saying
      biology. Applied once as a ``-0.25`` penalty, never stacked.

    A non-biology identity is only overridden ("mixed career") when biology appears in
    the Wikidata description or the Wikipedia lead section — occupation tags alone
    often record a degree rather than a career.

    ``is_human`` is ``None`` when the item has no P31 at all (treated as human).
    ``occupations`` is a list of ``(occupation_qid, primary_category)``.
    """
    if is_human is False:
        if is_fictional:
            return Verdict(0.0, "fictional", ["P31 is a fictional entity / character"])
        return Verdict(0.0, "non_human", ["P31 is not human (Q5)"])

    ev: list[str] = [] if is_human else ["P31 missing; assumed human"]
    bio = 0.0
    cats = Counter(c for _, c in occupations)
    n_bio, n_sci = cats["biology"], cats["other_science"]
    n_non = sum(cats[c] for c in NON_SCIENCE)
    specific_bio = [q for q, c in occupations if c == "biology" and q != GENERIC_BIOLOGIST]

    if n_bio:
        bio += 0.30
        ev.append("+0.30 biology occupation")
    if specific_bio:
        bio += 0.15
        ev.append(f"+0.15 specific biology occupation ({len(specific_bio)})")
    if bio_fields:
        bio += 0.15
        ev.append(f"+0.15 biology/life-science field of work ({bio_fields})")
    if n_sci:
        bio += 0.05
        ev.append("+0.05 other science occupation")
    desc = description or ""
    desc_bio = bool(BIO_TEXT.search(desc))
    desc_non = bool(NON_SCIENCE_TEXT.search(desc)) and not desc_bio
    if desc_bio:
        bio += 0.25
        ev.append("+0.25 description mentions biology")
    if BIO_TEXT.search(first_sentence(intro)):
        bio += 0.10
        ev.append("+0.10 Wikipedia first sentence mentions biology")
    bio = round(min(1.0, bio), 2)

    # Identity is decided by how the person is *described* (Wikidata description or the
    # Wikipedia lead), not by occupation tags, which often record training only.
    lead_bio = bool(BIO_TEXT.search(intro or ""))
    text_bio = desc_bio or lead_bio
    desc_other_sci = bool(OTHER_SCIENCE_TEXT.search(desc)) and not desc_bio
    elsewhere = (desc_non and not desc_other_sci) or (
        n_non > n_bio and not desc_bio and not desc_other_sci
    )
    other_sci = (n_sci > n_bio or desc_other_sci) and not text_bio and not elsewhere
    conf = bio
    if elsewhere:
        conf -= 0.25
        ev.append("-0.25 primary identity outside science (description/occupations)")
    elif other_sci:
        conf -= 0.15
        ev.append("-0.15 primary identity in another science")
    conf = round(max(0.0, conf), 2)

    strong = bio >= BIO_EVIDENCE_STRONG
    if elsewhere:
        cat = "mixed_career" if (strong and text_bio) else "non_biologist"
        if cat == "mixed_career":
            ev.append("biology confirmed by description/Wikipedia lead -> mixed career")
    elif other_sci:
        cat = "other_scientist"
    elif conf >= THRESHOLD_VERIFIED:
        cat = "verified_biologist"
    elif conf >= THRESHOLD_BIOLOGIST:
        cat = "likely_biologist"
    else:
        cat = "unverified"
    return Verdict(conf, cat, ev)


# --------------------------------------------------------------------------- resolution


def normalise_name(name: object) -> str:
    """Casefold, strip accents and punctuation: ``"Hans  Spemann."`` -> ``"hans spemann"``."""
    if not isinstance(name, str) or not name:
        return ""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", s).split())


def possible_duplicates(persons: pd.DataFrame) -> pd.DataFrame:
    """Pairs of distinct QIDs with the same normalised name and the same birth year."""
    p = persons.assign(_n=persons["label"].map(normalise_name))
    p = p[(p["_n"] != "") & p["birth_year"].notna()]
    rows = []
    for (_, _), g in p.groupby(["_n", "birth_year"]):
        if len(g) > 1:
            qs = sorted(g["qid"])
            for other in qs[1:]:
                rows.append(
                    {
                        "qid": qs[0],
                        "duplicate_qid": other,
                        "label": g["label"].iloc[0],
                        "birth_year": int(g["birth_year"].iloc[0]),
                    }
                )
    return pd.DataFrame(rows, columns=["qid", "duplicate_qid", "label", "birth_year"])


def mentorship_temporal_anomalies(
    edges: pd.DataFrame, persons: pd.DataFrame, min_gap: int = 5
) -> pd.DataFrame:
    """Find advised/taught edges whose mentor was born after the mentee.

    Flags edges where the mentor is ``min_gap``+ years younger than the mentee —
    almost always a reversed P184/P185 statement in Wikidata.
    """
    by = persons.set_index("qid")["birth_year"]
    e = edges[edges["relation"].isin(["advised", "taught"])].copy()
    e["mentor_birth"] = e["source"].map(by)
    e["mentee_birth"] = e["target"].map(by)
    bad = e[(e["mentor_birth"] - e["mentee_birth"]) >= min_gap]
    return bad[["source", "target", "relation", "mentor_birth", "mentee_birth", "evidence"]]


# --------------------------------------------------------------------------- pipeline


def run(processed: Path, reports: Path, docs: Path, cache: Path, sparql: Path, offline: bool):
    """Execute Phase 3 end to end."""
    persons = pd.read_parquet(processed / "persons.parquet")
    claims = pd.read_parquet(processed / "claims.parquet")
    entities = pd.read_parquet(processed / "entities.parquet")
    intros = pd.read_parquet(processed / "wikipedia_intros.parquet")
    edges = pd.read_parquet(processed / "mentorship_edges.parquet")
    label: dict[str, Any] = {str(k): v for k, v in entities.set_index("qid")["label"].items()}

    wd = WikidataSparql(CachedClient(cache, min_interval=1.0, offline=offline), sparql)

    def qids_of(prop: str) -> list[str]:
        vals = claims.loc[claims["prop"] == prop, "value"]
        return sorted(v for v in set(vals) if re.fullmatch(r"Q[1-9]\d*", v))

    occ_q = qids_of("P106")
    type_q = sorted(set(qids_of("P31")) - {"Q5"})
    field_q = qids_of("P101")
    all_occ_roots = {q: lbl for cat in OCCUPATION_ROOTS.values() for q, lbl in cat.items()}
    all_field_roots = {q: lbl for cat in FIELD_ROOTS.values() for q, lbl in cat.items()}
    occ_map = fetch_root_map(wd, "subclass_roots", occ_q, all_occ_roots)
    type_map = fetch_root_map(wd, "subclass_roots", type_q, TYPE_ROOTS)
    field_map = bounded_ancestors(wd, field_q, set(all_field_roots))

    occ_cat = {
        q: (categorise(occ_map.get(q, set()), OCCUPATION_ROOTS) or ["other"])[0] for q in occ_q
    }
    field_is_bio = {q for q in field_q if field_map.get(q, set()) & set(FIELD_ROOTS["biology"])}
    fictional_types = {q for q in type_q if type_map.get(q)}
    intro_by_q = intros.set_index("qid")["intro"].to_dict()

    verdicts = []
    for r in persons.to_dict("records"):
        occs = [(str(q), occ_cat.get(str(q), "other")) for q in r["occupation"]]
        intro = intro_by_q.get(r["qid"])
        v = classify(
            is_human=True if r["is_human"] else (None if len(r["instance_of"]) == 0 else False),
            is_fictional=bool(set(r["instance_of"]) & fictional_types),
            occupations=occs,
            bio_fields=sum(1 for f in r["field_of_work"] if f in field_is_bio),
            description=r["description"] if isinstance(r["description"], str) else None,
            intro=intro if isinstance(intro, str) else None,
        )
        verdicts.append(v)
    persons["is_biologist_confidence"] = [v.confidence for v in verdicts]
    persons["biologist_category"] = [v.category for v in verdicts]
    persons["classifier_evidence"] = [v.evidence for v in verdicts]
    persons["is_biologist"] = ~persons["biologist_category"].isin(NOT_BIOLOGIST_CATEGORIES)
    persons["occupation_categories"] = [
        sorted({occ_cat.get(str(q), "other") for q in occ}) for occ in persons["occupation"]
    ]

    # --- entity resolution + relational anomalies
    dups = possible_duplicates(persons)
    temporal = mentorship_temporal_anomalies(edges, persons)
    dup_q = set(dups["qid"]) | set(dups["duplicate_qid"])
    temporal_q = set(temporal["source"]) | set(temporal["target"])

    shift = (
        (persons["birth_precision"] == "unknown")
        & (persons["death_precision"] != "unknown")
        & persons["phase1_death_display"].isna()
        & (persons["phase1_birth_display"] == persons["death_display"])
    )

    def anomaly_flags(r: Any, shifted: bool) -> list[str]:
        f: list[str] = []
        if r.biologist_category in (*NOT_BIOLOGIST_CATEGORIES, "mixed_career", "unverified"):
            f.append(r.biologist_category)
        if len(r.instance_of) == 0:
            f.append("instance_of_missing")
        for x in r.flags:
            if x in {
                "lifespan_implausible",
                "death_before_birth",
                "lifespan_implausibly_short",
                "birth_implausibly_recent",
                "birth_conflict_hard",
                "death_conflict_hard",
                "qid_redirected",
            }:
                f.append(x)
        if r.birth_precision in ("decade", "century", "millennium"):
            f.append(f"birth_{r.birth_precision}_precision")
        if shifted:
            f.append("scraper_shifted_death_into_birth")
        if r.qid in dup_q:
            f.append("possible_duplicate_entity")
        if r.qid in temporal_q:
            f.append("mentor_younger_than_mentee")
        if r.in_seed and len(r.sex_or_gender) == 0:
            f.append("gender_missing")
        return f

    persons["anomaly_flags"] = [
        anomaly_flags(r, bool(s)) for r, s in zip(persons.itertuples(), shift, strict=True)
    ]
    persons.to_parquet(processed / "persons_validated.parquet", index=False)

    seed = persons[persons["in_seed"]].copy()
    anomalies = seed[seed["anomaly_flags"].map(len) > 0].copy()
    anomalies["flags"] = anomalies["anomaly_flags"].map("|".join)
    anomalies["evidence"] = anomalies["classifier_evidence"].map("; ".join)
    anomalies["occupations"] = anomalies["occupation"].map(
        lambda qs: "; ".join(str(label.get(q, q)) for q in qs)
    )
    cols = [
        "qid",
        "label",
        "description",
        "biologist_category",
        "is_biologist_confidence",
        "flags",
        "occupations",
        "birth_display",
        "death_display",
        "evidence",
        "enwiki_url",
    ]
    reports.mkdir(parents=True, exist_ok=True)
    anomalies.sort_values(["is_biologist_confidence", "qid"])[cols].to_csv(
        reports / "anomalies.csv", index=False
    )
    temporal.to_csv(reports / "mentorship_temporal_anomalies.csv", index=False)
    dups.to_csv(reports / "possible_duplicates.csv", index=False)

    report = build_report(seed, persons, label, dups, temporal, occ_cat)
    (reports / "validation.json").write_text(
        json.dumps(_json_safe(report), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    ev = evaluate_gold(persons, Path("data/gold/biologist_gold.csv"))
    if ev:
        (reports / "classifier_eval.json").write_text(json.dumps(ev, indent=2) + "\n")
        log.info("gold eval test: %s", {k: ev["test"][k] for k in ("n", "accuracy")})
    docs.mkdir(parents=True, exist_ok=True)
    write_markdown(docs / "data_quality.md", reports)
    log.info("validation: %s", report["classifier"]["category_counts"])
    return report


def build_report(
    seed: pd.DataFrame,
    persons: pd.DataFrame,
    label: dict[str, Any],
    dups: pd.DataFrame,
    temporal: pd.DataFrame,
    occ_cat: dict[str, str],
) -> dict[str, Any]:
    """Assemble ``reports/validation.json``."""
    n = len(seed)
    cats = seed["biologist_category"].value_counts()
    not_bio = int(sum(cats.get(c, 0) for c in NOT_BIOLOGIST_CATEGORIES))

    def examples(cat: str, k: int = 12) -> list[dict[str, Any]]:
        g = seed[seed["biologist_category"] == cat].sort_values(
            ["sitelinks", "qid"], ascending=[False, True]
        )
        return [
            {
                "qid": r["qid"],
                "label": r["label"],
                "description": r["description"],
                "confidence": r["is_biologist_confidence"],
                "occupations": [label.get(q, q) for q in r["occupation"]][:8],
            }
            for r in g.head(k).to_dict("records")
        ]

    flag_counts = Counter(f for fl in seed["anomaly_flags"] for f in fl)
    names: dict[str, Any] = {str(k): v for k, v in persons.set_index("qid")["label"].items()}
    hist = pd.cut(seed["is_biologist_confidence"], bins=[-0.01, 0.2, 0.35, 0.6, 0.8, 1.0])
    occ_cat_counts = Counter(c for cs in seed["occupation_categories"] for c in cs)
    gender = Counter(label.get(g[0], g[0]) if len(g) else "unknown" for g in seed["sex_or_gender"])
    return {
        "seed_people": n,
        "headline": {
            "not_biologists": not_bio,
            "not_biologists_pct": round(100 * not_bio / n, 2),
            "mixed_career": int(cats.get("mixed_career", 0)),
            "mixed_career_pct": round(100 * cats.get("mixed_career", 0) / n, 2),
            "not_biologist_or_mixed_pct": round(
                100 * (not_bio + cats.get("mixed_career", 0)) / n, 2
            ),
            "upper_bound": int(not_bio + cats.get("mixed_career", 0) + cats.get("unverified", 0)),
            "upper_bound_pct": round(
                100 * (not_bio + cats.get("mixed_career", 0) + cats.get("unverified", 0)) / n,
                1,
            ),
            "definition": "not_biologists = fictional + non_human + non_biologist (primary "
            "identity outside science, weak biology evidence) + other_scientist (primary "
            "identity in another science, weak biology evidence). mixed_career = strong "
            "biology evidence plus a primary identity outside science. unverified = too "
            "little evidence either way (counted as biologists).",
            "unverified": int(cats.get("unverified", 0)),
        },
        "classifier": {
            "category_counts": {k: int(v) for k, v in cats.items()},
            "confidence_histogram": {
                str(k): int(v) for k, v in hist.value_counts(sort=False).items()
            },
            "thresholds": {
                "biologist": THRESHOLD_BIOLOGIST,
                "verified": THRESHOLD_VERIFIED,
                "strong_bio_evidence": BIO_EVIDENCE_STRONG,
            },
            "people_with_occupation_category": dict(occ_cat_counts.most_common()),
            "occupation_classes_by_category": dict(Counter(occ_cat.values()).most_common()),
        },
        "examples": {
            c: examples(c)
            for c in [*NOT_BIOLOGIST_CATEGORIES, "mixed_career", "unverified", "likely_biologist"]
        },
        "anomaly_flag_counts": dict(flag_counts.most_common()),
        "entity_resolution": {
            "possible_duplicate_pairs": int(len(dups)),
            "possible_duplicate_examples": dups.head(10).to_dict(orient="records"),
            "redirected_seed_qids": int(flag_counts.get("qid_redirected", 0)),
        },
        "mentorship_temporal_anomalies": {
            "edges": int(len(temporal)),
            "examples": [
                {
                    "mentor": names.get(r["source"]),
                    "mentee": names.get(r["target"]),
                    "mentor_birth": int(r["mentor_birth"]),
                    "mentee_birth": int(r["mentee_birth"]),
                }
                for r in temporal.head(10).to_dict("records")
            ],
        },
        "coverage_bias": {
            "gender_seed": dict(gender.most_common()),
            "female_pct_seed": round(100 * gender.get("female", 0) / n, 1),
        },
    }


# --------------------------------------------------------------------------- evaluation


def evaluate_gold(persons: pd.DataFrame, gold_path: Path) -> dict[str, Any] | None:
    """Compare predictions with the hand-labelled sample in ``data/gold``."""
    if not gold_path.exists():
        return None
    gold = pd.read_csv(gold_path)
    pred = persons.set_index("qid")
    g = gold[gold["qid"].isin(pred.index)].copy()
    g["pred"] = g["qid"].map(pred["is_biologist"]).astype(int)
    g["category"] = g["qid"].map(pred["biologist_category"])

    def metrics(df: pd.DataFrame) -> dict[str, Any]:
        y, p = df["gold_is_biologist"], df["pred"]
        tp_n = int(((y == 0) & (p == 0)).sum())  # "not a biologist" is the positive class
        fp_n = int(((y == 1) & (p == 0)).sum())
        fn_n = int(((y == 0) & (p == 1)).sum())
        return {
            "n": int(len(df)),
            "accuracy": round(float((y == p).mean()), 3),
            "precision_not_biologist": round(tp_n / (tp_n + fp_n), 3) if tp_n + fp_n else None,
            "recall_not_biologist": round(tp_n / (tp_n + fn_n), 3) if tp_n + fn_n else None,
        }

    share = persons.loc[persons["in_seed"], "biologist_category"].value_counts(normalize=True)

    def split_report(d: pd.DataFrame) -> dict[str, Any]:
        per_cat = {
            str(c): float((x["gold_is_biologist"] == x["pred"]).mean())
            for c, x in d.groupby("category")
        }
        weighted = sum(float(share.get(c, 0.0)) * a for c, a in per_cat.items())
        covered = sum(float(share.get(c, 0.0)) for c in per_cat)
        errs = d[d["gold_is_biologist"] != d["pred"]]
        return {
            **metrics(d),
            "population_weighted_accuracy": round(weighted / covered, 3) if covered else None,
            "unambiguous_only": metrics(d[d["ambiguous"] == 0]),
            "per_category_accuracy": {c: round(a, 3) for c, a in per_cat.items()},
            "errors": [
                f"{r.label} (predicted {r.category}; gold "
                f"{'biologist' if r.gold_is_biologist else 'not biologist'}"
                f"{', ambiguous' if r.ambiguous else ''})"
                for r in errs.itertuples()
            ],
        }

    return {
        "test": split_report(g[g["split"] == "test"]),
        "dev": split_report(g[g["split"] == "dev"]),
        "sampling": "Both splits are stratified random samples by predicted category, "
        "labelled blind from the Wikidata description + Wikipedia intro. dev (8/category, "
        "seed 42) was used to tune the rules; test (5/category, seed 7, disjoint) was drawn "
        "and labelled after tuning and is the honest estimate. Label = biology "
        "research/practice is a substantial part of the notable career (a biology degree "
        "alone does not count).",
    }


# --------------------------------------------------------------------------- markdown


def write_markdown(path: Path, reports: Path) -> None:
    """Render ``docs/data_quality.md`` purely from the JSON reports (no hand-typed stats)."""
    dq = json.loads((reports / "data_quality.json").read_text())
    en = json.loads((reports / "enrichment.json").read_text())
    va = json.loads((reports / "validation.json").read_text())
    gold_path = reports / "classifier_eval.json"
    gold = json.loads(gold_path.read_text()) if gold_path.exists() else None
    b, a, h = dq["before"], dq["after"], va["headline"]
    d = en["dates"]

    def ex_rows(cat: str, k: int = 8) -> str:
        return "\n".join(
            f"| [{e['label']}](https://www.wikidata.org/wiki/{e['qid']}) | {e['description'] or ''} "
            f"| {e['confidence']} |"
            for e in va["examples"][cat][:k]
        )

    md = f"""# Data quality report

> Generated by `python -m kg.validate` from `reports/*.json`. Do not edit by hand.

## Headline

**Between {round(h['not_biologists_pct'], 1)}% and {h['upper_bound_pct']}% of my "biologists" weren't
biologists.**

* **Lower bound — {h['not_biologists']:,} of {va['seed_people']:,} ({round(h['not_biologists_pct'], 1)}%):** fictional
  characters, and people whose primary identity is outside biology with little biology
  evidence (politicians, writers, footballers) or in another science (astronomers,
  sociologists, physicians). On a held-out hand-labelled sample this call is right
  {f"{round(100 * gold['test']['precision_not_biologist'])}%" if gold else "most"} of the time.
* **Upper bound — {h['upper_bound']:,} ({h['upper_bound_pct']}%):** adds {h['mixed_career']} people with a biology
  background but a career mostly elsewhere (often a biology degree followed by politics)
  and {h['unverified']} people with too little evidence to tell.

Every one of the {va['seed_people']:,} people carries the Wikidata occupation *biologist*;
that tag alone proves little. See [method](#how-the-classifier-works).

### Fictional characters in a list of biologists

| Item | Wikidata description | Confidence |
|---|---|---|
{ex_rows('fictional')}

### Not biologists: primary identity outside science

Most-linked examples (by Wikipedia sitelinks). Many studied biology, which is why
Wikidata tags them "biologist".

| Person | Wikidata description | Confidence |
|---|---|---|
{ex_rows('non_biologist', 12)}

### Not biologists: primary identity in another science

| Person | Wikidata description | Confidence |
|---|---|---|
{ex_rows('other_scientist', 8)}

### Mixed careers (kept as biologists, flagged)

| Person | Wikidata description | Confidence |
|---|---|---|
{ex_rows('mixed_career', 8)}

## The funnel

| Stage | Count |
|---|---|
| Raw scraped rows | {b['raw_rows']:,} |
| Unique Wikidata entities | {b['unique_entities']:,} |
| …with a usable birth year (day/month/year precision) | {sum(v for k, v in d['birth_precision'].items() if k in ('day', 'month', 'year')):,} |
| Verified + likely biologists | {va['classifier']['category_counts'].get('verified_biologist', 0) + va['classifier']['category_counts'].get('likely_biologist', 0):,} |
| …plus mixed careers and unverified (all except the lower-bound non-biologists) | {va['seed_people'] - h['not_biologists']:,} |

## Date problems

* **Duplicates:** {b['duplicate_rows']} extra rows, because the scraper emitted every
  birth × death combination ({b['entities_with_2plus_birth_dates']} people with 2+ birth
  dates, {b['entities_with_2plus_death_dates']} with 2+ death dates).
* **"1 January" is not a birthday:** January births are {b['january_vs_mean_other_month_ratio']}×
  the average month. Wikidata's own precision codes for those people:
  {', '.join(f"{k} {v}" for k, v in d['phase1_jan1_births_true_wikidata_precision'].items())}.
* **Century precision masquerading as a year:** "1 January 2000" was the most common birth
  date in the raw file. {d['phase1_century_suspect_births_true_wikidata_precision'].get('century', 0)}
  of the {a['birth_century_precision_suspect']} suspects Phase 1 flagged are confirmed century-precision
  values in Wikidata; {d['birth_precision'].get('century', 0)} seed births are century-precision in total.
* **Scraper column shift:** for {d['scraper_column_shift_death_in_birth_column']} people with a
  death date but no birth date, the scraper wrote the death date into the birth column
  (e.g. "born 2025-07-19").
* **Conflicts after enrichment:** resolved by Wikidata preferred rank —
  {d['birth_conflict'].get('resolved_by_rank', 0)} births, {d['death_conflict'].get('resolved_by_rank', 0)} deaths;
  genuinely conflicting — {d['birth_conflict'].get('hard', 0)} births, {d['death_conflict'].get('hard', 0)} deaths
  (see `reports/date_conflicts.csv`).
* {d['julian_calendar_births']} births are recorded in the Julian calendar.

## Graph anomalies

* **Mentor younger than mentee:** {va['mentorship_temporal_anomalies']['edges']} advisor/teacher edges where
  the mentor was born ≥5 years after the student — usually a reversed doctoral-advisor
  statement (`reports/mentorship_temporal_anomalies.csv`).
* **Possible duplicate entities:** {va['entity_resolution']['possible_duplicate_pairs']} pairs of QIDs with the
  same normalised name and birth year (`reports/possible_duplicates.csv`).
* **Redirected QIDs:** {en['seed']['redirected_qids']} seed QIDs had been merged into other items since the scrape.

## Coverage bias

Women are **{va['coverage_bias']['female_pct_seed']}%** of the seed list. Top citizenships:
{', '.join(f"{c['label']} ({c['people']})" for c in en['top_seed']['citizenship'][:6])}.
Field of work is known for only {en['coverage_seed']['field_of_work']['pct']}% of people and a
mentorship edge for {en['coverage_seed']['any_mentorship_edge']['pct']}%, so absence of an edge is not
evidence of absence.

## How the classifier works

Rule-based and fully explained per person (`classifier_evidence` column):

| Evidence | Points |
|---|---|
| Any biology occupation (P106 ⊑* biologist / naturalist / botanist / zoologist / geneticist / biochemist) | +0.30 |
| A *specific* biology occupation (not just "biologist") | +0.15 |
| Field of work (P101) within biology / life sciences (via subclass-of or part-of) | +0.15 |
| Wikidata description mentions a biology term | +0.25 |
| Wikipedia first sentence mentions a biology term | +0.10 |
| Other science occupation | +0.05 |
| Primary identity outside science (description non-science, or non-science occupations outnumber biology ones) | −0.25 (once) |
| Primary identity in another science (and no biology in description/lead) | −0.15 |

Categories:

* `fictional` / `non_human` — P31 is not human (fictional if P31 ⊑* fictional entity / character).
* `non_biologist` — identity outside science, and biology is not confirmed by the
  description or Wikipedia lead.
* `other_scientist` — identity in another science, no biology in description or lead.
* `mixed_career` — identity outside science, but biology evidence ≥ {va['classifier']['thresholds']['strong_bio_evidence']}
  *and* biology appears in the description or Wikipedia lead.
* `verified_biologist` (confidence ≥ {va['classifier']['thresholds']['verified']}), `likely_biologist`
  (≥ {va['classifier']['thresholds']['biologist']}), `unverified` (below that, no counter-evidence).

Occupation tags often record a degree rather than a career, so they can add evidence
but cannot by themselves override how a person is described.

Category counts: {', '.join(f"{k} {v:,}" for k, v in va['classifier']['category_counts'].items())}.
"""
    if gold:
        t, dv = gold["test"], gold["dev"]
        md += f"""
### Accuracy on hand-labelled samples

{gold['sampling']}

| Metric | Held-out test (n={t['n']}) | Dev / tuning (n={dv['n']}) |
|---|---|---|
| Accuracy, stratified sample | {t['accuracy']} | {dv['accuracy']} |
| Accuracy, weighted to category sizes | {t['population_weighted_accuracy']} | {dv['population_weighted_accuracy']} |
| Accuracy, unambiguous cases only | {t['unambiguous_only']['accuracy']} (n={t['unambiguous_only']['n']}) | {dv['unambiguous_only']['accuracy']} (n={dv['unambiguous_only']['n']}) |
| Precision, "not a biologist" | {t['precision_not_biologist']} | {dv['precision_not_biologist']} |
| Recall, "not a biologist" | {t['recall_not_biologist']} | {dv['recall_not_biologist']} |

Held-out errors: {'; '.join(t['errors']) if t['errors'] else 'none'}.

The samples are small, so these are rough estimates (a single error moves test accuracy
by {round(100 / t['n'], 1)} points).
"""
    md += """
## Files

* `reports/data_quality.json`, `reports/enrichment.json`, `reports/validation.json`
* `reports/anomalies.csv` — every flagged seed person with flags and classifier evidence
* `reports/date_conflicts.csv`, `reports/mentorship_temporal_anomalies.csv`,
  `reports/possible_duplicates.csv`
"""
    path.write_text(md)


def main() -> None:
    """CLI entry point."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--processed", type=Path, default=Path("data/processed"))
    ap.add_argument("--reports", type=Path, default=Path("reports"))
    ap.add_argument("--docs", type=Path, default=Path("docs"))
    ap.add_argument("--cache", type=Path, default=Path("data/raw/wikidata_cache"))
    ap.add_argument("--sparql", type=Path, default=Path("sparql"))
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run(args.processed, args.reports, args.docs, args.cache, args.sparql, args.offline)


if __name__ == "__main__":
    main()
