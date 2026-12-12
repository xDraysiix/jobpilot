"""Connecteur API France Travail « Offres d'emploi v2 » (officielle).

Inscription : https://francetravail.io → créer une application → ajouter l'API « Offres d'emploi v2 ».
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Iterable

import httpx

from ..config import env
from .base import Connector, RawOffer, find_email, is_full_remote

log = logging.getLogger(__name__)

TOKEN_URL = "https://entreprise.francetravail.io/connexion/oauth2/access_token?realm=%2Fpartenaire"
SEARCH_URL = "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"
SCOPE = "api_offresdemploiv2 o2dsoffre"
REGION_IDF = "11"
PAGE = 150
MAX_INDEX = 1149  # 8 pages max par recherche

CONTRATS = {"CDI": "CDI", "CDD": "CDD", "MIS": "Intérim", "LIB": "Freelance", "SAI": "CDD"}


def _publiee_depuis(days: int) -> int:
    for allowed in (1, 3, 7, 14, 31):
        if days <= allowed:
            return allowed
    return 31


class FranceTravail(Connector):
    name = "france_travail"

    def __init__(self) -> None:
        self._token = None
        self._token_exp = 0.0
        self.http = httpx.Client(timeout=30)

    def enabled(self) -> bool:
        return bool(env("FRANCE_TRAVAIL_CLIENT_ID") and env("FRANCE_TRAVAIL_CLIENT_SECRET"))

    def _auth(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = self.http.post(
            TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": env("FRANCE_TRAVAIL_CLIENT_ID"),
                "client_secret": env("FRANCE_TRAVAIL_CLIENT_SECRET"),
                "scope": SCOPE,
            },
        )
        r.raise_for_status()
        js = r.json()
        self._token = js["access_token"]
        self._token_exp = time.time() + int(js.get("expires_in", 1400))
        return self._token

    def _query(self, params: dict) -> Iterable[dict]:
        start = 0
        while start <= MAX_INDEX:
            p = dict(params, range=f"{start}-{start + PAGE - 1}")
            for attempt in range(3):
                r = self.http.get(SEARCH_URL, params=p, headers={"Authorization": f"Bearer {self._auth()}"})
                if r.status_code == 429:
                    time.sleep(2 + attempt * 2)
                    continue
                break
            if r.status_code == 204:
                return
            if r.status_code not in (200, 206):
                log.warning("France Travail %s : %s", r.status_code, r.text[:200])
                return
            results = r.json().get("resultats", [])
            yield from results
            if r.status_code == 200 or len(results) < PAGE:
                return
            start += PAGE
            time.sleep(0.4)

    def _to_offer(self, it: dict) -> RawOffer:
        lieu = it.get("lieuTravail") or {}
        libelle = lieu.get("libelle", "")
        dept = libelle.split(" - ")[0].strip() if " - " in libelle else ""
        contrat = CONTRATS.get(it.get("typeContrat", ""), it.get("typeContratLibelle", ""))
        if it.get("alternance"):
            contrat = "Alternance"
        desc = it.get("description", "")
        url = (it.get("origineOffre") or {}).get("urlOrigine") or f"https://candidat.francetravail.fr/offres/recherche/detail/{it['id']}"
        date = None
        if it.get("dateCreation"):
            try:
                date = datetime.fromisoformat(it["dateCreation"].replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                pass
        return RawOffer(
            source=self.name,
            source_id=str(it["id"]),
            titre=it.get("intitule", ""),
            entreprise=(it.get("entreprise") or {}).get("nom", ""),
            lieu=libelle,
            departement=dept,
            contrat=contrat,
            salaire=(it.get("salaire") or {}).get("libelle", ""),
            url=url,
            description=desc,
            date_publication=date,
            teletravail=is_full_remote(desc),
            contact_email=find_email((it.get("contact") or {}).get("courriel", ""),
                                     (it.get("contact") or {}).get("commentaire", ""), desc),
            extra={
                "experience": it.get("experienceLibelle", ""),
                "formations": [f.get("niveauLibelle", "") for f in it.get("formations", []) or []],
                "contact": it.get("contact") or {},
            },
        )

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        since = _publiee_depuis(days)
        titres = criteria["titres"]
        # 1) Île-de-France, tous les intitulés
        for niveau, liste in titres.items():
            for titre in liste:
                params = {"motsCles": titre.replace(" ", ","), "region": REGION_IDF, "publieeDepuis": since}
                for it in self._query(params):
                    yield self._to_offer(it)
                time.sleep(0.4)
        # 2) France entière, seulement si télétravail complet détecté
        if criteria.get("zone", {}).get("teletravail_france_entiere"):
            for niveau in ("N1", "N2", "freelance"):
                for titre in titres.get(niveau, []):
                    params = {"motsCles": f"{titre.replace(' ', ',')},télétravail", "publieeDepuis": since}
                    for it in self._query(params):
                        o = self._to_offer(it)
                        if o.teletravail:
                            yield o
                    time.sleep(0.4)
