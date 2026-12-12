"""Connecteur API Adzuna (agrégateur d'offres, API officielle gratuite).

Inscription : https://developer.adzuna.com
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Iterable

import httpx

from ..config import env
from .base import zone_info, Connector, RawOffer, find_email, is_full_remote

log = logging.getLogger(__name__)

URL = "https://api.adzuna.com/v1/api/jobs/fr/search/{page}"
CONTRATS = {"permanent": "CDI", "contract": "CDD"}


class Adzuna(Connector):
    name = "adzuna"

    def __init__(self) -> None:
        self.http = httpx.Client(timeout=30)

    def enabled(self) -> bool:
        return bool(env("ADZUNA_APP_ID") and env("ADZUNA_APP_KEY"))

    def _query(self, params: dict, max_pages: int = 5) -> Iterable[dict]:
        for page in range(1, max_pages + 1):
            p = dict(params, app_id=env("ADZUNA_APP_ID"), app_key=env("ADZUNA_APP_KEY"), results_per_page=50)
            r = self.http.get(URL.format(page=page), params=p)
            if r.status_code != 200:
                log.warning("Adzuna %s : %s", r.status_code, r.text[:200])
                return
            results = r.json().get("results", [])
            yield from results
            if len(results) < 50:
                return
            time.sleep(0.5)

    def _to_offer(self, it: dict) -> RawOffer:
        area = (it.get("location") or {}).get("area", [])
        date = None
        if it.get("created"):
            try:
                date = datetime.fromisoformat(it["created"].replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                pass
        sal = ""
        if it.get("salary_min"):
            sal = f"{int(it['salary_min'])} - {int(it.get('salary_max') or it['salary_min'])} €"
        desc = it.get("description", "")
        return RawOffer(
            source=self.name,
            source_id=str(it.get("id")),
            titre=it.get("title", "").replace("<strong>", "").replace("</strong>", ""),
            entreprise=(it.get("company") or {}).get("display_name", ""),
            lieu=(it.get("location") or {}).get("display_name", ""),
            departement="",
            contrat=CONTRATS.get(it.get("contract_type", ""), ""),
            salaire=sal,
            url=it.get("redirect_url", ""),
            description=desc,
            date_publication=date,
            teletravail=is_full_remote(desc),
            contact_email=find_email(desc),
            extra={"area": area},
        )

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        zone = criteria.get("zone", {})
        for niveau, liste in criteria["titres"].items():
            for titre in liste:
                params = {"what": titre, "where": ("Île-de-France" if zone_info(criteria)["is_idf"] else (zone_info(criteria)["ville"] or "France")), "max_days_old": max(days, 1)}
                for it in self._query(params):
                    yield self._to_offer(it)
                if zone.get("teletravail_france_entiere") and niveau in ("N1", "N2", "freelance"):
                    for it in self._query({"what": f"{titre} télétravail", "max_days_old": max(days, 1)}, max_pages=2):
                        o = self._to_offer(it)
                        if o.teletravail:
                            yield o
                time.sleep(0.5)
