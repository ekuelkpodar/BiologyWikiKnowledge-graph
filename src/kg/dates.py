"""Parsing of the human-readable Wikidata dates found in the scraped CSV.

The scraper rendered Wikidata time values as ``"25 April 1872"``. Wikidata stores
year-precision values as 1 January of that year, so a ``1 January`` date is far more
likely to mean "sometime in that year" than a real New Year's Day birthday (January
births are ~4x any other month in this dataset). We therefore downgrade ``1 January``
to *year* precision unless enrichment later supplies an explicit day-precision value.

Wikidata also stores *century*-precision values on 1 January, using either the
``x00`` or ``x01`` year depending on the editor (e.g. "20th century" -> 2000 or 1901).
In this dataset ``1 January 2000`` is the single most common birth date (61 rows), so a
1 January date in a year ending in 00/01 is marked ``century`` (suspected) and excluded
from lifespan maths until Phase 2 retrieves Wikidata's real precision code.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

Precision = Literal["day", "month", "year", "decade", "century", "millennium", "unknown"]

PRECISION_RANK: dict[str, int] = {
    "day": 6,
    "month": 5,
    "year": 4,
    "decade": 3,
    "century": 2,
    "millennium": 1,
    "unknown": 0,
}

# Wikibase timePrecision codes -> our labels (codes < 6 are coarser than millennium).
WIKIDATA_PRECISION: dict[int, Precision] = {
    11: "day",
    10: "month",
    9: "year",
    8: "decade",
    7: "century",
    6: "millennium",
}

# Precisions fine enough to use a date as a point estimate (lifespans, survival, age).
USABLE_PRECISIONS: frozenset[str] = frozenset({"day", "month", "year"})

MONTHS: dict[str, int] = {
    m: i
    for i, m in enumerate(
        [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ],
        start=1,
    )
}

# "25 April 1872", "1 January 0775", "3 May 44 BCE", "3 May -44"
_DATE_RE = re.compile(
    r"^\s*(?:(?P<day>\d{1,2})\s+)?(?:(?P<month>[A-Z][a-z]+)\s+)?"
    r"(?P<sign>-)?(?P<year>\d{1,4})(?:\s*(?P<era>BCE|BC|CE|AD))?\s*$"
)


class ParsedDate(BaseModel):
    """A date parsed from the scraped CSV, with an explicit precision."""

    model_config = ConfigDict(frozen=True)

    raw: str
    year: int | None = None
    month: int | None = None
    day: int | None = None
    precision: Precision = "unknown"
    is_bce: bool = False
    jan1_downgraded: bool = False
    zero_padded_year: bool = False
    source: Literal["scrape", "wikidata"] = "scrape"
    rank: Literal["preferred", "normal", "deprecated"] | None = None
    calendar: Literal["gregorian", "julian"] | None = None

    @property
    def sort_key(self) -> tuple[int, int, int]:
        """Chronological sort key (unknown parts sort first)."""
        return (self.year or 0, self.month or 0, self.day or 0)

    def display(self) -> str:
        """Human label, e.g. ``1872-04-25`` or ``c. 1885``."""
        if self.year is None:
            return "unknown"
        y = f"{abs(self.year)} BCE" if self.is_bce else str(self.year)
        if self.precision == "day":
            return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"
        if self.precision == "month":
            return f"{self.year:04d}-{self.month:02d}"
        if self.precision == "decade":
            return f"{abs(self.year) // 10 * 10}s" + (" BCE" if self.is_bce else "")
        if self.precision == "century":
            suspect = " (century precision?)" if self.source == "scrape" else ""
            return f"{_century_label(self.year)}{suspect}"
        if self.precision == "millennium":
            m = (abs(self.year) - 1) // 1000 + 1
            return f"millennium {m}" + (" BCE" if self.is_bce else "")
        return f"c. {y}"

    @property
    def usable_year(self) -> int | None:
        """Year if precise enough for point estimates (day/month/year), else ``None``."""
        return self.year if self.precision in USABLE_PRECISIONS else None


def _century_label(year: int) -> str:
    """Return e.g. ``"20th c."`` for 1901 or 2000 (both Wikidata encodings)."""
    c = (abs(year) - 1) // 100 + 1 if abs(year) % 100 == 1 else abs(year) // 100
    suffix = "th" if 10 <= c % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(c % 10, "th")
    return f"{c}{suffix} c." + (" BCE" if year < 0 else "")


def parse_date(raw: str | None) -> ParsedDate | None:
    """Parse a scraped date string.

    Returns ``None`` for empty input and a ``precision="unknown"`` date for input
    that does not match the expected format (so nothing is silently discarded).
    Years are astronomical-style signed ints: BCE years are negative (1 BCE = 0 is
    *not* applied; we keep the historian's convention ``-44`` for 44 BCE).
    """
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    m = _DATE_RE.match(s)
    if not m:
        return ParsedDate(raw=s)

    year_str = m.group("year")
    year = int(year_str)
    is_bce = bool(m.group("sign")) or m.group("era") in {"BCE", "BC"}
    if is_bce:
        year = -year
    zero_padded = len(year_str) > 1 and year_str.startswith("0")

    month_name = m.group("month")
    month = MONTHS.get(month_name) if month_name else None
    if month_name and month is None:  # unknown month word
        return ParsedDate(raw=s)
    day = int(m.group("day")) if m.group("day") else None

    if month is None or day is None:
        return ParsedDate(
            raw=s, year=year, precision="year", is_bce=is_bce, zero_padded_year=zero_padded
        )
    if month == 1 and day == 1:
        return ParsedDate(
            raw=s,
            year=year,
            precision="century" if abs(year) % 100 in (0, 1) else "year",
            is_bce=is_bce,
            jan1_downgraded=True,
            zero_padded_year=zero_padded,
        )
    return ParsedDate(
        raw=s,
        year=year,
        month=month,
        day=day,
        precision="day",
        is_bce=is_bce,
        zero_padded_year=zero_padded,
    )


def choose_canonical(candidates: list[ParsedDate]) -> tuple[ParsedDate | None, str]:
    """Pick a canonical date from conflicting candidates *before* enrichment.

    Returns ``(canonical, conflict_type)`` where ``conflict_type`` is one of:

    * ``"none"`` – zero or one distinct candidate;
    * ``"precision"`` – all candidates agree on the year and differ only because one
      is a year-precision (1 January) value; the day-precision one wins;
    * ``"hard"`` – candidates disagree on year, or on day within the same year. We
      pick the best-precision, earliest candidate deterministically; Phase 2 replaces
      this with Wikidata's rank/precision.
    """
    if not candidates:
        return None, "none"
    uniq = sorted(set(candidates), key=lambda d: d.raw)
    if len(uniq) == 1:
        return uniq[0], "none"
    best = sorted(uniq, key=lambda d: (-PRECISION_RANK[d.precision], d.sort_key))
    years = {d.year for d in uniq}
    day_level = {d.sort_key for d in uniq if d.precision == "day"}
    conflict = "precision" if len(years) == 1 and len(day_level) <= 1 else "hard"
    return best[0], conflict


_WD_TIME_RE = re.compile(r"^(?P<sign>[+-]?)(?P<y>\d{1,})-(?P<m>\d{2})-(?P<d>\d{2})T")
_RANKS = {"PreferredRank": "preferred", "NormalRank": "normal", "DeprecatedRank": "deprecated"}


def _str_or_none(v: object) -> str | None:
    """Return ``v`` if it is a non-empty string (pandas NaN / None -> ``None``)."""
    return v if isinstance(v, str) and v else None


def from_wikidata(
    time: object,
    precision_code: object,
    rank: object = None,
    calendar: object = None,
) -> ParsedDate | None:
    """Build a :class:`ParsedDate` from a WDQS ``wikibase:timeValue`` + precision.

    ``rank`` / ``calendar`` may be full IRIs (``http://wikiba.se/ontology#NormalRank``,
    ``…/Q1985727`` Gregorian, ``…/Q1985786`` Julian). Returns ``None`` for
    unknown-value / no-value statements (no ``time``).
    """
    time, rank, calendar = _str_or_none(time), _str_or_none(rank), _str_or_none(calendar)
    if time is None:
        return None
    m = _WD_TIME_RE.match(time)
    if not m:
        return ParsedDate(raw=time, source="wikidata")
    year = int(m.group("y")) * (-1 if m.group("sign") == "-" else 1)
    try:
        code = int(str(precision_code))
    except ValueError:
        code = -1
    prec: Precision = WIKIDATA_PRECISION.get(code, "unknown")
    month = int(m.group("m")) if prec in ("day", "month") else None
    day = int(m.group("d")) if prec == "day" else None
    rank_l = _RANKS.get(rank.rsplit("#", 1)[-1]) if rank else None
    cal = None
    if calendar:
        cal = "julian" if calendar.endswith("Q1985786") else "gregorian"
    return ParsedDate(
        raw=time,
        year=year,
        month=month,
        day=day,
        precision=prec,
        is_bce=year < 0,
        source="wikidata",
        rank=rank_l,  # type: ignore[arg-type]
        calendar=cal,  # type: ignore[arg-type]
    )


def resolve_wikidata(statements: list[ParsedDate]) -> tuple[ParsedDate | None, str]:
    """Resolve multiple Wikidata date statements to one canonical value.

    Rules, in order: drop deprecated rank; if any statement is *preferred*, choose among
    those only (``"resolved_by_rank"`` when that eliminates rivals); then best precision;
    then earliest. Returned conflict type is ``none`` / ``resolved_by_rank`` /
    ``precision`` (values agree at the coarsest precision) / ``hard``.
    """
    live = [s for s in statements if s.rank != "deprecated" and s.year is not None]
    if not live:
        return None, "none"
    distinct = {(s.year, s.month, s.day, s.precision) for s in live}
    preferred = [s for s in live if s.rank == "preferred"]
    pool = preferred or live
    best = sorted(pool, key=lambda d: (-PRECISION_RANK[d.precision], d.sort_key))[0]
    if len(distinct) == 1:
        return best, "none"
    if preferred and len({(s.year, s.month, s.day) for s in preferred}) == 1:
        return best, "resolved_by_rank"
    return best, ("precision" if _agree_at_coarsest(live) else "hard")


def _agree_at_coarsest(dates: list[ParsedDate]) -> bool:
    """Return True if all dates coincide when truncated to the coarsest precision present."""
    coarsest = min(PRECISION_RANK[d.precision] for d in dates)

    def trunc(d: ParsedDate) -> tuple[int | None, ...]:
        y = d.year or 0
        if coarsest >= PRECISION_RANK["day"]:
            return (y, d.month, d.day)
        if coarsest >= PRECISION_RANK["month"]:
            return (y, d.month)
        if coarsest >= PRECISION_RANK["year"]:
            return (y,)
        if coarsest >= PRECISION_RANK["decade"]:
            return (y // 10,)
        if coarsest >= PRECISION_RANK["century"]:
            return ((y - 1) // 100,)
        return ((y - 1) // 1000,)

    return len({trunc(d) for d in dates}) == 1
