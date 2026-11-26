"""Polite, cached HTTP clients for the Wikidata Query Service and Wikipedia.

* Every response is cached on disk keyed by a hash of the request, so a rerun of the
  pipeline is fully offline and deterministic.
* Requests are serial with a minimum interval, retry with exponential backoff on
  429/5xx/timeouts, and honour ``Retry-After``.
* A batch that keeps failing (e.g. a WDQS 60 s timeout) is split in half recursively.
* The User-Agent follows the Wikimedia policy. Contact info is taken from the
  ``WIKIDATA_CONTACT`` env var and is *not* hard-coded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

WDQS_URL = "https://query.wikidata.org/sparql"
ENWIKI_API = "https://en.wikipedia.org/w/api.php"
ENTITY_PREFIX = "http://www.wikidata.org/entity/"


def user_agent() -> str:
    """Return a Wikimedia-policy User-Agent; contact comes from ``WIKIDATA_CONTACT``."""
    contact = os.environ.get("WIKIDATA_CONTACT", "").strip()
    who = f"; {contact}" if contact else ""
    return f"BioKG-research-pipeline/0.2 (non-commercial knowledge-graph research{who}) httpx"


class FetchError(RuntimeError):
    """Raised when a request still fails after all retries."""


class CachedClient:
    """Serial, rate-limited HTTP GET with on-disk JSON cache and retries."""

    def __init__(
        self,
        cache_dir: Path,
        min_interval: float = 1.0,
        max_retries: int = 6,
        timeout: float = 90.0,
        offline: bool = False,
    ) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.offline = offline
        self._last = 0.0
        self.stats = {"cache_hits": 0, "requests": 0, "retries": 0}
        self._http = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": user_agent()},
            follow_redirects=True,
        )

    def _cache_path(self, namespace: str, key: str) -> Path:
        h = hashlib.sha256(key.encode()).hexdigest()[:24]
        return self.cache_dir / namespace / f"{h}.json"

    def get_json(self, namespace: str, url: str, params: dict[str, str]) -> Any:
        """GET ``url`` with ``params`` and return parsed JSON, using the cache."""
        key = url + "?" + json.dumps(params, sort_keys=True)
        path = self._cache_path(namespace, key)
        if path.exists():
            self.stats["cache_hits"] += 1
            return json.loads(path.read_text())
        if self.offline:
            raise FetchError(f"offline mode and no cache for {namespace}:{key[:120]}")

        delay = 2.0
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.stats["requests"] += 1
            try:
                r = self._http.get(url, params=params)
                if r.status_code == 200:
                    data = r.json()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(data))
                    return data
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise FetchError(f"HTTP {r.status_code}: {r.text[:300]}")
                retry_after = r.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = max(delay, float(retry_after))
                log.warning(
                    "HTTP %s (attempt %d), backing off %.0fs", r.status_code, attempt, delay
                )
            except (httpx.TransportError, json.JSONDecodeError) as e:
                log.warning("%s (attempt %d), backing off %.0fs", type(e).__name__, attempt, delay)
            self.stats["retries"] += 1
            time.sleep(delay)
            delay = min(delay * 2, 120)
        raise FetchError(f"giving up after {self.max_retries} retries: {key[:200]}")


# --------------------------------------------------------------------------- WDQS


def _simplify(term: dict[str, str]) -> str:
    v = term["value"]
    if term.get("type") == "uri" and v.startswith(ENTITY_PREFIX):
        return v[len(ENTITY_PREFIX) :]
    return v


class WikidataSparql:
    """Run templated SPARQL over batches of QIDs against WDQS."""

    def __init__(self, client: CachedClient, sparql_dir: Path) -> None:
        self.client = client
        self.sparql_dir = sparql_dir

    def query(self, sparql: str) -> list[dict[str, str]]:
        """Run one query; return bindings with entity IRIs reduced to bare Q/P ids."""
        data = self.client.get_json("wdqs", WDQS_URL, {"query": sparql, "format": "json"})
        return [{k: _simplify(v) for k, v in b.items()} for b in data["results"]["bindings"]]

    def run_batched(
        self,
        template_name: str,
        qids: Iterable[str],
        batch_size: int = 200,
        extra: dict[str, str] | None = None,
    ) -> list[dict[str, str]]:
        """Fill ``{{ITEMS}}`` in ``sparql/<template_name>.rq`` batch by batch.

        ``extra`` maps other ``{{PLACEHOLDER}}`` names to literal SPARQL text.
        """
        template = (self.sparql_dir / f"{template_name}.rq").read_text()
        for k, v in (extra or {}).items():
            template = template.replace("{{" + k + "}}", v)
        ids = sorted(set(qids), key=lambda q: (len(q), q))
        out: list[dict[str, str]] = []
        n = (len(ids) + batch_size - 1) // batch_size
        for i in range(0, len(ids), batch_size):
            batch = ids[i : i + batch_size]
            log.info("%s batch %d/%d (%d ids)", template_name, i // batch_size + 1, n, len(batch))
            out.extend(self._run_split(template, batch))
        return out

    def _run_split(self, template: str, batch: Sequence[str]) -> list[dict[str, str]]:
        sparql = template.replace("{{ITEMS}}", " ".join(f"wd:{q}" for q in batch))
        try:
            return self.query(sparql)
        except FetchError:
            if len(batch) == 1:
                log.error("query failed for single item %s; skipping", batch[0])
                return []
            mid = len(batch) // 2
            log.warning("splitting failing batch of %d", len(batch))
            return self._run_split(template, batch[:mid]) + self._run_split(template, batch[mid:])


# --------------------------------------------------------------------------- Wikipedia


def fetch_intros(client: CachedClient, titles: Sequence[str]) -> dict[str, str]:
    """Return ``{title: plain-text lead section}`` for English Wikipedia titles.

    Uses the action API ``prop=extracts&exintro`` (20 titles per request — the API's
    limit for intro extracts), following redirects and normalisation back to the
    requested titles.
    """
    out: dict[str, str] = {}
    uniq = sorted(set(titles))
    for i in range(0, len(uniq), 20):
        batch = uniq[i : i + 20]
        if i % 400 == 0:
            log.info("wikipedia intros %d/%d", i, len(uniq))
        data = client.get_json(
            "enwiki",
            ENWIKI_API,
            {
                "action": "query",
                "prop": "extracts",
                "exintro": "1",
                "explaintext": "1",
                "exlimit": "20",
                "redirects": "1",
                "titles": "|".join(batch),
                "format": "json",
                "formatversion": "2",
            },
        )
        q = data.get("query", {})
        back: dict[str, str] = {}
        for step in ("normalized", "redirects"):
            for m in q.get(step, []):
                back[m["to"]] = back.get(m["from"], m["from"])
        for page in q.get("pages", []):
            if page.get("missing") or not page.get("extract"):
                continue
            title = back.get(page["title"], page["title"])
            out[title] = page["extract"].strip()
    return out
