"""Offres Meteojob : pages publiques de recherche + fiche JSON-LD « JobPosting ».

La candidature se fait ensuite par l'agent « sites » (navigateur connecté au compte Meteojob du candidat).
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Iterable
from urllib.parse import urlencode

import httpx

from .base import Connector, RawOffer
from .hellowork import UA, find_jobposting, jobposting_to_raw

log = logging.getLogger(__name__)

BASE = "https://www.meteojob.com"
DELAY = 1.0
MAX_PAGES = 3  # 20 offres par page
ITEM_RE = re.compile(r'href="/jobs/(\d+)"')
TITLE_RE = re.compile(r'<a[^>]*href="/jobs/(\d+)"[^>]*>([^<]{2,200})</a>')


def parse_search(text: str) -> list[str]:
    out: list[str] = []
    for oid in ITEM_RE.findall(text):
        if oid not in out:
            out.append(oid)
    return out


DATE_RE = re.compile(r'"id":"(\d+)"[^{}]{0,200}?"publicationDate":"([0-9T:\-.]+)')


def parse_dates(text: str) -> dict[str, datetime]:
    """{id: date de publication} lus dans les données de la page de résultats."""
    out = {}
    for oid, d in DATE_RE.findall(text.replace('&q;', '"').replace("&quot;", '"')):
        try:
            out[oid] = datetime.fromisoformat(d[:19])
        except ValueError:
            pass
    return out


def parse_titles(text: str) -> dict[str, str]:
    """{id: intitulé} lus dans la liste de résultats (pour trier avant d'ouvrir chaque offre)."""
    import html as _h
    return {oid: _h.unescape(t).strip() for oid, t in TITLE_RE.findall(text)}


def parse_offer(oid: str, text: str) -> RawOffer | None:
    job = find_jobposting(text)
    if not job:
        return None
    # Meteojob marque « TELECOMMUTE » des offres en télétravail partiel : on ne s'y fie pas
    return jobposting_to_raw(job, "meteojob", oid, f"{BASE}/jobs/{oid}", trust_remote=False)


class Meteojob(Connector):
    name = "meteojob"

    def __init__(self) -> None:
        self.known_ids: set[str] = set()
        self.pages_ok = 0
        self.details_ko = 0
        self._browser_mode = False
        self._page = self._br = self._pw = None
        self.last_status = 0
        self.blocked = False
        self.yielded = 0
        self.title_filter = None
        self._client = httpx.Client(headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                                    timeout=30, follow_redirects=True)

    def _get(self, url: str):
        """Page publique de Meteojob. Le site est protégé (Cloudflare) contre les programmes qui ne sont pas des
        navigateurs : si la lecture directe est refusée, on lit les pages avec Edge, comme une personne."""
        time.sleep(DELAY)
        if not self._browser_mode:
            try:
                r = self._client.get(url)
                self.last_status = r.status_code
                if r.status_code == 200 and "/jobs/" in r.text:
                    return r
                if r.status_code == 200 and "/jobs?" not in url:
                    return r
                log.info("Meteojob : lecture directe refusée (%s), passage par le navigateur", r.status_code)
                self._browser_mode = True
            except httpx.HTTPError as e:
                log.warning("Meteojob %s : %s", url, e)
                self._browser_mode = True
        return self._browser_get(url)

    def _browser_get(self, url: str):
        class _R:
            def __init__(self, status, text):
                self.status_code, self.text = status, text
        try:
            if self._page is None:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                try:
                    self._br = self._pw.chromium.launch(channel="msedge", headless=True)
                except Exception:
                    self._br = self._pw.chromium.launch(headless=True)
                self._page = self._br.new_page(locale="fr-FR")
            resp = self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            self._page.wait_for_timeout(1500)
            html = self._page.content()
            status = resp.status if resp else 0
            self.last_status = status
            if "challenge" in html[:5000].lower() and "/jobs/" not in html:
                log.info("Meteojob : le site demande une vérification anti-robot ; collecte Meteojob arrêtée")
                self.blocked = True
                return None
            return _R(status, html)
        except Exception as e:  # noqa: BLE001
            log.warning("Meteojob (navigateur) %s : %s", url, e)
            return None

    def close(self) -> None:
        for attr in ("_page", "_br"):
            try:
                obj = getattr(self, attr, None)
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        try:
            if getattr(self, "_pw", None) is not None:
                self._pw.stop()
        except Exception:
            pass
        self._page = self._br = self._pw = None

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        try:
            yield from self._search(criteria, days)
        finally:
            self.close()

    def _search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        from .base import zone_info
        z = zone_info(criteria)
        where = "Île-de-France" if z["is_idf"] else (z["ville"] or "")
        seen: set[str] = set()
        for mots in [t for liste in criteria["titres"].values() for t in (liste or [])]:
            for page in range(1, MAX_PAGES + 1):
                params = {"what": mots}
                if where:
                    params["where"] = where
                if page > 1:
                    params["page"] = page
                r = self._get(f"{BASE}/jobs?" + urlencode(params))
                if self.blocked:
                    return
                if r is None or r.status_code != 200:
                    break
                ids = parse_search(r.text)
                titles = parse_titles(r.text)
                dates = parse_dates(r.text)
                limit = max(days or 1, 7)
                self.pages_ok += 1 if ids else 0
                fresh = [i for i in ids if i not in seen and i not in self.known_ids]
                if not fresh:
                    break
                for oid in fresh:
                    seen.add(oid)
                    if self.title_filter and titles.get(oid) and not self.title_filter(titles[oid]):
                        continue  # intitulé hors critères : inutile d'ouvrir l'offre
                    if dates.get(oid) and (datetime.now() - dates[oid]).days > limit:
                        continue  # offre trop ancienne
                    d = self._get(f"{BASE}/jobs/{oid}")
                    offer = parse_offer(oid, d.text) if d is not None and d.status_code == 200 else None
                    if offer is None and not self._browser_mode:
                        # page incomplète pour un programme (protection du site) : on passe par le navigateur
                        log.info("Meteojob : fiche %s illisible en lecture directe, passage par le navigateur", oid)
                        self._browser_mode = True
                        d = self._browser_get(f"{BASE}/jobs/{oid}")
                        offer = parse_offer(oid, d.text) if d is not None else None
                    if offer is None:
                        self.details_ko += 1
                        if self.details_ko >= 5 and not self.yielded:
                            log.warning("Meteojob : fiches d'offres illisibles, collecte Meteojob arrêtée")
                            return
                        continue
                    if self.title_filter and not self.title_filter(offer.titre):
                        continue
                    if days and offer.date_publication and (datetime.now() - offer.date_publication).days > max(days, 7):
                        continue
                    self.yielded += 1
                    yield offer
                if len(ids) < 20:
                    break
