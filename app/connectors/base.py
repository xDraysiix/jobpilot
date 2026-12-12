"""Interface commune des connecteurs d'offres."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional


@dataclass
class RawOffer:
    source: str
    source_id: str
    titre: str
    entreprise: str = ""
    lieu: str = ""
    departement: str = ""
    contrat: str = ""
    salaire: str = ""
    url: str = ""
    description: str = ""
    date_publication: Optional[datetime] = None
    teletravail: bool = False
    contact_email: str = ""
    extra: dict = field(default_factory=dict)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"\(.*?\)|\bh/f\b|\bf/h\b|\bh/f/x\b", " ", text.lower())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def dedup_key(o: RawOffer) -> str:
    """Même poste publié sur plusieurs sites → même clé."""
    if o.entreprise:
        return f"{normalize(o.entreprise)}|{normalize(o.titre)}|{o.departement or normalize(o.lieu)[:20]}"
    return f"{o.source}|{o.source_id}"


TELETRAVAIL_RE = re.compile(
    r"(100\s?%\s?t[ée]l[ée]travail|t[ée]l[ée]travail\s+(complet|total|int[ée]gral|100)|full\s?remote|full\s?t[ée]l[ée]travail|enti[èe]rement\s+(en\s+)?t[ée]l[ée]travail)",
    re.I,
)


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IGNORED_EMAIL = ("noreply", "no-reply", "ne-pas-repondre", "nepasrepondre", "francetravail", "pole-emploi", "example")


def find_email(*texts: str) -> str:
    """Premier e-mail de candidature trouvé dans le texte de l'offre."""
    for t in texts:
        for m in EMAIL_RE.findall(t or ""):
            m = m.strip(".").lower()
            if not any(x in m for x in IGNORED_EMAIL):
                return m
    return ""


def is_full_remote(text: str) -> bool:
    return bool(TELETRAVAIL_RE.search(text or ""))


class Connector:
    name = "base"

    def enabled(self) -> bool:
        return True

    def search(self, criteria: dict, days: int) -> Iterable[RawOffer]:
        raise NotImplementedError


IDF = {"75", "77", "78", "91", "92", "93", "94", "95"}


def zone_info(criteria: dict) -> dict:
    """Zone de recherche choisie dans l'assistant : départements, ville de référence, télétravail."""
    zone = criteria.get("zone", {}) or {}
    deps = [str(d).split(" ")[0].strip()[:3] for d in (zone.get("departements") or []) if str(d).strip()]
    return {"deps": deps, "is_idf": bool(deps) and set(deps) <= IDF and len(set(deps)) >= 6,
            "ville": (zone.get("ville_reference") or "").strip(), "rayon": int(zone.get("rayon_km") or 30),
            "remote": bool(zone.get("teletravail_france_entiere"))}
