"""ESMA weekly Commitment of Traders (CoT) reports for commodity derivatives (MiFID II Art. 58).

Trading venues send ESMA one weekly report per contract, giving the aggregate long and short positions held by
each ITS 4 category of person. ESMA publishes them in its CODER register:
    https://registers.esma.europa.eu/publication/searchRegister?core=esma_registers_coder58
The search page sits on an open Solr index, which we query directly (no key, no captcha):
    GET https://registers.esma.europa.eu/solr/esma_registers_coder58/select?q=...&wt=json

One Solr document = one weekly report for one contract and one report type:
    wp_refdt   week the report refers to (the Friday)     wp_pubdt  when the venue published it
    tv_mic     venue MIC (NDEX = ICE Endex, XPSF = EEX)   wp_vpcode venue product code (TFM = ICE Endex TTF)
    wp_rptype  COMB = futures and options combined, FUTR = futures only (only since 3 Sep 2026, when the
               amended MiFID II made a second, options-free report compulsory for venues that list options)
    wp_sts     NEWT new, AMND amended (replaces the earlier version), CANC cancelled
    wp_munit   unit of the position figures (MWHO / MWh, LOTS, or OTHER)
    wp_{cat}_{lo|sh}  one array per category and side:
        [0..2]  positions: risk-reducing, other, total
        [3..5]  change since the last report: risk-reducing, other, total
        [6..8]  percentage of open interest: risk-reducing, other, total
        [9]     number of persons holding a position in the category (on the long array only; "." = not published)
    categories: ifi investment firms or credit institutions, ifu investment funds, oth other financial
                institutions, com commercial undertakings, ope operators with EU ETS compliance obligations

We store one row per (week, product, report type, category, side).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Iterator

import pandas as pd

from ..http import make_session
from ..registry import DatasetSpec

log = logging.getLogger(__name__)

SOLR_URL = "https://registers.esma.europa.eu/solr/esma_registers_coder58/select"
PAGE = 500

CATEGORIES = {
    "ifi": "Investment firms & credit institutions",
    "ifu": "Investment funds",
    "oth": "Other financial institutions",
    "com": "Commercial undertakings",
    "ope": "Operators with ETS compliance obligations",
}
SIDES = {"lo": "long", "sh": "short"}
FIELDS = ["id", "tv_mic", "tv_name", "wp_refdt", "wp_pubdt", "wp_cednm", "wp_vpcode", "wp_sts", "wp_munit",
          "wp_rptype", "wp_pos_name"] + [f"wp_{c}_{s}" for c in CATEGORIES for s in SIDES]


def _num(v):
    if v is None:
        return None
    s = str(v).strip()
    if s in ("", "."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _solr_time(t: datetime) -> str:
    ts = pd.Timestamp(t)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def product_query(products: dict) -> str:
    """{'NDEX:TFM': {...}} -> ((tv_mic:NDEX AND wp_vpcode:TFM) OR ...)"""
    parts = []
    for pid in products:
        mic, code = pid.split(":", 1)
        parts.append(f'(tv_mic:"{mic}" AND wp_vpcode:"{code}")')
    return "(" + " OR ".join(parts) + ")"


def parse_docs(docs: list[dict], products: dict) -> pd.DataFrame:
    rows = []
    for d in docs:
        pid = f"{d.get('tv_mic')}:{d.get('wp_vpcode')}"
        if pid not in products:
            continue
        names = d.get("wp_pos_name") or []
        if names and not str(names[0]).lower().startswith("number of positions"):
            log.warning("ESMA CoT %s %s: unexpected array layout %s; skipped", pid, d.get("wp_refdt"), names[:3])
            continue
        base = {"refDate": d.get("wp_refdt"), "published": d.get("wp_pubdt"), "product": pid,
                "venue": d.get("tv_mic"), "venueName": d.get("tv_name"), "contract": d.get("wp_cednm"),
                "reportType": d.get("wp_rptype"), "status": d.get("wp_sts"), "unit": d.get("wp_munit")}
        persons_by_cat = {}
        for c in CATEGORIES:
            lo = d.get(f"wp_{c}_lo") or []
            persons_by_cat[c] = _num(lo[9]) if len(lo) > 9 else None
        for c in CATEGORIES:
            for s, side in SIDES.items():
                a = list(d.get(f"wp_{c}_{s}") or [])
                if not a:
                    continue
                a += [None] * (9 - len(a))
                rows.append({**base, "category": c, "side": side,
                             "risk_reducing": _num(a[0]), "other": _num(a[1]), "total": _num(a[2]),
                             "change": _num(a[5]), "pct_oi": _num(a[8]), "persons": persons_by_cat[c]})
    return pd.DataFrame(rows)


class EsmaClient:
    def __init__(self, session=None, timeout: float = 60):
        self.session = session or make_session()
        self.timeout = timeout

    def query(self, q: str, rows: int = PAGE, start: int = 0) -> dict:
        params = {"q": q, "rows": rows, "start": start, "wt": "json", "sort": "id asc", "fl": ",".join(FIELDS)}
        r = self.session.get(SOLR_URL, params=params, timeout=self.timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"ESMA register {r.status_code}: {r.text[:200]}")
        body = r.json()
        if "response" not in body:
            raise RuntimeError(f"ESMA register: unexpected answer {str(body)[:200]}")
        return body["response"]

    def _paged(self, spec: DatasetSpec, q: str, what: str) -> Iterator[pd.DataFrame]:
        products: dict = spec.options["products"]
        offset, total = 0, None
        while total is None or offset < total:
            resp = self.query(q, start=offset)
            total = int(resp.get("numFound", 0))
            docs = resp.get("docs") or []
            if not docs:
                break
            offset += len(docs)
            df = parse_docs(docs, products)
            log.info("%s %s: %d reports -> %d rows (%d/%d)", spec.name, what, len(docs), len(df), offset, total)
            if not df.empty:
                yield df

    def fetch(self, spec: DatasetSpec, start: datetime, end: datetime) -> Iterator[pd.DataFrame]:
        products: dict = spec.options["products"]
        pq = product_query(products)
        yield from self._paged(spec, f"{pq} AND wp_refdt:[{_solr_time(start)} TO {_solr_time(end)}}}",
                               f"weeks {start.date()}..{end.date()}")
        # Venues publish late reports and amendments for weeks far in the past (e.g. ICE Endex's 16 Oct 2026 report,
        # first published on 15 Dec). When this fetch reaches the present (every update, and a backfill's last chunk),
        # also take everything *published* recently that refers to a week before this window.
        now = pd.Timestamp.now(tz="UTC")
        days = int(spec.options.get("recent_publications_days", 21))
        if days > 0 and pd.Timestamp(_solr_time(end)) >= now - pd.Timedelta(days=2):
            since = now - pd.Timedelta(days=days)
            yield from self._paged(spec, f"{pq} AND wp_pubdt:[{_solr_time(since)} TO *] AND wp_refdt:[* TO {_solr_time(start)}}}",
                                   f"published since {since.date()} for weeks before {pd.Timestamp(start).date()}")
