"""Collecte → déduplication → pré-filtre → scoring → statut."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime

from sqlmodel import select

from .config import load_criteria
from .connectors import all_connectors, dedup_key
from .db import Offer, RunLog, get_session
from .notify import telegram
from .profile import load_profile, profile_summary
from .scoring import build_system, decide_status, prefilter, score_offer

log = logging.getLogger(__name__)
_lock = threading.Lock()
state = {"running": False, "etape": "", "progress": ""}


def refilter_queue() -> int:
    """Applique les critères actuels (mots exclus, entreprises écartées) aux offres déjà en file."""
    criteria = load_criteria()
    n = 0
    with get_session() as s:
        for o in s.exec(select(Offer).where(Offer.statut.in_(["Trouvée", "À valider", "En file"]))).all():
            keep, reason = prefilter(o.titre, o.entreprise, criteria)
            if not keep:
                o.statut, o.justification = "Ignorée", f"Pré-filtre : {reason}"
                s.add(o)
                n += 1
        s.commit()
    if n:
        log.info("Offres retirées de la file (critères actuels) : %s", n)
    return n


def _seen_path():
    from .config import DATA_DIR
    return DATA_DIR / "offres_vues.json"


def _load_seen() -> dict:
    try:
        return json.loads(_seen_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_seen(data: dict) -> None:
    try:
        _seen_path().write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def collect(days: int = 1, connectors=None) -> RunLog:
    """Récupère les offres de toutes les sources actives et les enregistre (sans doublon)."""
    criteria = load_criteria()
    run = RunLog()
    connectors = connectors if connectors is not None else [c for c in all_connectors() if c.enabled()]
    if not connectors:
        run.erreurs = "Aucune source configurée (clés France Travail / Adzuna manquantes dans .env).\n"
    with get_session() as s:
        known = set(s.exec(select(Offer.dedup_key)).all())
        seen_all = _load_seen()
        for conn in connectors:
            if hasattr(conn, "known_ids"):
                # offres déjà enregistrées + offres déjà lues (même écartées comme doublons d'une autre source) :
                # on ne retélécharge plus leur fiche à chaque collecte
                conn.known_ids = set(s.exec(select(Offer.source_id).where(Offer.source == conn.name)).all()) | \
                    set(seen_all.get(conn.name, []))
            vus_ici: list[str] = []
            if hasattr(conn, "title_filter"):
                conn.title_filter = lambda t, c=criteria: prefilter(t, "", c)[0]
            state["etape"] = f"Collecte {conn.name}"
            lus, neuves = 0, run.nouvelles
            try:
                for raw in conn.search(criteria, days):
                    run.trouvees += 1
                    lus += 1
                    vus_ici.append(str(raw.source_id))
                    key = dedup_key(raw)
                    if key in known:
                        continue
                    known.add(key)
                    keep, reason = prefilter(raw.titre, raw.entreprise, criteria)
                    offer = Offer(
                        source=raw.source, source_id=raw.source_id, dedup_key=key, titre=raw.titre,
                        entreprise=raw.entreprise, lieu=raw.lieu, departement=raw.departement,
                        contrat=raw.contrat, salaire=raw.salaire, url=raw.url, description=raw.description,
                        date_publication=raw.date_publication, teletravail=raw.teletravail, contact_email=raw.contact_email,
                        mode_candidature=raw.extra.get("mode_candidature", "email" if raw.contact_email else ""),
                        url_candidature=raw.extra.get("url_candidature", ""),
                        statut="Trouvée" if keep else "Ignorée", justification="" if keep else f"Pré-filtre : {reason}",
                    )
                    s.add(offer)
                    run.nouvelles += 1
                    # enregistrement immédiat : ne pas garder la base verrouillée pendant le téléchargement des
                    # offres suivantes (sinon les envois et la lecture des e-mails échouent : « database is locked »)
                    s.commit()
                    if run.nouvelles % 10 == 0:
                        state["progress"] = f"{run.nouvelles} nouvelles offres"
            except Exception as e:  # une source en panne ne bloque pas les autres
                log.exception("Erreur %s", conn.name)
                run.erreurs += f"{conn.name} : {e}\n"
            log.info("Collecte %s : %s offres lues, %s nouvelles", conn.name, lus, run.nouvelles - neuves)
            if vus_ici and hasattr(conn, "known_ids"):
                seen_all[conn.name] = (seen_all.get(conn.name, []) + vus_ici)[-30000:]
                _save_seen(seen_all)
            for line in run.erreurs.splitlines():
                if line.startswith(conn.name + " :"):
                    from . import bugs
                    bugs.record("collecte", line, site=conn.name)
            if lus == 0 and (getattr(conn, "pages_ok", None) == 0 or getattr(conn, "details_ko", 0) >= 3):
                run.erreurs += f"{conn.name} : aucune offre lue (site indisponible ou page modifiée)\n"
        s.commit()
    return run


def _apply_score(o: Offer, res: dict, criteria: dict) -> None:
    o.score = int(res.get("score", 0))
    o.niveau = res.get("niveau", "")
    if res.get("contrat") and res["contrat"] != "Inconnu":
        o.contrat = res["contrat"]
    o.justification = res.get("justification", "")
    o.points_forts = json.dumps(res.get("points_forts", []), ensure_ascii=False)
    o.red_flags = json.dumps(res.get("red_flags", []), ensure_ascii=False)
    o.statut = decide_status(res, criteria)
    o.maj_le = datetime.now()


def queue_without_scoring() -> int:
    """Mode « envoi direct » : toutes les offres collectées (déjà filtrées sur l'intitulé) passent en file."""
    n = 0
    with get_session() as s:
        for o in s.exec(select(Offer).where(Offer.statut == "Trouvée")).all():
            o.statut, o.niveau = "En file", o.niveau or "N1"
            o.justification = o.justification or "Envoi direct (tri par Claude désactivé)."
            o.maj_le = datetime.now()
            s.add(o)
            n += 1
        s.commit()
    return n


def score_pending(limit: int = 600, scorer=None, batch_size: int = 10) -> tuple[int, int]:
    """Score les offres « Trouvée » (par lots de 10 pour aller vite). Renvoie (scorées, mises en file)."""
    from .config import env as _env
    from .scoring import score_batch

    from .llm import available
    if scorer is None and (_env("SKIP_SCORING", "0") == "1" or not available()):
        # sans IA : filtres par règles (intitulé, mots exclus, zone…) puis mise en file directe
        n = queue_without_scoring()
        return n, n

    criteria = load_criteria()
    profile = load_profile()
    if not profile.get("cv_texte") and scorer is None:
        raise RuntimeError("Importe d'abord ton CV (onglet Profil).")
    system = build_system(profile_summary(profile), criteria)
    scored = queued = 0
    with get_session() as s:
        offers = s.exec(select(Offer).where(Offer.statut == "Trouvée")
                        .order_by(Offer.date_publication.desc()).limit(limit)).all()
        for start in range(0, len(offers), batch_size):
            chunk = offers[start:start + batch_size]
            state["etape"] = "Analyse des offres"
            state["progress"] = f"{min(start + batch_size, len(offers))}/{len(offers)}"
            results: dict[int, dict] = {}
            if scorer is not None:
                for i, o in enumerate(chunk):
                    try:
                        results[i] = scorer(o)
                    except Exception as e:
                        log.warning("Scoring %s : %s", o.id, e)
            else:
                try:
                    results = score_batch(chunk, system)
                except Exception as e:
                    log.warning("Scoring par lot : %s — on passe offre par offre", e)
                    for i, o in enumerate(chunk):
                        try:
                            results[i] = score_offer(o, system)
                        except Exception as e2:
                            log.warning("Scoring %s : %s", o.id, e2)
            for i, o in enumerate(chunk):
                if i not in results:
                    continue
                _apply_score(o, results[i], criteria)
                scored += 1
                queued += o.statut == "En file"
                s.add(o)
            s.commit()
    return scored, queued


def run_all(days: int = 1) -> dict:
    if not _lock.acquire(blocking=False):
        return {"ok": False, "message": "Une collecte est déjà en cours."}
    state["running"] = True
    try:
        run = collect(days)
        try:
            run.scorees, run.en_file = score_pending()
        except Exception as e:
            run.erreurs += f"Scoring : {e}\n"
        run.fin = datetime.now()
        with get_session() as s:
            s.add(run)
            s.commit()
            s.refresh(run)
        msg = (
            f"<b>JobPilot</b> — collecte terminée\n"
            f"Offres vues : {run.trouvees}\nNouvelles : {run.nouvelles}\n"
            f"Analysées : {run.scorees}\nPrêtes à envoyer : {run.en_file}"
        )
        if run.erreurs:
            msg += f"\n⚠️ {run.erreurs[:300]}"
        telegram(msg)
        return {"ok": True, "run": run.model_dump(mode="json")}
    finally:
        state.update(running=False, etape="", progress="")
        _lock.release()


def generate_letters(limit: int | None = None, generator=None) -> int:
    """Prépare lettre + e-mail + PDF pour les meilleures offres en file (priorité : offres avec e-mail de contact)."""
    from . import letters
    from .config import env, env_int
    from .llm import QuotaReached

    limit = limit or env_int("LETTERS_PER_RUN", 15)
    if env("LETTER_IA", "0") != "1" and generator is None:
        limit = max(limit, 100)  # lettres sans IA : instantanées
    profile = load_profile()
    if not (profile.get("cv_texte") or profile.get("experiences")) and generator is None:
        return 0
    if generator is None:
        # Par défaut : lettre rédigée par JobPilot à partir du CV (aucun appel à Claude).
        # Réglage LETTER_IA = 1 pour des lettres rédigées par Claude (consomme l'abonnement).
        from .llm import available as _ai
        use_ai = env("LETTER_IA", "0") == "1" and _ai()
        generator = (lambda o: letters.generate(o, profile)) if use_ai else (lambda o: letters.template(o, profile))
    done = 0
    with get_session() as s:
        offers = s.exec(select(Offer).where(Offer.statut == "En file", Offer.lettre == "")
                        .order_by((Offer.contact_email != "").desc(),
                                  ((Offer.mode_candidature == "francetravail")
                                   & Offer.source_id.op("GLOB")("*[A-Za-z]*")).desc(),
                                  Offer.score.desc(),
                                  Offer.date_publication.desc()).limit(limit)).all()
        for i, o in enumerate(offers, 1):
            state["etape"] = "Rédaction des lettres"
            state["progress"] = f"{i}/{len(offers)}"
            try:
                try:
                    res = generator(o)
                except QuotaReached:
                    # limite Claude atteinte : lettre de secours sans IA, les envois ne s'arrêtent pas
                    res = letters.template(o, profile)
                    o.historique += f"\n{datetime.now():%d/%m %H:%M} lettre standard (limite Claude atteinte)"
                o.email_objet, o.email_corps, o.lettre = res["objet"], res["email"], res["lettre"]
                o.lettre_courte = res.get("court", "")
                o.lettre_pdf = str(letters.build_pdf(o, profile, o.lettre, o.email_objet))
                o.lettre_le = datetime.now()
                if o.contact_email:
                    o.prochaine_action = "Envoi automatique par e-mail"
                elif o.mode_candidature == "francetravail":
                    o.prochaine_action = "Envoi automatique via France Travail"
                else:
                    o.prochaine_action = "Postuler sur le site du recruteur (lettre prête)"
                done += 1
            except Exception as e:
                log.warning("Lettre %s : %s", o.id, e)
                o.historique += f"\n{datetime.now():%d/%m %H:%M} lettre non générée : {e}"
            s.add(o)
            s.commit()
    state.update(etape="", progress="")
    return done


def fix_partner_offers() -> int:
    """Reclasse les offres partenaires (identifiant numérique) mal marquées « France Travail »."""
    from .connectors.france_travail_public import FranceTravailPublic

    with get_session() as s:
        ids = [(o.id, o.source_id) for o in s.exec(select(Offer).where(
            Offer.source == "france_travail", Offer.mode_candidature == "francetravail",
            Offer.statut.in_(["En file", "Action requise", "Trouvée"]))).all() if (o.source_id or "").isdigit()]
    if not ids:
        return 0
    ft, done = FranceTravailPublic(), 0
    for oid, ref in ids:
        try:
            c = ft.contact(ref)
        except Exception as e:
            log.warning("Reclassement %s : %s", ref, e)
            continue
        with get_session() as s:
            o = s.get(Offer, oid)
            if c["mode"] == "email":
                o.mode_candidature, o.contact_email = "email", c["email"]
                o.prochaine_action = "Envoi automatique par e-mail" if o.lettre else ""
            else:
                o.mode_candidature, o.url_candidature = "site", c["url"]
                o.prochaine_action = "Postuler sur le site du recruteur (lettre prête)" if o.lettre else ""
            if o.statut == "Action requise" and "France Travail" in (o.historique or "")[-300:]:
                o.statut = "En file"
            o.historique += f"\n{datetime.now():%d/%m %H:%M} offre partenaire : candidature via {c['mode']}"
            s.add(o)
            s.commit()
            done += 1
    log.info("Offres partenaires reclassées : %s", done)
    return done
