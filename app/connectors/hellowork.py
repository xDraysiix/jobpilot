"""Offres HelloWork (ex-RegionsJob, ParisJob…) : pages publiques de recherche + fiche JSON-LD.

La candidature se fait ensuite par l'agent « sites » (navigateur connecté au compte HelloWork du candidat).
"""
from __future__ import annotations

import html as htmlmod
import json
import logging
import re
import time
from datetime import datetime
from typing import Iterable
from urllib.parse import urlencode

import httpx

from .base import Connector, RawOffer, find_email, is_full_remote

log = logging.getLogger(__name__)

BASE = "https://www.hellowork.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
DELAY = 0.8
MAX_PAGES = 4  # 30 offres par page

ITEM_RE = re.compile(r'href="/fr-fr/emplois/(\d+)\.html"\s+title="([^"]*)"', re.S)
TYPE_RE = re.compile(r'product_id&quot;:&quot;(\d+)&quot;,&quot;product_response_type&quot;:&quot;([^&]+)&quot;')
# HelloWork écrit désormais « ld&#x2B;json » (le + encodé) : on accepte les deux formes
LD_RE = re.compile(r'<script\b[^>]*\btype="application/ld(?:\+|&#x2B;|&#43;)json"[^>]*>(.*?)</script>', re.S | re.I)


def parse_search(text: str) -> list[tuple[str, str, str]]:
    """[(id, intitulé, type de candidature)] d'une page de résultats."""
    types = dict(TYPE_RE.findall(text))
    out, seen = [], set()
    for oid, title in ITEM_RE.findall(text):
        if oid in seen:
            continue
        seen.add(oid)
        title = htmlmod.unescape(title)
        titre = title.rsplit(" - ", 1)[0] if " - " in title else title
        out.append((oid, titre.strip(), types.get(oid, "")))
    return out


def find_jobposting(text: str) -> dict | None:
    """Bloc JSON-LD « JobPosting » d'une page d'offre (format standard utilisé par Google for Jobs)."""
    for block in LD_RE.findall(text):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for d in (data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []):
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                return d
    return None


def parse_offer(oid: str, text: str) -> RawOffer | None:
    job = find_jobposting(text)
    if not job:
        return None
    return jobposting_to_raw(job, "hellowork", oid, f"{BASE}/fr-fr/emplois/{oid}.html")


def jobposting_to_raw(job: dict, source: str, oid: str, url: str, trust_remote: bool = True) -> RawOffer:
    desc = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", job.get("description") or "")
    desc = htmlmod.unescape(re.sub(r"<[^>]+>", " ", htmlmod.unescape(desc)))
    desc = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", desc)).strip()
    org = job.get("hiringOrganization") or {}
    loc = job.get("jobLocation") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    addr = (loc or {}).get("address") or {}
    cp = str(addr.get("postalCode") or "")
    ville = addr.get("addressLocality") or ""
    contrat = job.get("employmentType") or ""
    if isinstance(contrat, list):
        contrat = ", ".join(contrat)
    contrat = {"FULL_TIME": "CDI", "PART_TIME": "Temps partiel", "TEMPORARY": "CDD", "CONTRACTOR": "Freelance",
               "INTERN": "Stage"}.get(contrat, contrat)
    if re.search(r"\bint[ée]rim", desc[:600] + job.get("title", ""), re.I):
        contrat = "Intérim"
    elif re.search(r"\bCDD\b", job.get("title", "") + desc[:300]):
        contrat = "CDD"
    elif re.search(r"alternance|apprentissage", job.get("title", ""), re.I):
        contrat = "Alternance"
    sal = ""
    bs = job.get("baseSalary") or {}
    if isinstance(bs, dict) and bs.get("value"):
        v = bs["value"]
        if isinstance(v, dict):
            lo, hi = v.get("minValue"), v.get("maxValue")
            sal = f"{lo} - {hi} € / {str(v.get('unitText', '')).lower()}".strip(" /") if lo or hi else ""
    date = None
    try:
        date = datetime.fromisoformat(str(job.get("datePosted", ""))[:19])
    except ValueError:
        pass
    return RawOffer(
        source=source, source_id=oid, titre=job.get("title", ""), entreprise=org.get("name", "") or "",
        lieu=f"{ville} ({cp[:2]})" if cp else ville, departement=cp[:2], contrat=contrat, salaire=sal, url=url,
        description=desc[:8000], date_publication=date,
        teletravail=is_full_remote(desc) or (trust_remote and str(job.get("jobLocationType", "")).upper() == "TELECOMMUTE"),
        contact_email="", extra={"mode_candidature": "site", "url_candidature": url},
    )


class HelloWork(Connector):
    name = "hellowork"

    def __init__(self) -> None:
        self.known_ids: set[str] = set()
        self.pages_ok = 0
        self.details_ko = 0
        self.title_filter = None
        self._client = httpx.Client(headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                                    timeout=30, follow_redirects=True)

    def _get(self, url: str):
        time.sleep(DELAY)
        try:
            return self._client.get(url)
        except httpx.HTTPError as e:
            log.warning("HelloWork %s : %s", url, e)
            return None

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        from .base import zone_info
        z = zone_info(criteria)
        where = "Île-de-France" if z["is_idf"] else (z["ville"] or "France")
        queries = [(t, where) for liste in criteria["titres"].values() for t in (liste or [])]
        if criteria.get("zone", {}).get("teletravail_france_entiere"):
            queries += [(f"{t} télétravail", "") for t in (criteria["titres"].get("N1") or [])]
        seen: set[str] = set()
        for mots, lieu in queries:
            for page in range(1, MAX_PAGES + 1):
                # les plus récentes d'abord, publiées dans la semaine (ou le mois) : les collectes suivantes vont vite
                params = {"k": mots, "p": page, "st": "date", "d": "w" if (days or 1) <= 7 else "m"}
                if lieu:
                    params["l"] = lieu
                r = self._get(f"{BASE}/fr-fr/emploi/recherche.html?" + urlencode(params))
                if r is None or r.status_code != 200:
                    break
                items = parse_search(r.text)
                self.pages_ok += 1 if items else 0
                if not items:
                    break
                fresh = 0
                for oid, titre, _typ in items:
                    if oid in seen or oid in self.known_ids:
                        continue
                    seen.add(oid)
                    fresh += 1
                    if self.title_filter and not self.title_filter(titre):
                        continue
                    d = self._get(f"{BASE}/fr-fr/emplois/{oid}.html")
                    if d is None or d.status_code != 200:
                        continue
                    offer = parse_offer(oid, d.text)
                    if offer is None:
                        self.details_ko += 1
                        continue
                    if not lieu and not offer.teletravail:
                        continue
                    if days and offer.date_publication and (datetime.now() - offer.date_publication).days > max(days, 7):
                        continue
                    yield offer
                if len(items) < 30 or fresh == 0:
                    break
