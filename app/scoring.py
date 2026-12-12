"""Pré-filtre gratuit + scoring des offres par Claude."""
from __future__ import annotations

import json

from .config import env
from .connectors.base import normalize
from .llm import ask_json

SCORING_SYSTEM = """Tu es un recruteur expérimenté en France. Tu évalues l'adéquation
entre le profil d'un candidat et une offre d'emploi.

PROFIL DU CANDIDAT :
{profil}

CRITÈRES ET RÈGLES :
{regles}
Contrats acceptés : {contrats}.
Départements acceptés en présentiel/hybride : {departements}. Télétravail complet accepté partout en France : {teletravail}.

Réponds UNIQUEMENT avec un objet JSON valide :
{{
  "score": 0-100,
  "niveau": "N1" | "N2" | "alternance" | "freelance" | "hors_cible",
  "contrat": "CDI" | "CDD" | "Intérim" | "Freelance" | "Alternance" | "Inconnu",
  "justification": "2 phrases max",
  "points_forts": ["éléments réels du profil à mettre en avant dans la lettre"],
  "red_flags": ["problèmes éventuels"],
  "bloquant": true | false
}}
"bloquant" = true si un critère éliminatoire est présent (zone hors critères, poste sans rapport avec les métiers recherchés,
diplôme bac+5 obtenu exigé hors alternance, annonce douteuse)."""


def build_system(profile_summary: str, criteria: dict) -> str:
    zone = criteria.get("zone", {})
    return SCORING_SYSTEM.format(
        profil=profile_summary,
        regles=criteria.get("regles_adequation", ""),
        contrats=", ".join(criteria.get("contrats", [])),
        departements=", ".join(zone.get("departements", [])),
        teletravail="oui" if zone.get("teletravail_france_entiere") else "non",
    )


def prefilter(titre: str, entreprise: str, criteria: dict) -> tuple[bool, str]:
    """Filtre rapide sans IA. Renvoie (garder, raison)."""
    t = normalize(titre)
    # les mots exclus comptent aussi entre parenthèses : « Gestionnaire paie (expertise paie/DSN) »
    t_full = normalize((titre or "").replace("(", " ").replace(")", " "))
    for mot in criteria.get("mots_exclus", []):
        if normalize(mot) and f" {normalize(mot)} " in f" {t_full} ":
            return False, f"mot exclu : {mot}"
    requis = [normalize(m) for m in criteria.get("mots_intitule_requis", [])]
    if requis and not any(m in t for m in requis):
        return False, "intitulé hors métiers recherchés"
    blacklist = [normalize(b) for b in criteria.get("blacklist_entreprises", [])]
    if entreprise and normalize(entreprise) in blacklist:
        return False, "entreprise blacklistée"
    return True, ""


def score_offer(offer, system_prompt: str) -> dict:
    payload = {
        "intitule": offer.titre,
        "entreprise": offer.entreprise or "(non communiquée)",
        "lieu": offer.lieu,
        "contrat_annonce": offer.contrat,
        "salaire": offer.salaire,
        "teletravail_complet_detecte": offer.teletravail,
        "description": (offer.description or "")[:5000],
    }
    return ask_json(
        system_prompt,
        "OFFRE :\n" + json.dumps(payload, ensure_ascii=False),
        model=env("SCORING_MODEL", "claude-haiku-5-5"),
        max_tokens=600,
    )


def decide_status(result: dict, criteria: dict) -> str:
    if result.get("bloquant") or result.get("niveau") == "hors_cible":
        return "Ignorée"
    seuils = criteria.get("seuils", {})
    seuil = seuils.get(result.get("niveau", "N2"), seuils.get("N2", 65))
    gris = seuils.get("zone_grise", 10)
    score = int(result.get("score", 0))
    if score >= seuil:
        return "En file"
    if score >= seuil - gris:
        return "À valider"
    return "Ignorée"


BATCH_INSTRUCTIONS = """Tu reçois une LISTE d'offres numérotées. Évalue chacune séparément selon les mêmes règles.
Réponds UNIQUEMENT avec un objet JSON : {"resultats": [ {"n": <numéro>, "score": .., "niveau": .., "contrat": ..,
"justification": .., "points_forts": [..], "red_flags": [..], "bloquant": ..}, ... ]} avec une entrée par offre."""


def _payload(offer) -> dict:
    return {
        "intitule": offer.titre,
        "entreprise": offer.entreprise or "(non communiquée)",
        "lieu": offer.lieu,
        "contrat_annonce": offer.contrat,
        "salaire": offer.salaire,
        "teletravail_complet_detecte": offer.teletravail,
        "description": (offer.description or "")[:2500],
    }


def score_batch(offers: list, system_prompt: str) -> dict[int, dict]:
    """Score plusieurs offres en un seul appel. Renvoie {index_dans_la_liste: résultat}."""
    items = [dict(n=i, **_payload(o)) for i, o in enumerate(offers)]
    res = ask_json(
        system_prompt + "\n\n" + BATCH_INSTRUCTIONS,
        "OFFRES :\n" + json.dumps(items, ensure_ascii=False),
        model=env("SCORING_MODEL", "claude-haiku-5-5"),
        max_tokens=400 * len(offers) + 200,
    )
    out = {}
    for r in res.get("resultats", []):
        try:
            out[int(r["n"])] = r
        except (KeyError, TypeError, ValueError):
            continue
    return out
