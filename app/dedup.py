"""Règle « pas deux candidatures au même employeur en 30 jours », sans perdre de candidatures :

- un nom masqué (« Enseigne non disponible », « Confidentiel »…) n'est pas une entreprise ;
- un cabinet de recrutement ou une agence d'intérim publie des postes pour des clients différents :
  on ne bloque que le même intitulé de poste déjà envoyé chez lui.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlmodel import select

from .connectors.base import normalize
from .db import Offer

_MASQUE = re.compile(r"enseigne non disponible|non communiqu|non renseign|confidenti|anonyme|^n/?a$|^-+$|"
                     r"entreprise (cliente|partenaire)|^client$|^notre client", re.I)
_AGENCE = re.compile(r"recrut|int[ée]rim|interim|talent|search|staff|hire|hiring|carri[èe]re|emploi|\bjob|\brh\b|"
                     r"\bhr\b|consult|conseil|cabinet|executive|placement|portage|"
                     r"michael page|page ?group|page personnel|robert (half|walters)|walters|randstad|manpower|adecco|"
                     r"hays|expectra|synergie|proman|partnaire|start ?people|crit\b|fed ?(group|finance)|aquila|"
                     r"winsearch|nextep|behive|grey consulting|odas|conquisitor|achil|lynx|hyde|valorem|goldman|"
                     r"spring|kelly|samsic|actual|leader|side\b|qapa|staffme|temporaire|by b.up", re.I)


AGENCY_MAX_30J = 3


def masked(name: str) -> bool:
    return not (name or "").strip() or bool(_MASQUE.search(name.strip()))


def is_agency(name: str) -> bool:
    return bool(_AGENCE.search(name or ""))


def already_contacted(s, o: Offer, days: int = 30) -> bool:
    """True si une candidature récente rend celle-ci inutile (même employeur, ou même poste chez un cabinet)."""
    if masked(o.entreprise):
        return False
    since = datetime.now() - timedelta(days=days)
    recent = s.exec(select(Offer.titre).where(Offer.id != o.id, Offer.entreprise == o.entreprise,
                                              Offer.date_candidature >= since)).all()
    if not recent:
        return False
    if not is_agency(o.entreprise):
        return True
    if len(recent) >= AGENCY_MAX_30J:  # au-delà, trop de candidatures chez le même cabinet finit par desservir
        return True
    t = normalize(o.titre)
    return any(normalize(x) == t for x in recent)


def restore_wrongly_ignored() -> int:
    """Une seule fois : remet en file les offres écartées à tort par l'ancienne règle (nom masqué ou cabinet)."""
    from .config import env, save_settings
    from .db import get_session
    if env("DEDUP_FIX_V81", "") == "1":
        return 0
    n = 0
    with get_session() as s:
        rows = s.exec(select(Offer).where(Offer.statut == "Ignorée",
                                          Offer.notes.contains("Déjà candidaté chez cette entreprise"))).all()
        for o in rows:
            if masked(o.entreprise) or (is_agency(o.entreprise) and not already_contacted(s, o)):
                o.statut = "En file" if o.lettre else "Trouvée"
                o.notes = o.notes.replace("Déjà candidaté chez cette entreprise il y a moins de 30 jours.", "").strip()
                s.add(o)
                n += 1
        s.commit()
    save_settings({"DEDUP_FIX_V81": "1"})
    return n
