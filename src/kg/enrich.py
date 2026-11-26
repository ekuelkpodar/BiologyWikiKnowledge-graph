"""Phase 2 — enrich the cleaned people with Wikidata facts and Wikipedia intros.

Input : ``data/interim/people_clean.parquet``
Output (``data/processed/``):
  persons.parquet            seed + one-hop mentors/students/influences (``in_seed``)
  claims.parquet             truthy claims, long format (subject, prop, value)
  qualified.parquet          P69/P108/P166 statements with start/end/point-in-time
  date_statements.parquet    every P569/P570 statement with precision + rank
  mentorship_edges.parquet   normalised mentor -> mentee / influencer -> influenced edges
  entities.parquet           places, institutions, fields, awards, countries, works …
  wikipedia_intros.parquet   English Wikipedia lead paragraph per seed person
``reports/enrichment.json`` — coverage of every property and date-resolution outcomes.

Run: ``python -m kg.enrich`` (``--offline`` to require the cache).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pandas as pd

from kg import SOURCE_DATASET
from kg.clean import _json_safe, life_facts
from kg.dates import ParsedDate, from_wikidata, resolve_wikidata
from kg.wikiclient import CachedClient, WikidataSparql, fetch_intros

log = logging.getLogger(__name__)

QID = re.compile(r"^Q[1-9]\d*$")
MENTOR_PROPS = {"P184", "P185", "P1066", "P802", "P737"}
HUMAN = "Q5"

# (subject, prop, value) -> (source, target, relation). Source = mentor / influencer.
MENTOR_DIRECTION: dict[str, tuple[str, str]] = {
    "P184": ("value", "advised"),  # S doctoral advisor V  => V advised S
    "P185": ("subject", "advised"),  # S doctoral student V  => S advised V
    "P1066": ("value", "taught"),  # S student of V        => V taught S
    "P802": ("subject", "taught"),  # S student V           => S taught V
    "P737": ("value", "influenced"),  # S influenced by V     => V influenced S
}

PROP_LABELS = {
    "P31": "instance_of",
    "P21": "sex_or_gender",
    "P27": "citizenship",
    "P106": "occupation",
    "P101": "field_of_work",
    "P19": "place_of_birth",
    "P20": "place_of_death",
    "P69": "educated_at",
    "P108": "employer",
    "P166": "award_received",
    "P184": "doctoral_advisor",
    "P185": "doctoral_student",
    "P1066": "student_of",
    "P802": "student",
    "P737": "influenced_by",
    "P800": "notable_work",
}

_COORD = re.compile(r"Point\(([-\d.eE]+) ([-\d.eE]+)\)")


def _prop(v: str) -> str:
    """``http://www.wikidata.org/prop/direct/P31`` or ``P31`` -> ``P31``."""
    return v.rsplit("/", 1)[-1]


def _year_from_time(v: object) -> int | None:
    if not isinstance(v, str) or not v:
        return None
    m = re.match(r"^([+-]?)(\d+)-", v)
    if not m:
        return None
    return int(m.group(2)) * (-1 if m.group(1) == "-" else 1)


# --------------------------------------------------------------------------- fetch


class Enricher:
    """Orchestrates the batched Wikidata + Wikipedia pulls."""

    def __init__(self, wd: WikidataSparql, client: CachedClient, batch_size: int = 200):
        self.wd = wd
        self.client = client
        self.bs = batch_size

    def person_meta(self, qids: list[str]) -> pd.DataFrame:
        """Labels, description, sitelinks, enwiki URL and redirect target per item."""
        rows = self.wd.run_batched("person_meta", qids, self.bs)
        df = pd.DataFrame(
            rows,
            columns=["item", "target", "label", "labelMul", "description", "sitelinks", "enwiki"],
        )
        df["sitelinks"] = pd.to_numeric(df["sitelinks"], errors="coerce")
        # One row per item: prefer rows that carry a label / sitelink.
        df = df.sort_values(["item", "label", "enwiki"], na_position="last")
        df = df.groupby("item", as_index=False).first()
        # Redirected items have no labels of their own: take metadata from the target.
        targets = sorted(set(df["target"].dropna()) - set(qids))
        if targets:
            t = self.person_meta(targets).drop(columns=["target"]).set_index("item")
            red = df["target"].notna()
            for col in ["label", "labelMul", "description", "sitelinks", "enwiki"]:
                df.loc[red, col] = df.loc[red, "target"].map(t[col])
        return df

    def claims(self, qids: list[str]) -> pd.DataFrame:
        """Truthy simple claims (P31, P21, P27, P106, P101, P19, P20, mentorship, P800)."""
        rows = self.wd.run_batched("claims", qids, self.bs)
        df = pd.DataFrame(rows, columns=["item", "prop", "value"])
        df["prop"] = df["prop"].map(_prop)
        return df.rename(columns={"item": "subject"}).drop_duplicates()

    def reverse_mentorship(self, qids: list[str]) -> pd.DataFrame:
        """Mentorship claims made *by other items* that point at the batch items."""
        rows = self.wd.run_batched("reverse_mentorship", qids, self.bs)
        df = pd.DataFrame(rows, columns=["other", "prop", "item"])
        df["prop"] = df["prop"].map(_prop)
        return df.rename(columns={"other": "subject", "item": "value"}).drop_duplicates()

    def qualified(self, qids: list[str]) -> pd.DataFrame:
        """P69/P108/P166 statements with start, end and point-in-time years."""
        rows = self.wd.run_batched("qualified_statements", qids, self.bs)
        cols = ["item", "prop", "value", "start", "end", "pointInTime", "rank"]
        df = pd.DataFrame(rows, columns=cols)
        df["prop"] = df["prop"].map(_prop)
        df["rank"] = df["rank"].str.rsplit("#", n=1).str[-1]
        for c, n in (("start", "start_year"), ("end", "end_year"), ("pointInTime", "year")):
            df[n] = df[c].map(_year_from_time).astype("Int64")
        df = df.rename(columns={"item": "subject"})
        return df[["subject", "prop", "value", "start_year", "end_year", "year", "rank"]]

    def dates(self, qids: list[str]) -> pd.DataFrame:
        """All P569/P570 statements with time, precision, rank and calendar."""
        rows = self.wd.run_batched("dates", qids, self.bs)
        df = pd.DataFrame(rows, columns=["item", "prop", "time", "precision", "rank", "calendar"])
        df["prop"] = df["prop"].map(_prop)
        return df.rename(columns={"item": "qid"}).drop_duplicates()

    def entities(self, qids: list[str]) -> pd.DataFrame:
        """One row per referenced entity: label, description, types, countries, coords."""
        rows = self.wd.run_batched("entities", qids, self.bs)
        cols = ["item", "label", "labelMul", "description", "type", "country", "coord"]
        raw = pd.DataFrame(rows, columns=cols)
        recs = []
        for q, g in raw.groupby("item", sort=True):
            coord = next((c for c in g["coord"].dropna()), None)
            lon = lat = None
            if coord and (m := _COORD.search(coord)):
                lon, lat = float(m.group(1)), float(m.group(2))
            recs.append(
                {
                    "qid": q,
                    "label": next(iter(g["label"].dropna()), None)
                    or next(iter(g["labelMul"].dropna()), None),
                    "description": next(iter(g["description"].dropna()), None),
                    "types": sorted(set(g["type"].dropna())),
                    "countries": sorted(set(g["country"].dropna())),
                    "lat": lat,
                    "lon": lon,
                }
            )
        return pd.DataFrame(recs)


# --------------------------------------------------------------------------- transform


def mentorship_edges(claims: pd.DataFrame, nodes: set[str]) -> pd.DataFrame:
    """Normalise P184/P185/P1066/P802/P737 into directed mentor->mentee edges.

    Both directions asserted in Wikidata (A doctoral-student B *and* B doctoral-advisor
    A) collapse to one edge; ``evidence`` records which statements support it. Edges
    with an endpoint outside ``nodes`` (beyond one hop) are dropped.
    """
    m = claims[claims["prop"].isin(MENTOR_PROPS) & claims["value"].str.match(QID.pattern)]
    acc: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for s, p, v in m[["subject", "prop", "value"]].itertuples(index=False):
        who, rel = MENTOR_DIRECTION[p]
        src, dst = (v, s) if who == "value" else (s, v)
        if src == dst or src not in nodes or dst not in nodes:
            continue
        acc[(src, dst, rel)].add(f"{s}:{p}")
    return pd.DataFrame(
        [
            {"source": a, "target": b, "relation": r, "evidence": sorted(e)}
            for (a, b, r), e in sorted(acc.items())
        ],
        columns=["source", "target", "relation", "evidence"],
    )


def resolve_person_dates(
    dates: pd.DataFrame,
) -> dict[str, dict[str, tuple[ParsedDate | None, str, list[ParsedDate]]]]:
    """Per QID and prop (P569/P570): ``(canonical, conflict_type, all statements)``."""
    out: dict[str, dict[str, tuple[ParsedDate | None, str, list[ParsedDate]]]] = defaultdict(dict)
    for (qid, prop), g in dates.groupby(["qid", "prop"]):
        stmts = [
            d
            for d in (
                from_wikidata(t, p, r, c)
                for t, p, r, c in g[["time", "precision", "rank", "calendar"]].itertuples(
                    index=False
                )
            )
            if d is not None
        ]
        best, conflict = resolve_wikidata(stmts)
        out[str(qid)][str(prop)] = (best, conflict, stmts)
    return out


def _date_cols(prefix: str, d: ParsedDate | None) -> dict[str, Any]:
    return {
        f"{prefix}_year_as_given": d.year if d else None,
        f"{prefix}_month": d.month if d else None,
        f"{prefix}_day": d.day if d else None,
        f"{prefix}_precision": d.precision if d else "unknown",
        f"{prefix}_display": d.display() if d else None,
        f"{prefix}_rank": d.rank if d else None,
        f"{prefix}_calendar": d.calendar if d else None,
    }


def _int_or_none(v: object) -> int | None:
    """Coerce a pandas scalar to ``int``; NaN/None -> ``None``."""
    try:
        f = float(str(v))
    except ValueError:
        return None
    return None if f != f else int(f)


def _title_from_url(url: str | None) -> str | None:
    if not url:
        return None
    return urllib.parse.unquote(url.rsplit("/wiki/", 1)[-1]).replace("_", " ")


def build_persons(
    clean: pd.DataFrame,
    seed_meta: pd.DataFrame,
    hop_meta: pd.DataFrame,
    claims: pd.DataFrame,
    resolved: dict[str, dict[str, tuple[ParsedDate | None, str, list[ParsedDate]]]],
    canon: dict[str, str],
) -> pd.DataFrame:
    """Assemble one row per person (seed + one-hop) with resolved dates and key facts."""
    multi = (
        claims[claims["prop"].isin(["P31", "P21", "P27", "P106", "P101"])]
        .groupby(["subject", "prop"])["value"]
        .agg(lambda s: sorted(set(s)))
        .unstack()
    )
    clean_by_seed = clean.set_index("qid")
    seed_for = {c: s for s, c in canon.items()}  # canonical -> original seed qid
    meta = pd.concat([seed_meta.assign(in_seed=True), hop_meta.assign(in_seed=False)])
    meta["qid"] = meta["target"].astype(object).where(meta["target"].notna(), meta["item"])
    meta = meta.drop_duplicates("qid")

    recs = []
    for r in meta.itertuples(index=False):
        q = str(r.qid)
        seed_q = seed_for.get(q) if r.in_seed else None
        c = clean_by_seed.loc[seed_q] if seed_q in clean_by_seed.index else None
        res = resolved.get(q, {})
        birth, bconf, bstmts = res.get("P569", (None, "none", []))
        death, dconf, dstmts = res.get("P570", (None, "none", []))
        resolution = "wikidata_rank_precision" if (bstmts or dstmts) else "wikidata_no_value"
        life = life_facts(birth, death)
        flags = list(life.flags)
        if bconf != "none":
            flags.append(f"birth_conflict_{bconf}")
        if dconf != "none":
            flags.append(f"death_conflict_{dconf}")
        if isinstance(r.target, str) and r.target != r.item:
            flags.append("qid_redirected")
        row = multi.loc[str(q)] if q in multi.index else None

        def lst(p: str, row: Any = row) -> list[str]:
            v = row[p] if row is not None and p in row.index else None
            return v if isinstance(v, list) else []

        enwiki = r.enwiki if isinstance(r.enwiki, str) else None
        recs.append(
            {
                "qid": q,
                "node_id": f"wd:{q}",
                "seed_qid": seed_q,
                "in_seed": bool(r.in_seed),
                "label": (r.label if isinstance(r.label, str) else None)
                or (r.labelMul if isinstance(r.labelMul, str) else None)
                or (c["label"] if c is not None and isinstance(c["label"], str) else None),
                "description": r.description if isinstance(r.description, str) else None,
                "sitelinks": _int_or_none(r.sitelinks),
                "enwiki_url": enwiki,
                "enwiki_title": _title_from_url(enwiki),
                "instance_of": lst("P31"),
                "is_human": HUMAN in lst("P31"),
                "sex_or_gender": lst("P21"),
                "citizenship": lst("P27"),
                "occupation": lst("P106"),
                "field_of_work": lst("P101"),
                **_date_cols("birth", birth),
                **_date_cols("death", death),
                "birth_year": life.birth_year,
                "death_year": life.death_year,
                "lifespan_years": life.lifespan,
                "vital_status": life.vital,
                "birth_conflict": bconf,
                "death_conflict": dconf,
                "n_birth_statements": len(bstmts),
                "n_death_statements": len(dstmts),
                "date_resolution": resolution,
                "phase1_birth_display": c["birth_display"] if c is not None else None,
                "phase1_death_display": c["death_display"] if c is not None else None,
                "phase1_flags": list(c["flags"]) if c is not None else [],
                "flags": flags,
                "source_dataset": SOURCE_DATASET,
            }
        )
    return pd.DataFrame(recs)


# --------------------------------------------------------------------------- report


def build_report(
    persons: pd.DataFrame,
    clean: pd.DataFrame,
    claims: pd.DataFrame,
    qualified: pd.DataFrame,
    edges: pd.DataFrame,
    entities: pd.DataFrame,
    intros: pd.DataFrame,
    redirects: dict[str, str],
    stats: dict[str, int],
) -> dict[str, Any]:
    """Coverage and date-resolution report. Every number is computed from the outputs."""
    seed = persons[persons["in_seed"]]
    seed_q = set(seed["qid"])
    n = len(seed)

    def cov(prop: str, table: pd.DataFrame) -> dict[str, Any]:
        k = table.loc[(table["prop"] == prop) & table["subject"].isin(seed_q), "subject"].nunique()
        return {"people": int(k), "pct": round(100 * k / n, 1)}

    coverage = {PROP_LABELS[p]: cov(p, claims) for p in ["P31", "P21", "P27", "P106", "P101"]}
    coverage |= {PROP_LABELS[p]: cov(p, claims) for p in ["P19", "P20", "P800"]}
    coverage |= {PROP_LABELS[p]: cov(p, qualified) for p in ["P69", "P108", "P166"]}
    in_mentor = set(edges["source"]) | set(edges["target"])
    k = len(seed_q & in_mentor)
    coverage["any_mentorship_edge"] = {"people": k, "pct": round(100 * k / n, 1)}
    for col in ("enwiki_url",):
        k = int(seed[col].notna().sum())
        coverage[col] = {"people": k, "pct": round(100 * k / n, 1)}
    k = int(intros["qid"].isin(seed_q).sum())
    coverage["wikipedia_intro"] = {"people": k, "pct": round(100 * k / n, 1)}

    # --- date resolution vs. Phase 1 heuristics
    ph1 = clean.set_index("qid")
    s = seed.set_index("seed_qid")
    jan1 = ph1.index[ph1["flags"].map(lambda f: "birth_jan1_year_precision" in f)]
    cent = ph1.index[ph1["flags"].map(lambda f: "birth_century_precision_suspect" in f)]
    ph1_conf = ph1.index[(ph1["birth_conflict"] != "none") | (ph1["death_conflict"] != "none")]

    def prec_counts(idx: pd.Index, col: str = "birth_precision") -> dict[str, int]:
        return {k: int(v) for k, v in s.loc[s.index.intersection(idx), col].value_counts().items()}

    changed_birth = int(
        (
            s.loc[s.index.intersection(ph1_conf), "birth_display"].fillna("")
            != ph1.loc[s.index.intersection(ph1_conf), "birth_display"].fillna("")
        ).sum()
    )
    labels = entities.set_index("qid")["label"].to_dict()

    def top(series: pd.Series, k: int = 15) -> list[dict[str, Any]]:
        vc = series.value_counts().head(k)
        return [{"qid": q, "label": labels.get(q), "people": int(c)} for q, c in vc.items()]

    seed_claims = claims[claims["subject"].isin(seed_q)]
    seed_qual = qualified[qualified["subject"].isin(seed_q)]
    flag_counts = Counter(f for fl in seed["flags"] for f in fl)

    return {
        "seed": {
            "people_in": int(len(clean)),
            "redirected_qids": len(redirects),
            "redirect_examples": dict(list(redirects.items())[:10]),
            "seed_after_redirect_merge": n,
            "not_found_in_wikidata": int((seed["label"].isna() & seed["sitelinks"].isna()).sum()),
        },
        "one_hop_expansion": {
            "people_added": int((~persons["in_seed"]).sum()),
            "humans_added": int((~persons["in_seed"] & persons["is_human"]).sum()),
            "note": "Mentors, students and influences of seed people that are not in the "
            "seed (in_seed=false). Their own mentors are NOT expanded (one hop only).",
        },
        "coverage_seed": coverage,
        "edges": {
            "claims_total": int(len(claims)),
            "claims_by_prop": {
                PROP_LABELS.get(str(p), str(p)): int(c)
                for p, c in claims["prop"].value_counts().items()
            },
            "qualified_by_prop": {
                PROP_LABELS.get(str(p), str(p)): int(c)
                for p, c in qualified["prop"].value_counts().items()
            },
            "employer_statements_with_start_or_end": int(
                qualified.loc[qualified["prop"] == "P108", ["start_year", "end_year"]]
                .notna()
                .any(axis=1)
                .sum()
            ),
            "award_statements_with_year": int(
                qualified.loc[qualified["prop"] == "P166", "year"].notna().sum()
            ),
            "mentorship_edges": {k: int(v) for k, v in edges["relation"].value_counts().items()},
            "mentorship_edges_seed_to_seed": int(
                (edges["source"].isin(seed_q) & edges["target"].isin(seed_q)).sum()
            ),
            "entities": int(len(entities)),
            "entities_with_coordinates": int(entities["lat"].notna().sum()),
        },
        "dates": {
            "birth_precision": {
                k: int(v) for k, v in seed["birth_precision"].value_counts().items()
            },
            "death_precision": {
                k: int(v) for k, v in seed["death_precision"].value_counts().items()
            },
            "birth_conflict": {k: int(v) for k, v in seed["birth_conflict"].value_counts().items()},
            "death_conflict": {k: int(v) for k, v in seed["death_conflict"].value_counts().items()},
            "phase1_jan1_births_true_wikidata_precision": prec_counts(jan1),
            "phase1_century_suspect_births_true_wikidata_precision": prec_counts(cent),
            "phase1_conflicts": int(len(ph1_conf)),
            "phase1_conflicts_birth_canonical_changed": changed_birth,
            "vital_status": {k: int(v) for k, v in seed["vital_status"].value_counts().items()},
            "birth_implausibly_recent": int(flag_counts["birth_implausibly_recent"]),
            "lifespan_lt_15": int(flag_counts["lifespan_implausibly_short"]),
            "lifespan_gt_115": int(flag_counts["lifespan_implausible"]),
            "julian_calendar_births": int((seed["birth_calendar"] == "julian").sum()),
            "scraper_column_shift_death_in_birth_column": int(
                (
                    (seed["birth_precision"] == "unknown")
                    & (seed["death_precision"] != "unknown")
                    & seed["phase1_death_display"].isna()
                    & (seed["phase1_birth_display"] == seed["death_display"])
                ).sum()
            ),
            "scraper_column_shift_note": "When Wikidata has a death date but no birth "
            "date, the scraper wrote the death date into the birth column. Detected by "
            "comparing with Wikidata; corrected in persons.parquet.",
        },
        "top_seed": {
            "instance_of": top(seed_claims.loc[seed_claims["prop"] == "P31", "value"], 10),
            "sex_or_gender": top(seed_claims.loc[seed_claims["prop"] == "P21", "value"], 10),
            "citizenship": top(seed_claims.loc[seed_claims["prop"] == "P27", "value"]),
            "occupation": top(seed_claims.loc[seed_claims["prop"] == "P106", "value"], 25),
            "field_of_work": top(seed_claims.loc[seed_claims["prop"] == "P101", "value"]),
            "employer": top(seed_qual.loc[seed_qual["prop"] == "P108", "value"]),
            "educated_at": top(seed_qual.loc[seed_qual["prop"] == "P69", "value"]),
            "award": top(seed_qual.loc[seed_qual["prop"] == "P166", "value"]),
        },
        "fame_sitelinks": {
            "median": float(seed["sitelinks"].median()),
            "p90": float(seed["sitelinks"].quantile(0.9)),
            "max": int(seed["sitelinks"].max()),
            "top10": seed.nlargest(10, "sitelinks")[["qid", "label", "sitelinks"]].to_dict(
                orient="records"
            ),
        },
        "http": stats,
    }


# --------------------------------------------------------------------------- run


def run(
    clean_path: Path,
    out_dir: Path,
    report_path: Path,
    cache_dir: Path,
    sparql_dir: Path,
    offline: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """Execute Phase 2 end to end."""
    clean = pd.read_parquet(clean_path)
    if limit:
        clean = clean.head(limit)
    wd_client = CachedClient(cache_dir, min_interval=1.0, offline=offline)
    wp_client = CachedClient(cache_dir, min_interval=0.5, offline=offline)
    wd = WikidataSparql(wd_client, sparql_dir)
    en = Enricher(wd, wd_client)

    # 1. seed metadata + redirects
    seed_meta = en.person_meta(list(clean["qid"]))
    redirects: dict[str, str] = {
        str(r.item): str(r.target)
        for r in seed_meta.itertuples()
        if isinstance(r.target, str) and r.target != r.item
    }
    canon = {q: redirects.get(q, q) for q in clean["qid"]}
    seed = sorted(set(canon.values()))
    log.info("seed: %d (redirects: %d)", len(seed), len(redirects))

    # 2. seed claims + incoming mentorship
    claims = en.claims(seed)
    rev = en.reverse_mentorship(seed)
    claims = pd.concat([claims, rev]).drop_duplicates()

    # 3. one-hop expansion via mentorship
    m = claims[claims["prop"].isin(MENTOR_PROPS)]
    neigh = set(m.loc[m["subject"].isin(seed), "value"]) | set(
        m.loc[m["value"].isin(seed), "subject"]
    )
    hop = sorted(q for q in neigh - set(seed) if QID.match(q))
    log.info("one-hop candidates: %d", len(hop))
    hop_meta = en.person_meta(hop)
    hop_claims = en.claims(hop)
    humans = set(
        hop_claims.loc[(hop_claims["prop"] == "P31") & (hop_claims["value"] == HUMAN), "subject"]
    )
    hop = sorted(set(hop) & humans)
    hop_meta = hop_meta[hop_meta["item"].isin(hop)]
    hop_claims = hop_claims[hop_claims["subject"].isin(hop)]
    claims = pd.concat([claims, hop_claims]).drop_duplicates().reset_index(drop=True)
    people = seed + hop

    # 4. qualified statements + dates for everyone
    qualified = en.qualified(people)
    dates = en.dates(people)

    # 5. referenced entities (two passes: second picks up countries of places/orgs)
    non_person_props = {"P21", "P27", "P106", "P101", "P19", "P20", "P800", "P31"}
    ref = set(claims.loc[claims["prop"].isin(non_person_props), "value"]) | set(qualified["value"])
    ref = {q for q in ref if QID.match(q)} - set(people)
    entities = en.entities(sorted(ref))
    more = {c for cs in entities["countries"] for c in cs} - set(entities["qid"])
    if more:
        entities = pd.concat([entities, en.entities(sorted(more))], ignore_index=True)

    # 6. Wikipedia intros (seed only)
    resolved = resolve_person_dates(dates)
    persons = build_persons(clean, seed_meta, hop_meta, claims, resolved, canon)
    titles = persons.loc[persons["in_seed"] & persons["enwiki_title"].notna(), "enwiki_title"]
    extracts = fetch_intros(wp_client, list(titles))
    t2q = dict(zip(titles, persons.loc[titles.index, "qid"], strict=True))
    intros = pd.DataFrame(
        [{"qid": t2q[t], "title": t, "intro": x} for t, x in extracts.items() if t in t2q],
        columns=["qid", "title", "intro"],
    )

    edges = mentorship_edges(claims, set(people))

    out_dir.mkdir(parents=True, exist_ok=True)
    persons.to_parquet(out_dir / "persons.parquet", index=False)
    claims.to_parquet(out_dir / "claims.parquet", index=False)
    qualified.to_parquet(out_dir / "qualified.parquet", index=False)
    dates.to_parquet(out_dir / "date_statements.parquet", index=False)
    edges.to_parquet(out_dir / "mentorship_edges.parquet", index=False)
    entities.to_parquet(out_dir / "entities.parquet", index=False)
    intros.to_parquet(out_dir / "wikipedia_intros.parquet", index=False)

    stats = {
        "wdqs_requests": wd_client.stats["requests"],
        "wdqs_cache_hits": wd_client.stats["cache_hits"],
        "wikipedia_requests": wp_client.stats["requests"],
        "wikipedia_cache_hits": wp_client.stats["cache_hits"],
        "retries": wd_client.stats["retries"] + wp_client.stats["retries"],
    }
    report = build_report(
        persons, clean, claims, qualified, edges, entities, intros, redirects, stats
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(_json_safe(report), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    log.info("persons=%d edges=%d entities=%d", len(persons), len(edges), len(entities))
    return report


def main() -> None:
    """CLI entry point."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--clean", type=Path, default=Path("data/interim/people_clean.parquet"))
    ap.add_argument("--out-dir", type=Path, default=Path("data/processed"))
    ap.add_argument("--report", type=Path, default=Path("reports/enrichment.json"))
    ap.add_argument("--cache", type=Path, default=Path("data/raw/wikidata_cache"))
    ap.add_argument("--sparql", type=Path, default=Path("sparql"))
    ap.add_argument("--offline", action="store_true", help="fail instead of hitting network")
    ap.add_argument("--limit", type=int, default=None, help="only first N people (smoke test)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run(args.clean, args.out_dir, args.report, args.cache, args.sparql, args.offline, args.limit)


if __name__ == "__main__":
    main()
