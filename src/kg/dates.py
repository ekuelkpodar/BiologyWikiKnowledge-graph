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

Precision = Literal["day", "year", "century", "unknown"]

PRECISION_RANK: dict[str, int] = {"day": 3, "year": 2, "century": 1, "unknown": 0}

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
        if self.precision == "century":
            return f"{_century_label(self.year)} (century precision?)"
        return f"c. {y}"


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
