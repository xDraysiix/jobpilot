"""Offres APEC (postes cadres : responsable / chef comptable…) via les services web publics du site apec.fr.

La candidature se fait ensuite par l'agent « sites » (navigateur connecté au compte APEC du candidat).
"""
from __future__ import annotations

import html as htmlmod
import logging
import re
import time
from datetime import datetime
from typing import Iterable

import httpx

from .base import Connector, RawOffer, find_email, is_full_remote

log = logging.getLogger(__name__)

BASE = "https://www.apec.fr"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
LIEU_IDF = "711"
DELAY = 0.8
PAGE = 50
MAX_PAGES = 3
CONTRATS = {101888: "CDI", 101887: "CDD", 101889: "Intérim", 101930: "Alternance", 597137: "Freelance"}


def _body(mots: str, start: int, lieu: str | None) -> dict:
    return {
        "lieux": [lieu] if lieu else [], "fonctions": [], "statutPoste": [], "typesContrat": [],
        "typesConvention": ["143684", "143685", "143686", "143687", "143706"], "niveauxExperience": [],
        "idsEtablissement": [], "secteursActivite": [], "typesTeletravail": [], "idNomZonesDeplacement": [],
        "positionNumbersExcluded": [], "typeClient": "CADRE", "sorts": [{"type": "DATE", "direction": "DESCENDING"}],
        "pagination": {"range": PAGE, "startIndex": start}, "activeFiltre": True,
        "pointGeolocDeReference": {"distance": 0}, "motsCles": mots,
    }


def _text(html: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", html or "")
    t = htmlmod.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", t)).strip()


def offer_from(item: dict, detail: dict | None) -> RawOffer:
    detail = detail or {}
    num = item.get("numeroOffre") or detail.get("numeroOffre") or str(item.get("id"))
    desc = "\n".join(x for x in (_text(detail.get("texteHtml", "")), _text(detail.get("texteHtmlProfil", "")),
                                 _text(detail.get("texteHtmlEntreprise", ""))) if x) or item.get("texteOffre", "")
    lieu = item.get("lieuTexte", "")
    m = re.search(r"\b(\d{2})\b\s*$", lieu)
    date = None
    try:
        date = datetime.fromisoformat(str(item.get("datePublication", ""))[:19])
    except ValueError:
        pass
    url = f"{BASE}/candidat/recherche-emploi.html/emploi/detail-offre/{num}"
    return RawOffer(
        source="apec", source_id=num, titre=item.get("intitule", ""), entreprise=item.get("nomCommercial", "") or "",
        lieu=lieu, departement=m.group(1) if m else "", contrat=CONTRATS.get(item.get("typeContrat"), ""),
        salaire=item.get("salaireTexte", "") or "", url=url, description=desc[:8000], date_publication=date,
        teletravail=is_full_remote(desc),
        contact_email=find_email(desc), extra={"mode_candidature": "email" if find_email(desc) else "site",
                                               "url_candidature": url},
    )


class Apec(Connector):
    name = "apec"

    def __init__(self) -> None:
        self.known_ids: set[str] = set()
        self.title_filter = None
        self._client = httpx.Client(headers={"User-Agent": UA, "Accept": "application/json",
                                             "Accept-Language": "fr-FR,fr;q=0.9", "Origin": BASE,
                                             "Referer": f"{BASE}/candidat/recherche-emploi.html/emploi"},
                                    timeout=30, follow_redirects=True)

    def _call(self, method: str, url: str, **kw):
        time.sleep(DELAY)
        try:
            return self._client.request(method, url, **kw)
        except httpx.HTTPError as e:
            log.warning("APEC %s : %s", url, e)
            return None

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        from .base import zone_info
        if not zone_info(criteria)["is_idf"]:
            return  # codes de lieux APEC connus seulement pour l'Île-de-France
        queries = [(t, LIEU_IDF) for liste in criteria["titres"].values() for t in (liste or [])]
        if criteria.get("zone", {}).get("teletravail_france_entiere"):
            queries += [(f"{t} télétravail", None) for t in criteria["titres"].get("N1", [])]
        seen: set[str] = set()
        limit = datetime.now().timestamp() - max(days, 7) * 86400
        for mots, lieu in queries:
            for page in range(MAX_PAGES):
                r = self._call("POST", f"{BASE}/cms/webservices/rechercheOffre", json=_body(mots, page * PAGE, lieu))
                if r is None or r.status_code != 200:
                    break
                try:
                    items = r.json().get("resultats") or []
                except ValueError:
                    break
                too_old = False
                for it in items:
                    num = it.get("numeroOffre") or str(it.get("id"))
                    try:
                        if datetime.fromisoformat(str(it.get("datePublication", ""))[:19]).timestamp() < limit:
                            too_old = True
                            continue
                    except ValueError:
                        pass
                    if num in seen or num in self.known_ids:
                        continue
                    seen.add(num)
                    if self.title_filter and not self.title_filter(it.get("intitule", "")):
                        continue
                    d = self._call("GET", f"{BASE}/cms/webservices/offre/public", params={"numeroOffre": num})
                    detail = None
                    if d is not None and d.status_code == 200:
                        try:
                            detail = d.json()
                        except ValueError:
                            detail = None
                    offer = offer_from(it, detail)
                    if lieu is None and not offer.teletravail:
                        continue
                    yield offer
                if len(items) < PAGE or too_old:
                    break
