"""Candidatures spontanées par e-mail.

1. Liste d'entreprises : API publique « Recherche d'entreprises » (annuaire-entreprises.data.gouv.fr),
   filtrée par activité (NAF), département et taille.
2. Pour chaque entreprise : Claude cherche son site officiel et l'adresse e-mail de recrutement ou de contact
   PUBLIÉE sur ce site (jamais d'adresse devinée). Si rien n'est publié : entreprise ignorée.
3. Une « offre » de type candidature spontanée est créée et passe dans le circuit normal
   (lettre personnalisée → envoi e-mail avec les mêmes quotas et horaires).
"""
from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
from datetime import datetime
from typing import Optional

import httpx
from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel, func, select

from .config import DATA_DIR, env, env_int
from . import db as _db
from .db import Offer, get_session
from .llm import claude_cli, parse_json

log = logging.getLogger(__name__)
API = "https://recherche-entreprises.api.gouv.fr/search"

# Activités ciblées (codes NAF) : cabinets comptables d'abord, puis secteurs où le profil BTP/PME colle
NAF_CIBLES = {
    "69.20Z": "Expertise comptable",
    "70.22Z": "Conseil pour les affaires et la gestion",
    "41.20A": "Construction de maisons individuelles",
    "41.20B": "Construction d'autres bâtiments",
    "43.21A": "Travaux d'installation électrique",
    "43.22A": "Travaux d'installation d'eau et de gaz",
    "43.99C": "Travaux de maçonnerie générale",
    "68.32A": "Administration d'immeubles (syndics)",
    "78.20Z": "Activités des agences de travail temporaire",
    "46.69B": "Commerce de gros de fournitures et équipements industriels",
}
# Secteurs proposés dans l'assistant (codes NAF de l'annuaire des entreprises)
SECTEURS = {
    "Cabinets comptables et de conseil": ["69.20Z", "70.22Z"],
    "BTP et artisans du bâtiment": ["41.20A", "41.20B", "43.21A", "43.22A", "43.99C"],
    "Immobilier et syndics": ["68.32A", "68.31Z"],
    "Agences d'intérim et recrutement": ["78.20Z", "78.10Z"],
    "Commerce de gros": ["46.69B", "46.90Z"],
    "Commerce de détail": ["47.11D", "47.19B", "47.71Z"],
    "Restauration et hôtellerie": ["56.10A", "56.10C", "55.10Z"],
    "Transport et logistique": ["49.41A", "52.29A", "52.10B"],
    "Santé et action sociale": ["86.10Z", "87.10A", "88.10A"],
    "Informatique et numérique": ["62.01Z", "62.02A", "63.11Z"],
    "Industrie": ["25.62B", "28.29B", "33.12Z"],
    "Associations": ["94.99Z"],
}


def naf_codes() -> list[str]:
    raw = env("SPONT_NAF", "")
    if raw:
        return [c.strip() for c in raw.split(",") if c.strip()]
    # installation réglée avant l'assistant : on garde l'ancienne liste ; nouvelle installation : rien par défaut
    return [] if env("SETUP_DONE", "") == "1" else list(NAF_CIBLES)


def deps() -> list[str]:
    """Départements visés (réglés dans l'assistant / les critères)."""
    try:
        from .config import load_criteria
        d = [str(x) for x in (load_criteria().get("zone", {}) or {}).get("departements", []) or []]
        d = [x.split(" ")[0].strip()[:3] for x in d if x]
        return d or DEPARTEMENTS
    except Exception:
        return DEPARTEMENTS


DEPARTEMENTS = ["94", "91", "75", "92", "93", "77", "78", "95"]  # valeur par défaut
TRANCHES = "03,11,12,21,22"  # 6 à 199 salariés


class Company(SQLModel, table=True):
    siren: str = Field(primary_key=True)
    nom: str
    ville: str = ""
    departement: str = ""
    naf: str = ""
    effectif: str = ""
    site: str = ""
    email: str = ""
    source_email: str = ""
    statut: str = "nouvelle"   # nouvelle | trouvee | introuvable | creee | erreur
    essais: int = 0
    cree_le: datetime = Field(default_factory=datetime.now, sa_type=DateTime)
    maj_le: Optional[datetime] = Field(default=None, sa_type=DateTime)


def init() -> None:
    SQLModel.metadata.create_all(_db.engine, tables=[Company.__table__])


def fetch_companies(max_new: int = 200) -> int:
    """Ajoute des entreprises à la base (sans doublon), en parcourant activités × départements."""
    init()
    added = 0
    http = httpx.Client(timeout=30, headers={"User-Agent": "JobPilot (usage personnel)"})
    with get_session() as s:
        known = set(s.exec(select(Company.siren)).all())
        for naf in naf_codes():
            for dep in deps():
                page = 1 + s.exec(select(func.count()).select_from(Company)
                                  .where(Company.naf == naf, Company.departement == dep)).one() // 25
                try:
                    r = http.get(API, params={"activite_principale": naf, "departement": dep, "etat_administratif": "A",
                                              "tranche_effectif_salarie": TRANCHES, "per_page": 25, "page": page})
                except httpx.HTTPError as e:
                    log.warning("Recherche d'entreprises : %s", e)
                    continue
                if r.status_code != 200:
                    continue
                for it in r.json().get("results", []):
                    siren = it.get("siren")
                    if not siren or siren in known:
                        continue
                    siege = it.get("siege") or {}
                    # Le siège doit être en Île-de-France (l'API renvoie aussi les sociétés dont seul un établissement l'est)
                    if (siege.get("departement") or "") not in deps():
                        known.add(siren)
                        continue
                    s.add(Company(siren=siren, nom=it.get("nom_complet") or it.get("nom_raison_sociale") or "",
                                  ville=siege.get("libelle_commune") or "", departement=siege.get("departement") or dep,
                                  naf=naf, effectif=siege.get("tranche_effectif_salarie") or ""))
                    known.add(siren)
                    added += 1
                s.commit()
                if added >= max_new:
                    return added
    return added


FIND_PROMPT = """Tu aides un candidat à envoyer une candidature spontanée.
Entreprise : {nom} — {ville} ({dep}) — activité : {activite} — SIREN {siren}.

1. Trouve le site internet OFFICIEL de cette entreprise (utilise la recherche web).
2. Sur ce site (pages contact, recrutement, carrières, mentions légales), trouve une adresse e-mail
   PUBLIÉE pour le recrutement, les ressources humaines, ou à défaut le contact général.
3. N'invente et ne devine JAMAIS une adresse. Si aucune n'est publiée, renvoie email vide.
   Pas d'adresse personnelle nominative d'un salarié sauf si elle est explicitement indiquée pour les candidatures.

Réponds UNIQUEMENT en JSON : {{"site": "https://...", "email": "...", "page_source": "https://... (page où l'adresse est affichée)"}}"""


def find_contact(c: Company) -> dict:
    cli = claude_cli()
    if not cli:
        raise RuntimeError("Claude Code est nécessaire pour chercher les adresses de contact.")
    prompt = FIND_PROMPT.format(nom=c.nom, ville=c.ville, dep=c.departement, activite=NAF_CIBLES.get(c.naf, c.naf), siren=c.siren)
    sandbox = DATA_DIR / "claude_tmp"
    sandbox.mkdir(exist_ok=True)
    import os
    proc = subprocess.run(
        [cli, "-p", "--output-format", "json", "--model", "haiku", "--allowedTools", "WebSearch,WebFetch",
         "--max-turns", "12"],
        input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=300, cwd=sandbox,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    out = json.loads(proc.stdout or "{}")
    return parse_json(out.get("result", "") or "{}")


EMAIL_OK = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")


def valid_email(email: str, site: str) -> bool:
    email = (email or "").strip().lower()
    if not EMAIL_OK.match(email) or any(x in email for x in ("noreply", "no-reply", "example", "exemple", "rgpd", "dpo@")):
        return False
    return True


def _metier() -> str:
    try:
        from .config import load_criteria
        titres = load_criteria().get("titres", {}) or {}
        first = next((t for liste in titres.values() for t in (liste or [])), "")
        return (first[:1].upper() + first[1:]) if first else "Candidature"
    except Exception:
        return "Candidature"


def enrich(n: int | None = None, finder=None) -> int:
    """Cherche l'e-mail de quelques entreprises et crée les candidatures spontanées correspondantes."""
    init()
    n = n or env_int("SPONT_ENRICH_PER_RUN", 6)
    finder = finder or find_contact
    created = 0
    with get_session() as s:
        # Ne pas recontacter une entreprise déjà présente dans les offres
        companies = s.exec(select(Company).where(Company.statut == "nouvelle", Company.essais < 2,
                                                 Company.departement.in_(deps()))
                           .order_by(func.random()).limit(n)).all()
        for c in companies:
            if finder is find_contact:
                from .llm import budget_ok, note_call
                if not budget_ok("contact", env_int("SPONT_SEARCH_MAX_DAY", 15)):
                    break  # plafond quotidien de recherches (chaque recherche web consomme beaucoup de Claude)
                note_call("contact")
            c.essais += 1
            c.maj_le = datetime.now()
            try:
                res = finder(c)
            except Exception as e:
                log.warning("Recherche contact %s : %s", c.nom, e)
                from .llm import QuotaReached
                if isinstance(e, QuotaReached):
                    c.essais -= 1  # limite Claude : ce n'est pas un échec de l'entreprise, on réessaiera
                c.statut = "erreur" if c.essais >= 2 else "nouvelle"
                s.add(c)
                s.commit()
                continue
            email = (res.get("email") or "").strip().lower()
            c.site = (res.get("site") or "")[:300]
            c.source_email = (res.get("page_source") or "")[:300]
            if not valid_email(email, c.site):
                c.statut = "introuvable"
                s.add(c)
                s.commit()
                continue
            c.email, c.statut = email, "creee"
            already = s.exec(select(Offer).where(Offer.contact_email == email)).first()
            if not already:
                s.add(Offer(
                    source="spontanee", source_id=c.siren, dedup_key=f"spontanee|{c.siren}",
                    titre="Candidature spontanée - " + _metier(), entreprise=c.nom.title(),
                    lieu=f"{c.departement} - {c.ville.title()}", departement=c.departement, contrat="CDI",
                    url=c.site, description=(f"Candidature spontanée. Entreprise : {c.nom.title()}, activité : "
                                             f"{NAF_CIBLES.get(c.naf, c.naf)}, à {c.ville.title()} ({c.departement}). "
                                             f"Site : {c.site}. Adresse trouvée sur : {c.source_email}"),
                    contact_email=email, mode_candidature="email", statut="En file", score=70, niveau="N1",
                    justification="Candidature spontanée (entreprise ciblée par activité et localisation)."))
                created += 1
            s.add(c)
            s.commit()
    return created


def spontaneous_today() -> int:
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    with get_session() as s:
        return s.exec(select(func.count()).where(Offer.source == "spontanee", Offer.date_candidature >= start)).one()


def stats() -> dict:
    init()
    with get_session() as s:
        rows = dict(s.exec(select(Company.statut, func.count()).group_by(Company.statut)).all())
    return rows


def cleanup_out_of_zone() -> int:
    """Retire de la file les candidatures spontanées vers des sièges hors Île-de-France (pas encore envoyées)."""
    n = 0
    with get_session() as s:
        for o in s.exec(select(Offer).where(Offer.source == "spontanee", Offer.statut == "En file",
                                            Offer.departement.not_in(deps()))).all():
            o.statut, o.notes = "Ignorée", (o.notes + "\nSiège hors Île-de-France.").strip()
            s.add(o)
            n += 1
        s.commit()
    return n


def _reset_errors_once() -> None:
    """Les recherches en « erreur » venaient surtout de la limite Claude : on leur redonne leur chance (une fois)."""
    from .config import save_settings
    if env("SPONT_RESET_V1", "") == "1":
        return
    with get_session() as s:
        for c in s.exec(select(Company).where(Company.statut == "erreur")).all():
            c.statut, c.essais = "nouvelle", 0
            s.add(c)
        s.commit()
    save_settings({"SPONT_RESET_V1": "1"})


def job() -> None:
    """Tâche planifiée : garder un stock d'entreprises et en enrichir quelques-unes."""
    if env("SPONT_AUTO", "1") != "1" or not naf_codes() or _metier() == "Candidature":
        return
    init()
    _reset_errors_once()
    cleanup_out_of_zone()
    with get_session() as s:
        stock = s.exec(select(func.count()).select_from(Company).where(Company.statut == "nouvelle")).one()
        ready = s.exec(select(func.count()).where(Offer.source == "spontanee", Offer.statut == "En file")).one()
    if stock < 50:
        fetch_companies()
    from .llm import available, claude_cli, quota_blocked
    # la recherche d'adresses de recrutement demande Claude Code (recherche web) : sans IA, on s'abstient
    if ready < env_int("SPONT_MAX_DAY", 30) and not quota_blocked() and available() and claude_cli():
        enrich(2)
