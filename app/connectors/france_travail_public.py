"""Offres du site public candidat.francetravail.fr (sans compte ni clé API).

Lecture à rythme modéré :
- page de résultats : identifiants + intitulés (filtre rapide avant tout autre appel) ;
- /api-descriptifoffre/offre/<id> : description complète (JSON utilisé par le site lui-même) ;
- zone « Postuler » : e-mail du recruteur, lien vers son site, ou candidature via France Travail.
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

BASE = "https://candidat.francetravail.fr"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
REGION_IDF = "11R"
PAGE = 150
DELAY = 0.6  # secondes entre deux appels

ID_TITLE_RE = re.compile(
    r'data-id-offre="([^"]+)".*?class="media-heading-title">([^<]*)<', re.S
)


def _emission(days: int) -> int:
    for allowed in (1, 3, 7, 14, 31):
        if days <= allowed:
            return allowed
    return 31


def parse_search(page_html: str) -> list[tuple[str, str]]:
    """[(id, intitulé)] dans l'ordre de la page, sans doublon."""
    seen, out = set(), []
    for oid, title in ID_TITLE_RE.findall(page_html):
        if oid not in seen:
            seen.add(oid)
            out.append((oid, htmlmod.unescape(title).strip()))
    return out


def contract_label(synthese: str, intitule: str = "") -> str:
    s = f"{synthese} {intitule}".lower()
    if "apprentissage" in s or "professionnalisation" in s or "alternance" in s:
        return "Alternance"
    if "intérim" in s or "interim" in s or "travail temporaire" in s or s.startswith("mis"):
        return "Intérim"
    if "cdd" in s or "saisonnier" in s:
        return "CDD"
    if "cdi" in s:
        return "CDI"
    if "libéral" in s or "franchise" in s or "freelance" in s or "indépendant" in s:
        return "Freelance"
    return synthese.split(" - ")[0].strip()


def parse_contact(payload: str) -> dict:
    """Mode de candidature à partir de la réponse de la zone « Postuler »."""
    try:
        frag = json.loads(payload)["_tapestry"]["content"][0][1]
    except Exception:
        frag = payload
    frag = htmlmod.unescape(frag.replace("\\/", "/"))
    mails = re.findall(r"mailto:([^'\"?>\s]+)", frag)
    email = (mails[0] if mails else find_email(re.sub(r"<[^>]+>", " ", frag))).strip().lower()
    if email:
        return {"mode": "email", "email": email, "url": ""}
    ext = re.search(r"class='[^']*external-link[^']*'[^>]*href='([^']+)'", frag) or \
        re.search(r"href='(https?://[^']+)'[^>]*class='[^']*external-link", frag) or \
        re.search(r'class="[^"]*external-link[^"]*"[^>]*href="([^"]+)"', frag)
    if ext:
        return {"mode": "site", "email": "", "url": ext.group(1)}
    # offres partenaires (Broadbean, Indeed, HelloWork…) : « Choisissez le partenaire », lien externe
    part = re.search(r"id=['\"]idLienPartenaire['\"][^>]*href=['\"](https?://[^'\"]+)", frag) or \
        re.search(r"href=['\"](https?://[^'\"]+)['\"][^>]*id=['\"]idLienPartenaire", frag)
    if part or "choisissez le partenaire" in frag.lower():
        if not part:
            part = re.search(r"href=['\"](https?://(?![^'\"]*francetravail\.fr)[^'\"]+)", frag)
        return {"mode": "site", "email": "", "url": part.group(1) if part else ""}
    return {"mode": "francetravail", "email": "", "url": ""}


def offer_from_json(oid: str, j: dict, contact: dict | None = None) -> RawOffer:
    lieu = j.get("lieuTravail") or {}
    etab = j.get("etablissement") or {}
    desc_parts = [j.get("descriptif") or ""]
    exp = (j.get("experienceProfil") or {}).get("experience")
    if exp:
        desc_parts.append(f"Expérience demandée : {exp}")
    for f in j.get("listeFormation") or []:
        desc_parts.append(f"Formation : {f if isinstance(f, str) else json.dumps(f, ensure_ascii=False)}")
    if j.get("descriptionEntreprise"):
        desc_parts.append(f"Entreprise : {j['descriptionEntreprise']}")
    desc = "\n".join(p for p in desc_parts if p).strip()
    contact = contact or {}
    titre = j.get("intituleOffre", "")
    date = None
    raw_date = j.get("dateDerniereModification")
    if raw_date:
        mois = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre",
                "octobre", "novembre", "décembre"]
        m = re.match(r"(\d{1,2}) (\S+) (\d{4})", raw_date)
        if m and m.group(2) in mois:
            date = datetime(int(m.group(3)), mois.index(m.group(2)) + 1, int(m.group(1)))
    return RawOffer(
        source="france_travail",
        source_id=oid,
        titre=titre,
        entreprise=etab.get("libelleEnseigne") or "",
        lieu=lieu.get("syntheseLieuTravail") or j.get("libelleCodeLieuTravail") or "",
        departement=lieu.get("codeDepartementLieuTravail") or "",
        contrat=contract_label(j.get("syntheseContrat") or "", titre),
        salaire=j.get("salaire") or "",
        url=f"{BASE}/offres/recherche/detail/{oid}",
        description=desc,
        date_publication=date,
        teletravail=is_full_remote(desc),
        contact_email=contact.get("email", ""),
        extra={"mode_candidature": contact.get("mode", ""), "url_candidature": contact.get("url", "")},
    )


class FranceTravailPublic(Connector):
    name = "france_travail"

    def __init__(self, title_filter=None) -> None:
        self.http = httpx.Client(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        self.title_filter = title_filter  # fonction(intitulé) -> bool, pour éviter les appels inutiles
        self.known_ids: set[str] = set()

    def enabled(self) -> bool:
        return True

    def _get(self, path: str, **kw) -> httpx.Response | None:
        for attempt in range(3):
            try:
                r = self.http.get(BASE + path, **kw)
            except httpx.HTTPError as e:
                log.warning("France Travail : %s", e)
                time.sleep(2 + attempt * 3)
                continue
            time.sleep(DELAY)
            if r.status_code in (429, 503):
                time.sleep(10 + attempt * 10)
                continue
            return r
        return None

    def search_ids(self, mots_cles: str, days: int, lieux: str | None = REGION_IDF,
                   max_pages: int = 6) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for page in range(max_pages):
            params = {"motsCles": mots_cles, "offresPartenaires": "true", "tri": "1",
                      "emission": _emission(days), "range": f"{page * PAGE}-{page * PAGE + PAGE - 1}"}
            if lieux:
                params["lieux"] = lieux
            r = self._get("/offres/recherche?" + urlencode(params))
            if not r or r.status_code != 200:
                break
            items = parse_search(r.text)
            out += items
            if len(items) < PAGE:
                break
        return out

    def details(self, oid: str) -> RawOffer | None:
        r = self._get(f"/api-descriptifoffre/offre/{oid}", headers={"Accept": "application/json"})
        if not r or r.status_code != 200:
            return None
        try:
            j = r.json()
        except ValueError:
            return None
        return offer_from_json(oid, j, self.contact(oid))

    def contact(self, oid: str) -> dict:
        """Mode de candidature de l'offre (e-mail, site partenaire ou France Travail)."""
        contact = {"mode": "francetravail", "email": "", "url": ""}
        page = self._get(f"/offres/recherche/detail/{oid}")
        if page is not None and page.status_code == 200:
            m = re.search(r'href="([^"]*chargercontact[^"]*)"', page.text)
            if m:
                c = self._get(htmlmod.unescape(m.group(1)), headers={"X-Requested-With": "XMLHttpRequest",
                                                                     "Accept": "application/json"})
                if c is not None and c.status_code == 200:
                    contact = parse_contact(c.text)
        if contact["mode"] == "francetravail" and oid.isdigit():
            # les offres partenaires (identifiant numérique) ne se postulent jamais via France Travail
            contact = {"mode": "site", "email": "", "url": f"{BASE}/offres/recherche/detail/{oid}"}
        return contact

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        from .base import zone_info
        z = zone_info(criteria)
        lieu = REGION_IDF if z["is_idf"] else (",".join(f"{d}D" for d in z["deps"]) or REGION_IDF)
        queries: list[tuple[str, str | None]] = []
        for liste in criteria["titres"].values():
            for t in liste:
                queries.append((t, lieu))
        if criteria.get("zone", {}).get("teletravail_france_entiere"):
            for niveau in ("N1", "N2", "freelance"):
                for t in (criteria["titres"].get(niveau) or []):
                    queries.append((f"{t} télétravail", None))
        seen: set[str] = set()
        for mots, lieux in queries:
            for oid, titre in self.search_ids(mots, days, lieux):
                if oid in seen or oid in self.known_ids:
                    continue
                seen.add(oid)
                if self.title_filter and not self.title_filter(titre):
                    continue
                offer = self.details(oid)
                if offer is None:
                    continue
                if lieux is None and not offer.teletravail:
                    continue  # hors Île-de-France : seulement le télétravail complet
                yield offer
