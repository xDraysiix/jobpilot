"""Serveur JobPilot : API + tableau de bord + planificateur."""
from __future__ import annotations

import csv
import re
import io
import logging
import os
import threading
from collections import Counter
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pathlib import Path
from sqlmodel import col, func, or_, select

from . import ft_apply, letters, llm, mailer, pipeline, site_apply, spontaneous
from .config import CV_PATH, ROOT, env, env_int, load_criteria, load_settings, save_criteria, save_settings
from .db import STATUTS, MailLog, Offer, RunLog, get_session, init_db
from .notify import telegram
from .profile import import_cv, load_profile, save_profile

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
for _noisy in ("httpx", "httpcore", "apscheduler", "apscheduler.scheduler", "apscheduler.executors.default"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)  # journal lisible et de taille raisonnable
# bruit sans conséquence : déconnexion d’un navigateur sous Windows, tâche périodique encore en cours
logging.getLogger("asyncio").setLevel(logging.CRITICAL)
logging.getLogger("apscheduler.scheduler").setLevel(logging.ERROR)
log = logging.getLogger("jobpilot")

app = FastAPI(title="JobPilot")


_PUBLIC_ICONS = ("/icon.png", "/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
                 "/icon-192.png", "/icon-512.png")
_MOBILE_GET = ("/m", "/api/home", "/api/entretiens", "/manifest.webmanifest", "/icon.png", "/favicon.ico", "/api/mobile/ping")


@app.middleware("http")
async def _local_only(request, call_next):
    """Seule l'interface de JobPilot peut lui donner des ordres : un autre site ouvert dans le navigateur
    ne doit pas pouvoir lancer une action (requête « cross-site ») ni passer par un faux nom de domaine.
    Depuis un téléphone du même réseau Wi-Fi (option « Suivre sur mon téléphone »), seul le suivi et le bouton
    pause sont accessibles, et seulement avec le code secret du QR code."""
    import hmac
    from fastapi.responses import HTMLResponse, JSONResponse
    client = (request.client.host if request.client else "") or ""
    if request.method == "GET" and request.url.path in _PUBLIC_ICONS:
        return await call_next(request)  # l'iPhone télécharge l'icône sans le code secret : elle reste publique
    if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
        token, from_query = request.query_params.get("t"), True
        if not token:  # Safari (iPhone) ne garde pas toujours les cookies d'une adresse IP : la page envoie le code elle-même
            token, from_query = request.headers.get("x-jp-token"), False
        if not token:
            token, from_query = request.cookies.get("jp_t"), False
        secret = env("MOBILE_TOKEN", "")
        if env("MOBILE_ACCESS", "0") != "1" or not secret or not token or not hmac.compare_digest(token, secret):
            return HTMLResponse("<h2 style='font-family:sans-serif'>Accès refusé</h2><p style='font-family:sans-serif'>"
                                "Scanne le QR code affiché dans JobPilot (Paramètres → Réglages → Sur mon téléphone).</p>",
                                status_code=403)
        path = request.url.path
        allowed = (request.method == "GET" and (path in _MOBILE_GET or path == "/")) or \
                  (request.method == "POST" and path == "/api/pause")
        if not allowed:
            return JSONResponse({"detail": "non disponible sur le téléphone"}, status_code=403)
        if request.method == "POST":
            origin = request.headers.get("origin") or ""
            if origin and origin.split("://")[-1] != request.headers.get("host", ""):
                return JSONResponse({"detail": "accès refusé"}, status_code=403)
        if path == "/":
            from fastapi.responses import RedirectResponse
            return RedirectResponse("/m")
        resp = await call_next(request)
        if from_query:
            resp.set_cookie("jp_t", token, max_age=3600 * 24 * 365, httponly=True, samesite="strict")
        return resp
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host not in ("localhost", "127.0.0.1", "testserver", ""):
        return JSONResponse({"detail": "accès refusé"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or ""
        if origin and not re.match(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$", origin):
            return JSONResponse({"detail": "accès refusé"}, status_code=403)
        site = request.headers.get("sec-fetch-site") or ""
        if site and site not in ("same-origin", "none"):
            return JSONResponse({"detail": "accès refusé"}, status_code=403)
    return await call_next(request)


STATIC = ROOT / "app" / "static"
scheduler = BackgroundScheduler(timezone="Europe/Paris")


_PAUSABLE = {"pipeline.run_all", "mailer.send_next", "site_apply.apply_next", "ft_apply.apply_next", "spontaneous.job",
             "mailer.send_followups", "main._letters_job"}


def paused() -> bool:
    return env("PAUSED", "0") == "1"


def _safe(fn, *a, **kw):
    from . import activity
    name = f"{getattr(fn, '__module__', '').split('.')[-1]}.{getattr(fn, '__name__', fn)}"
    if paused() and name in _PAUSABLE:
        return None
    label = activity.LABELS.get(name)
    if label:
        activity.set(label)
    try:
        res = fn(*a, **kw)
        if isinstance(res, dict) and res.get("message") and res.get("message") not in ("rien à envoyer",):
            log.info("%s → %s", name, res.get("message"))
        return res
    except Exception as e:  # une tâche planifiée ne doit jamais planter le serveur
        log.exception("%s : %s", name, e)
        import traceback
        from . import bugs
        bugs.record("tache", f"{type(e).__name__} : {e}", site=name,
                    details="".join(traceback.format_exception(e)[-6:]))
    finally:
        if label:
            activity.clear(label)


_letters_lock = threading.Lock()


def _letters_job():
    if paused():
        return
    if env("SKIP_SCORING", "0") == "1":
        _safe(pipeline.queue_without_scoring)  # les offres collectées partent en file au fil de la collecte
    if not _letters_lock.acquire(blocking=False):
        return  # une rédaction est déjà en cours
    try:
        _safe(pipeline.generate_letters)
    finally:
        _letters_lock.release()


def recap() -> None:
    with get_session() as s:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        sent = s.exec(select(func.count()).select_from(MailLog).where(MailLog.sens == "envoye", MailLog.type == "candidature", MailLog.date >= today)).one()
        replies = s.exec(select(MailLog).where(MailLog.sens == "recu", MailLog.date >= today)).all()
        site = s.exec(select(func.count()).where(Offer.statut == "En file", Offer.lettre != "", Offer.contact_email == "")).one()
        todo = s.exec(select(func.count()).where(Offer.statut == "Action requise")).one()
    lines = [f"<b>JobPilot — récap du jour</b>", f"📤 Candidatures par e-mail : {sent} (quota {mailer.daily_quota()})",
             f"🏛️ Candidatures France Travail : {ft_apply.sent_today()}",
             f"📩 Réponses reçues : {len(replies)}"]
    lines += [f"  • {r.categorie} — {r.resume}" for r in replies[:8]]
    lines += [f"🌐 Lettres prêtes à déposer sur les sites : {site}", f"⚠️ Actions requises : {todo}"]
    telegram("\n".join(lines))


def schedule_jobs() -> None:
    for job in scheduler.get_jobs():
        job.remove()
    for t in env("COLLECT_TIMES").split(","):
        if ":" in t:
            h, m = t.strip().split(":")
            scheduler.add_job(_safe, "cron", args=[pipeline.run_all], kwargs={"days": 1}, hour=int(h), minute=int(m),
                              id=f"collect-{h}{m}", replace_existing=True)
    scheduler.add_job(_letters_job, "interval", minutes=8, id="letters", replace_existing=True, max_instances=1)
    scheduler.add_job(_safe, "interval", args=[mailer.send_next], minutes=6, jitter=120, id="send", replace_existing=True)
    from . import telegram_bot
    scheduler.add_job(_safe, "interval", args=[telegram_bot.poll], minutes=1, id="telegram", replace_existing=True,
                      max_instances=1, coalesce=True)
    scheduler.add_job(_safe, "interval", args=[mailer.check_inbox], minutes=30, id="inbox", replace_existing=True)
    scheduler.add_job(_safe, "interval", args=[site_apply.apply_next], minutes=2, jitter=20, id="site_apply",
                      replace_existing=True, max_instances=1)
    scheduler.add_job(_safe, "interval", args=[spontaneous.job], minutes=20, id="spontaneous",
                      replace_existing=True, max_instances=1)
    scheduler.add_job(_safe, "interval", args=[ft_apply.apply_next], minutes=max(3, env_int("FT_INTERVAL_MIN", 4)), jitter=60,
                      id="ft_apply", replace_existing=True, max_instances=1)
    scheduler.add_job(_safe, "cron", args=[mailer.send_followups], hour=10, minute=7, id="followups", replace_existing=True)
    scheduler.add_job(_safe, "cron", args=[ft_apply.sync_candidatures], hour="9,13,17,21", minute=23,
                      id="ft_candidatures", replace_existing=True)
    from .db import backup_now as _bk
    scheduler.add_job(_safe, "cron", args=[_bk], hour=3, minute=41, id="backup", replace_existing=True)
    from . import health as _health
    scheduler.add_job(_safe, "cron", args=[_health.nightly], hour=5, minute=13, id="health", replace_existing=True)
    rh, rm = env("RECAP_TIME").split(":")
    scheduler.add_job(_safe, "cron", args=[recap], hour=int(rh), minute=int(rm), id="recap", replace_existing=True)


@app.on_event("startup")
def startup() -> None:
    init_db()
    spontaneous.init()
    _safe(spontaneous.cleanup_out_of_zone)
    if env("SKIP_SCORING", "1") == "1":
        _safe(pipeline.queue_without_scoring)
    schedule_jobs()
    scheduler.add_job(_safe, args=[pipeline.fix_partner_offers], id="fix_partner", replace_existing=True)
    from . import site_apply as _sa
    _safe(_sa.requeue_once)
    _safe(mailer.fix_html_replies)
    _safe(pipeline.refilter_queue)
    from . import bugs as _bugs
    _safe(_bugs.purge_fixed_once)
    from . import dedup as _dd
    n_restored = _safe(_dd.restore_wrongly_ignored)
    if n_restored:
        log.info("Offres remises en file (cabinets de recrutement / nom masqué) : %s", n_restored)
    # rattrapage : première installation, ou PC éteint pendant les heures de collecte
    scheduler.add_job(_catch_up_collect, "date", run_date=datetime.now() + timedelta(seconds=60), id="catch_up",
                      replace_existing=True)
    scheduler.start()
    log.info("Tâches planifiées : collectes %s, lettres, envois, lecture des réponses, relances, récap", env("COLLECT_TIMES"))


def _has_jobs_titles() -> bool:
    try:
        return any(t for l in (load_criteria().get("titres") or {}).values() for t in (l or []))
    except Exception:
        return False


def _catch_up_collect() -> None:
    """Lance une recherche d'offres si aucune n'a été faite depuis 3 heures (ou jamais)."""
    if paused() or pipeline.state["running"] or not _has_jobs_titles():
        return
    with get_session() as s:
        last = s.exec(select(RunLog).order_by(RunLog.debut.desc())).first()
        nb = s.exec(select(func.count()).select_from(Offer)).one()
    if last is None or nb == 0 or last.debut < datetime.now() - timedelta(hours=3):
        log.info("Recherche d'offres de rattrapage (dernière : %s)", last.debut if last else "jamais")
        threading.Thread(target=_safe, args=[pipeline.run_all], kwargs={"days": 7 if nb == 0 else 2}, daemon=True).start()


@app.on_event("shutdown")
def shutdown() -> None:
    scheduler.shutdown(wait=False)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(STATIC / "favicon.ico")


@app.get("/icon.png")
def icon():
    return FileResponse(STATIC / "icon.png")


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def apple_icon():
    return FileResponse(STATIC / "apple-touch-icon.png", headers={"Cache-Control": "max-age=86400"})


@app.get("/icon-192.png")
def icon192():
    return FileResponse(STATIC / "icon-192.png")


@app.get("/icon-512.png")
def icon512():
    return FileResponse(STATIC / "icon-512.png")


@app.post("/api/quit")
def quit_app():
    """Arrête complètement JobPilot (les tâches automatiques s'arrêtent aussi)."""
    import os
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return {"ok": True}


# ---------- Offres ----------
_ENVOYEES = ["Postulé", "Vu", "Entretien planifié", "Test", "Refusé", "Proposition", "Accepté", "Sans réponse", "Relancé"]
_ATTENTE = ["Trouvée", "À valider", "En file", "Échec envoi"]


def _ou(o) -> str:
    """Où la candidature est partie, en clair : « France Travail », « E-mail → rh@… », « Site : welcometothejungle.com »."""
    from urllib.parse import urlparse
    canal = o.canal or ""
    if canal == "E-mail" or (not canal and o.contact_email and o.date_candidature):
        return "E-mail" + (f" → {o.contact_email}" if o.contact_email else "")
    if canal == "France Travail":
        return "France Travail"
    host = (urlparse(o.url_candidature or o.url or "").hostname or "").removeprefix("www.")
    if canal == "Site recruteur" or host:
        return "Site " + host if host else "Site du recruteur"
    return canal or "—"


@app.get("/api/offers")
def list_offers(statut: str = "", q: str = "", contrat: str = "", source: str = "",
                min_score: int = 0, limit: int = 200, offset: int = 0, tri: str = "score", prete: str = "",
                vue: str = ""):
    with get_session() as s:
        stmt = select(Offer)
        if vue == "envoyees":
            stmt = stmt.where(or_(col(Offer.statut).in_(_ENVOYEES),
                                  (Offer.date_candidature.is_not(None)) & (Offer.statut != "Ignorée")))
            tri = "candidature"
        elif vue == "attente":
            stmt = stmt.where(col(Offer.statut).in_(_ATTENTE))
        elif vue == "main":
            stmt = stmt.where(Offer.statut == "Action requise")
            tri = tri if tri != "score" else "maj"
        if prete == "site":
            stmt = stmt.where(Offer.statut == "En file", Offer.lettre != "", Offer.contact_email == "")
        elif prete == "email":
            stmt = stmt.where(Offer.statut == "En file", Offer.lettre != "", Offer.contact_email != "")
        if statut:
            stmt = stmt.where(col(Offer.statut).in_(statut.split(",")))
        elif vue in ("", "toutes"):
            stmt = stmt.where(Offer.statut != "Ignorée")
        if contrat:
            stmt = stmt.where(Offer.contrat == contrat)
        if source:
            stmt = stmt.where(Offer.source == source)
        if min_score:
            stmt = stmt.where(Offer.score >= min_score)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(or_(col(Offer.titre).ilike(like), col(Offer.entreprise).ilike(like), col(Offer.lieu).ilike(like)))
        total = s.exec(select(func.count()).select_from(stmt.subquery())).one()
        order = {"score": col(Offer.score).desc(), "date": col(Offer.date_publication).desc(),
                 "maj": col(Offer.maj_le).desc(),
                 "candidature": col(Offer.date_candidature).desc()}.get(tri, col(Offer.score).desc())
        rows = s.exec(stmt.order_by(order, col(Offer.maj_le).desc()).offset(offset).limit(limit)).all()
        items = []
        reps = {}
        if vue == "envoyees" and rows:
            ids = [r.id for r in rows]
            humain = {"refus", "entretien", "test", "proposition", "demande_info"}
            for m in s.exec(select(MailLog).where(MailLog.sens == "recu", col(MailLog.offer_id).in_(ids))
                            .order_by(col(MailLog.date))).all():
                prev = reps.get(m.offer_id)
                # la réponse d'une personne passe avant un accusé automatique, même plus ancien
                if prev is None or m.categorie in humain or prev.categorie not in humain:
                    reps[m.offer_id] = m
        for r in rows:
            d = r.model_dump(mode="json", exclude={"description", "lettre", "email_corps", "historique"})
            d["ou"] = _ou(r)
            m = reps.get(r.id)
            if m:
                d["reponse"] = {"date": m.date.isoformat(), "categorie": m.categorie, "resume": m.resume or m.objet,
                                "entretien_le": m.entretien_le,
                                "humain": m.categorie in ("refus", "entretien", "test", "proposition", "demande_info")}
            items.append(d)
        counts = {}
        if vue:
            for k, cond in (("envoyees", or_(col(Offer.statut).in_(_ENVOYEES),
                                              (Offer.date_candidature.is_not(None)) & (Offer.statut != "Ignorée"))),
                            ("attente", col(Offer.statut).in_(_ATTENTE)),
                            ("main", Offer.statut == "Action requise"),
                            ("toutes", Offer.statut != "Ignorée")):
                counts[k] = s.exec(select(func.count()).select_from(Offer).where(cond)).one()
        return {"total": total, "items": items, "compteurs": counts}


@app.get("/api/offers/{offer_id}")
def get_offer(offer_id: int):
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o:
            raise HTTPException(404)
        return o.model_dump(mode="json")


@app.patch("/api/offers/{offer_id}")
def update_offer(offer_id: int, data: dict = Body(...)):
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o:
            raise HTTPException(404)
        if "statut" in data:
            if data["statut"] not in STATUTS:
                raise HTTPException(400, "Statut inconnu")
            o.statut = data["statut"]
            if data["statut"] == "Postulé" and not o.date_candidature:
                o.date_candidature = datetime.now()
        for k in ("notes", "canal", "prochaine_action"):
            if k in data:
                setattr(o, k, data[k])
        o.maj_le = datetime.now()
        s.add(o)
        s.commit()
        return {"ok": True}


@app.get("/api/stats")
def stats():
    with get_session() as s:
        par_statut = dict(s.exec(select(Offer.statut, func.count()).group_by(Offer.statut)).all())
        par_source = dict(s.exec(select(Offer.source, func.count()).where(Offer.statut != "Ignorée").group_by(Offer.source)).all())
        par_contrat = dict(s.exec(select(Offer.contrat, func.count()).where(Offer.statut.in_(["En file", "À valider"])).group_by(Offer.contrat)).all())
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        nouvelles_jour = s.exec(select(func.count()).where(Offer.cree_le >= today)).one()
        postulees = s.exec(select(Offer.date_candidature).where(Offer.date_candidature.is_not(None))).all()
        jours = Counter(d.date().isoformat() for d in postulees if d and d >= today - timedelta(days=13))
        reponses = sum(par_statut.get(k, 0) for k in ("Vu", "Entretien planifié", "Test", "Refusé", "Proposition", "Accepté"))
        envoyees = len(postulees)
        last = s.exec(select(RunLog).order_by(col(RunLog.id).desc()).limit(1)).first()
        return {
            "par_statut": par_statut, "par_source": par_source, "par_contrat": par_contrat,
            "nouvelles_aujourdhui": nouvelles_jour, "envoyees": envoyees,
            "taux_reponse": round(100 * reponses / envoyees, 1) if envoyees else None,
            "entretiens": par_statut.get("Entretien planifié", 0),
            "candidatures_14j": [{"jour": (today - timedelta(days=i)).date().isoformat(),
                                  "n": jours.get((today - timedelta(days=i)).date().isoformat(), 0)} for i in range(13, -1, -1)],
            "derniere_collecte": last.model_dump(mode="json") if last else None,
            "envoyees_aujourdhui": mailer.sent_today(), "quota_jour": mailer.daily_quota(),
            "ft_aujourdhui": ft_apply.sent_today(), "ft_quota": ft_apply.daily_quota(),
            "ft_pause": ft_apply.paused_until().strftime("%H:%M") if ft_apply.paused_until() else "",
            "site_aujourdhui": site_apply.sent_today(), "site_quota": env_int("SITE_MAX_DAY", 30),
            "spont_aujourdhui": spontaneous.spontaneous_today(), "spont_quota": env_int("SPONT_MAX_DAY", 30),
            "spont_entreprises": spontaneous.stats(),
            "pretes_ft": s.exec(select(func.count()).where(Offer.statut == "En file", Offer.lettre != "", Offer.mode_candidature == "francetravail")).one(),
            "lettres_pretes_email": s.exec(select(func.count()).where(Offer.statut == "En file", Offer.lettre != "", Offer.contact_email != "")).one(),
            "lettres_pretes_site": s.exec(select(func.count()).where(Offer.statut == "En file", Offer.lettre != "", Offer.contact_email == "")).one(),
            "statuts": STATUTS,
        }


@app.get("/api/export.csv")
def export_csv():
    with get_session() as s:
        rows = s.exec(select(Offer).where(Offer.statut != "Ignorée").order_by(col(Offer.score).desc())).all()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    cols = ["entreprise", "titre", "lieu", "contrat", "salaire", "source", "score", "niveau", "statut",
            "date_publication", "date_candidature", "prochaine_action", "url", "notes"]
    w.writerow(cols)
    for r in rows:
        w.writerow([getattr(r, c) if getattr(r, c) is not None else "" for c in cols])
    data = "﻿" + buf.getvalue()  # BOM pour Excel
    return StreamingResponse(iter([data]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=jobpilot.csv"})


# ---------- Collecte ----------
@app.post("/api/run")
def run(days: int = 1):
    if pipeline.state["running"]:
        return {"ok": False, "message": "Une collecte est déjà en cours."}
    threading.Thread(target=pipeline.run_all, kwargs={"days": days}, daemon=True).start()
    return {"ok": True, "message": "Collecte lancée."}


@app.post("/api/rescore")
def rescore():
    """Remet les offres « Ignorée » par le scoring (pas par le pré-filtre) et « À valider » dans la file de scoring."""
    with get_session() as s:
        offers = s.exec(select(Offer).where(col(Offer.statut).in_(["À valider", "En file", "Ignorée"]),
                                            Offer.score.is_not(None))).all()
        for o in offers:
            o.statut = "Trouvée"
            s.add(o)
        s.commit()
    threading.Thread(target=pipeline.score_pending, kwargs={"limit": 5000}, daemon=True).start()
    return {"ok": True, "message": f"{len(offers)} offres à réanalyser."}


@app.get("/api/state")
def run_state():
    return pipeline.state


# ---------- Profil & critères ----------
@app.get("/api/profile")
def get_profile():
    p = load_profile()
    p.pop("cv_texte", None)
    p["cv_importe"] = bool(load_profile().get("cv_texte"))
    return p


@app.put("/api/profile")
def put_profile(data: dict = Body(...), verifie: int = 0):
    current = load_profile()
    data.pop("cv_importe", None)
    data["cv_texte"] = current.get("cv_texte", "")
    save_profile(data)
    if verifie and data.get("identite", {}).get("prenom") and data.get("identite", {}).get("nom"):
        save_settings({"PROFILE_OK": "1"})  # la personne a relu et enregistré son profil
    return {"ok": True}


@app.get("/api/cvs")
def cvs_list():
    """Les CV supplémentaires, chacun avec son domaine (le CV principal reste celui du profil)."""
    from . import cvs
    return cvs.listing()


@app.post("/api/cvs")
async def cvs_add(file: UploadFile = File(...), domaine: str = Form(""), nom: str = Form("")):
    from . import cvs
    try:
        cv_id = cvs.add(await file.read(), domaine, nom or Path(file.filename or "").stem)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "id": cv_id}


@app.put("/api/cvs/{cv_id}")
def cvs_update(cv_id: str, data: dict = Body(...)):
    from . import cvs
    try:
        cvs.update(cv_id, domaine=data.get("domaine"), nom=data.get("nom"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/cvs/{cv_id}")
def cvs_delete(cv_id: str):
    from . import cvs
    try:
        cvs.remove(cv_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/cvs/{cv_id}.pdf")
def cvs_file(cv_id: str):
    from . import cvs
    try:
        p = cvs.path_for(cvs._clean_id(cv_id))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not p.exists():
        raise HTTPException(404, "CV introuvable")
    return FileResponse(p, media_type="application/pdf")


@app.get("/api/cvs/essai")
def cvs_essai(titre: str = ""):
    """Quel CV serait joint pour cet intitulé d'offre ?"""
    from . import cvs
    it = cvs.choose(titre)
    return {"cv": it["nom"] if it else "CV principal", "id": it["id"] if it else None}


@app.post("/api/profile/cv")
async def upload_cv(file: UploadFile = File(...)):
    content = await file.read()
    save_settings({"PROFILE_OK": "0"})  # profil relu par une machine : à faire vérifier par la personne
    try:
        p = import_cv(content)
    except Exception as e:
        raise HTTPException(400, str(e))
    p.pop("cv_texte", None)
    return p


@app.get("/api/criteria")
def get_criteria():
    return load_criteria()


@app.put("/api/criteria")
def put_criteria(data: dict = Body(...)):
    save_criteria(data)
    n = pipeline.refilter_queue()  # les nouveaux mots exclus s'appliquent tout de suite à la file
    return {"ok": True, "retirees": n}


# ---------- Candidature (phase 2) ----------
@app.post("/api/offers/{offer_id}/letter")
def make_letter(offer_id: int):
    profile = load_profile()
    if not profile.get("cv_texte"):
        raise HTTPException(400, "Importe d'abord ton CV.")
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o:
            raise HTTPException(404)
        try:
            res = letters.generate(o, profile)
        except Exception as e:
            raise HTTPException(400, str(e)[:300])
        o.email_objet, o.email_corps, o.lettre = res["objet"], res["email"], res["lettre"]
        o.lettre_courte = res.get("court", "")
        o.lettre_pdf = str(letters.build_pdf(o, profile, o.lettre, o.email_objet))
        o.lettre_le = datetime.now()
        if o.statut in ("Trouvée", "À valider", "Ignorée"):
            o.statut = "En file"
        s.add(o)
        s.commit()
        return {"ok": True}


@app.put("/api/offers/{offer_id}/letter")
def edit_letter(offer_id: int, data: dict = Body(...)):
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o:
            raise HTTPException(404)
        for k in ("email_objet", "email_corps", "lettre", "lettre_courte", "contact_email"):
            if k in data:
                setattr(o, k, data[k].strip())
        if o.lettre:
            o.lettre_pdf = str(letters.build_pdf(o, load_profile(), o.lettre, o.email_objet))
        s.add(o)
        s.commit()
        return {"ok": True}


@app.get("/api/offers/{offer_id}/letter.pdf")
def letter_pdf(offer_id: int):
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o or not o.lettre_pdf or not Path(o.lettre_pdf).exists():
            raise HTTPException(404, "Pas de lettre")
        return FileResponse(o.lettre_pdf, media_type="application/pdf", filename=f"lettre_{offer_id}.pdf")


@app.post("/api/offers/{offer_id}/send")
def send_now(offer_id: int):
    return mailer.send_application(offer_id, force_window=True)


@app.post("/api/offers/{offer_id}/applied")
def mark_applied(offer_id: int, canal: str = "Site"):
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o:
            raise HTTPException(404)
        now = datetime.now()
        o.statut, o.canal, o.date_candidature, o.maj_le = "Postulé", canal, now, now
        o.historique += f"\n{now:%d/%m %H:%M} candidature déposée sur le site"
        s.add(o)
        s.commit()
    return {"ok": True}


@app.post("/api/letters/run")
def letters_run():
    threading.Thread(target=_letters_job, daemon=True).start()
    return {"ok": True, "message": "Rédaction des lettres lancée."}


@app.post("/api/inbox/check")
def inbox_check():
    try:
        n = mailer.check_inbox(days=7)
    except Exception as e:
        raise HTTPException(400, str(e)[:300])
    return {"ok": True, "message": f"{n} réponse(s) rattachée(s) à tes candidatures."}


# ---------- Réglages ----------
SECRET_KEYS = {"FT_PASSWORD", "HELLOWORK_PASSWORD", "EMAIL_APP_PASSWORD", "FRANCE_TRAVAIL_CLIENT_SECRET", "ADZUNA_APP_KEY", "ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN"}
SETTING_KEYS = ["EMAIL_ADDRESS", "EMAIL_APP_PASSWORD", "SMTP_HOST", "SMTP_PORT", "IMAP_HOST",
                "FRANCE_TRAVAIL_CLIENT_ID", "FRANCE_TRAVAIL_CLIENT_SECRET", "ADZUNA_APP_ID", "ADZUNA_APP_KEY",
                "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "LLM_BACKEND", "ANTHROPIC_API_KEY",
                "AUTO_SEND", "MAX_EMAILS_DAY", "RAMP_START", "RAMP_STEP", "SEND_HOURS", "SEND_WEEKDAYS_ONLY",
                "LETTERS_PER_RUN", "FOLLOWUP_DAYS", "COLLECT_TIMES", "RECAP_TIME",
                "FT_IDENTIFIANT", "FT_PASSWORD", "FT_AUTO", "FT_MAX_DAY", "FT_HEADLESS", "FT_INTERVAL_MIN", "FT_HOURS", "SPONT_AUTO", "SPONT_MAX_DAY", "SITE_AUTO", "SITE_MAX_DAY", "SKIP_SCORING", "HELLOWORK_AUTO", "METEOJOB_AUTO", "APEC_AUTO", "LETTER_IA", "SITE_AI_MAX_DAY", "SPONT_SEARCH_MAX_DAY", "HELLOWORK_EMAIL", "HELLOWORK_PASSWORD", "SITE_SKIP_DOMAINS", "SPONT_NAF", "SETUP_DONE", "UPDATE_URL", "PAUSED", "SEND_WEEKDAYS_ONLY", "FT_RAMP_START", "FT_RAMP_STEP", "TELEGRAM_EACH", "FT_SESSION_OK"]


@app.get("/api/settings")
def get_settings():
    out = {}
    for k in SETTING_KEYS:
        v = env(k)
        out[k] = ("••••••" + v[-3:] if v and len(v) > 6 else ("••••" if v else "")) if k in SECRET_KEYS else v
    return out


@app.put("/api/settings")
def put_settings(data: dict = Body(...)):
    clean = {k: v for k, v in data.items() if k in SETTING_KEYS and not str(v).startswith("••")}
    if clean.get("EMAIL_ADDRESS"):
        prov = mailer.provider_for(clean["EMAIL_ADDRESS"])
        if prov and not data.get("SMTP_HOST_MANUAL"):
            clean["SMTP_HOST"], clean["SMTP_PORT"], clean["IMAP_HOST"] = prov
    save_settings(clean)
    schedule_jobs()
    return {"ok": True}


@app.get("/api/setup-status")
def setup_status():
    return {
        "claude": llm.status(),
        "cv": CV_PATH.exists() and bool(load_profile().get("cv_texte")),
        "email": mailer.configured(),
        "france_travail": True,  # site public : aucune configuration
        "adzuna": bool(env("ADZUNA_APP_ID") and env("ADZUNA_APP_KEY")),
        "telegram": bool(env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID")),
        "ft_candidat": ft_apply.configured(),
    }


@app.post("/api/settings/test/{what}")
def test_setting(what: str):
    if what == "claude":
        return llm.test()
    if what == "email":
        return mailer.test_connection()
    if what == "ft_login":
        return ft_apply.test_login()
    if what == "ft_connect":
        return ft_apply.connect_interactive()
    if what == "sites_connect":
        from . import site_apply
        return site_apply.connect_sites()
    if what == "telegram":
        ok = telegram("✅ JobPilot est connecté à Telegram.")
        return {"ok": ok, "message": "Message envoyé sur Telegram." if ok else "Échec : vérifie le jeton et le chat id."}
    if what == "telegram_chat":
        import httpx
        tok = env("TELEGRAM_BOT_TOKEN")
        try:
            upd = httpx.get(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=15).json().get("result", [])
            chats = [u["message"]["chat"]["id"] for u in upd if "message" in u]
        except Exception as e:
            return {"ok": False, "message": str(e)[:200]}
        if not chats:
            return {"ok": False, "message": "Envoie d'abord un message (ex. « bonjour ») à ton bot dans Telegram, puis réessaie."}
        save_settings({"TELEGRAM_CHAT_ID": str(chats[-1])})
        telegram("✅ JobPilot est connecté à Telegram.")
        return {"ok": True, "message": "Chat trouvé et enregistré. Un message de test vient d'être envoyé."}
    if what in ("france_travail", "adzuna"):
        from .connectors import Adzuna, FranceTravailPublic
        try:
            if what == "france_travail":
                mot = next((t for l in (load_criteria().get("titres") or {}).values() for t in (l or [])), "emploi")
                n = len(FranceTravailPublic().search_ids(mot, 1, max_pages=2, lieux=None))
                return {"ok": n > 0, "message": f"Connexion OK : au moins {n} offres « {mot} » publiées depuis hier."
                        if n else "Aucune offre lue : le site de France Travail ne répond pas pour l'instant."}
            conn = Adzuna()
            if not conn.enabled():
                return {"ok": False, "message": "Identifiants manquants."}
            crit = load_criteria()
            n = sum(1 for _ in conn.search(crit, 1))
            return {"ok": True, "message": f"Connexion OK : {n} offres publiées depuis hier."}
        except Exception as e:
            return {"ok": False, "message": f"Erreur : {e}"[:300]}
    raise HTTPException(404)


@app.post("/api/offers/{offer_id}/apply_ft")
def apply_ft(offer_id: int, simulation: int = 0):
    try:
        return ft_apply.apply_offer(offer_id, dry_run=bool(simulation))
    except ft_apply.NeedsHuman as e:
        return {"ok": False, "message": str(e)}


@app.post("/api/offers/{offer_id}/apply_site")
def apply_site(offer_id: int, simulation: int = 0, sans_ia: int = 0):
    try:
        return site_apply.apply_offer(offer_id, dry_run=bool(simulation), sans_ia=bool(sans_ia))
    except Exception as e:
        return {"ok": False, "message": str(e)[:300]}


@app.get("/api/preuve/{name}")
def preuve(name: str):
    """Capture d'écran d'une candidature (dossier data/preuves) pour vérifier ce qui s'est passé."""
    from fastapi.responses import FileResponse
    path = ROOT / "data" / "preuves" / Path(name).name
    if not path.exists():
        return {"ok": False, "message": "capture introuvable"}
    return FileResponse(path)



# ---------------------------------------------------------------- assistant de démarrage
_ROLE_WORDS = {"assistant", "assistante", "responsable", "chef", "charge", "chargé", "chargée", "gestionnaire",
               "agent", "employe", "employé", "employée", "technicien", "technicienne", "junior", "senior", "confirme",
               "confirmé", "adjoint", "adjointe", "aide", "collaborateur", "collaboratrice", "general", "général",
               "generale", "générale", "unique", "stagiaire", "alternance", "alternant", "freelance", "mission",
               "manager", "directeur", "directrice", "operateur", "opérateur", "agent", "conseiller", "conseillère"}


def _required_words(metiers: list[str]) -> list[str]:
    """Mots qui doivent apparaître dans l'intitulé d'une offre (racines, pour accepter les variantes)."""
    import re as _re
    out = []
    for m in metiers:
        words = [w for w in _re.findall(r"[a-zàâçéèêëîïôûùüÿœ]+", m.lower()) if len(w) >= 4 and w not in _ROLE_WORDS
                 and w not in ("dans", "pour", "avec", "des")]
        for w in words:
            root = w[:6] if len(w) > 7 else w
            if root not in out:
                out.append(root)
    return out


@app.get("/api/setup")
def get_setup():
    prof = load_profile()
    try:
        crit = load_criteria()
    except Exception:
        crit = {}
    st = load_settings()
    metiers = [t for liste in (crit.get("titres") or {}).values() for t in (liste or [])]
    zone = crit.get("zone") or {}
    return {
        "done": st.get("SETUP_DONE") == "1" or bool(prof.get("identite", {}).get("email") and metiers),
        "ia": llm.available(),
        "identite": prof.get("identite", {}),
        "experiences": prof.get("experiences", []), "formations": prof.get("formations", []),
        "logiciels": prof.get("logiciels", []), "cv": CV_PATH.exists(),
        "reponses": prof.get("reponses_types", {}),
        "metiers": metiers, "contrats": crit.get("contrats", []),
        "departements": [str(d) for d in zone.get("departements", [])], "ville": zone.get("ville_reference", ""),
        "teletravail": bool(zone.get("teletravail_france_entiere")),
        "exclus": crit.get("mots_exclus", []), "entreprises_exclues": crit.get("blacklist_entreprises", []),
        "secteurs": list(spontaneous.SECTEURS), "secteurs_choisis": [
            k for k, v in spontaneous.SECTEURS.items() if set(v) & set((st.get("SPONT_NAF") or "").split(","))],
        "rythme": {k: st.get(k, env(k)) for k in ("FT_MAX_DAY", "SITE_MAX_DAY", "MAX_EMAILS_DAY", "SPONT_AUTO",
                                                     "LETTER_IA", "SEND_HOURS")},
    }


@app.post("/api/setup")
def post_setup(data: dict = Body(...)):
    prof = load_profile()
    ident = prof.get("identite", {}) or {}
    ident.update({k: (v or "").strip() for k, v in (data.get("identite") or {}).items()})
    prof["identite"] = ident
    for key in ("experiences", "formations", "logiciels"):
        if key in data:
            prof[key] = data[key]
    rep = prof.get("reponses_types", {}) or {}
    rep.update(data.get("reponses") or {})
    prof["reponses_types"] = rep
    save_profile(prof)

    try:
        crit = load_criteria()
    except Exception:
        crit = {}
    metiers = [m.strip() for m in data.get("metiers", []) if m.strip()]
    crit["titres"] = {"N1": metiers}
    crit["mots_intitule_requis"] = _required_words(metiers)
    crit["contrats"] = data.get("contrats") or ["CDI", "CDD"]
    crit["priorite_contrats"] = crit["contrats"]
    zone = crit.get("zone") or {}
    zone["departements"] = [str(d).strip() for d in data.get("departements", []) if str(d).strip()]
    zone["ville_reference"] = (data.get("ville") or ident.get("ville", "")).strip()
    zone["teletravail_france_entiere"] = bool(data.get("teletravail"))
    crit["zone"] = zone
    crit["mots_exclus"] = [w.strip() for w in data.get("exclus", []) if w.strip()]
    crit["blacklist_entreprises"] = [w.strip() for w in data.get("entreprises_exclues", []) if w.strip()]
    save_criteria(crit)

    naf = [c for sct in data.get("secteurs", []) for c in spontaneous.SECTEURS.get(sct, [])]
    vals = {"SETUP_DONE": "1", "SPONT_NAF": ",".join(naf), "SPONT_AUTO": "1" if naf else "0",
            }
    if not env("EMAIL_ADDRESS") and ident.get("email"):
        vals["EMAIL_ADDRESS"] = ident["email"]
    for k, v in (data.get("rythme") or {}).items():
        if k in ("FT_MAX_DAY", "SITE_MAX_DAY", "MAX_EMAILS_DAY", "LETTER_IA", "SEND_HOURS"):
            vals[k] = v
    save_settings(vals)
    schedule_jobs()
    if not pipeline.state["running"]:
        threading.Thread(target=_safe, args=[pipeline.run_all], kwargs={"days": 7}, daemon=True).start()
    return {"ok": True, "message": "Profil enregistré : JobPilot lance sa première recherche d'offres (quelques minutes)."}


# ---------------------------------------------------------------- mes comptes
@app.get("/api/comptes")
def comptes():
    from urllib.parse import urlparse
    blocked = site_apply.blocked_domains()
    reasons = site_apply.block_reasons()
    last: dict[str, datetime] = {}
    with get_session() as s:
        for o in s.exec(select(Offer).where(Offer.canal == "Site recruteur", Offer.date_candidature.is_not(None))).all():
            d = (urlparse(o.url_candidature or o.url).hostname or "").removeprefix("www.")
            for _k, _n, dom, _u, _c in site_apply.SITES:
                if d.endswith(dom) and (dom not in last or o.date_candidature > last[dom]):
                    last[dom] = o.date_candidature
        ft_last = s.exec(select(func.max(Offer.date_candidature)).where(Offer.canal == "France Travail")).one()
    skipped = site_apply.skipped_domains()
    logins = site_apply.login_states()
    out = [{"key": "francetravail", "nom": "France Travail", "connecte": ft_apply.configured(),
            "etat": ("en pause jusqu'à " + f"{ft_apply.paused_until():%H:%M}") if ft_apply.paused_until() else
                    (("connecté (vérifié le " + env("FT_SESSION_OK")[8:10] + "/" + env("FT_SESSION_OK")[5:7] + ")")
                     if env("FT_SESSION_OK") else ("prêt (identifiants enregistrés)" if ft_apply.configured() else "à connecter")),
            "derniere": ft_last.isoformat() if ft_last else None,
            "creer": "https://candidat.francetravail.fr/espacepersonnel/"}]
    for key, nom, dom, _u, creer in site_apply.SITES:
        if any(dom.endswith(x) or x.endswith(dom) for x in skipped):
            etat = "non utilisé"
        elif any(b.endswith(dom) for b in blocked):
            b = next(x for x in blocked if x.endswith(dom))
            etat = {"captcha": f"en pause jusqu'à {blocked[b][11:16]} (vérification anti-robot) : reprise automatique",
                    "compte": "à reconnecter : le site a demandé de se connecter"}.get(
                reasons.get(b), f"en pause jusqu'à {blocked[b][11:16]} : reprise automatique")
        elif (logins.get(key) or {}).get("ok"):
            etat = "connecté (vérifié le " + logins[key]["date"][8:10] + "/" + logins[key]["date"][5:7] + ")"
        elif key in logins:
            etat = "connexion non trouvée : clique « Se connecter »"
        elif dom in last:
            etat = "connecté"
        else:
            etat = "à connecter"
        out.append({"key": key, "nom": nom, "etat": etat, "derniere": last[dom].isoformat() if dom in last else None,
                    "creer": creer})
    out.append({"key": "mail", "nom": "Boîte mail (envoi et réponses)", "etat": "prête" if mailer.configured() else "à configurer",
                "derniere": None, "creer": ""})
    out.append({"key": "ia", "nom": "Claude (facultatif)", "etat": "disponible" if llm.available() else
                "non utilisé — JobPilot fonctionne sans", "derniere": None, "creer": ""})
    return out


@app.post("/api/comptes/{key}/connect")
def compte_connect(key: str):
    if key == "francetravail":
        return ft_apply.connect_interactive()
    if not any(k == key for k, *_ in site_apply.SITES):
        raise HTTPException(404, "site inconnu")
    return site_apply.connect_sites(only=key)


# ---------------------------------------------------------------- téléphone
def _lan_ips() -> list[str]:
    """Adresses du PC, celle de la box (route par défaut) en premier ; on écarte les cartes virtuelles
    (Hyper-V, WSL, Docker, VirtualBox) que le téléphone ne peut pas joindre."""
    import socket
    ips, main_ip = set(), ""
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80))  # aucun paquet n'est envoyé : sert seulement à connaître l'adresse locale
        main_ip = sk.getsockname()[0]
        ips.add(main_ip)
        sk.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:  # adresses de toutes les cartes réseau (dont Tailscale, qui n'est pas la route par défaut)
        import subprocess
        if os.name == "nt":
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "(Get-NetIPAddress -AddressFamily IPv4).IPAddress"], capture_output=True, text=True,
                                 timeout=15, creationflags=0x08000000).stdout
            ips |= {x.strip() for x in out.split() if x.strip().count(".") == 3}
    except Exception:
        pass
    try:  # cartes virtuelles à écarter
        if os.name == "nt":
            import subprocess
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -match "
                                  "'vEthernet|WSL|Hyper-V|VirtualBox|VMware|Docker|Loopback' } | ForEach-Object { $_.IPAddress }"],
                                 capture_output=True, text=True, timeout=15, creationflags=0x08000000).stdout
            virtual = {x.strip() for x in out.split()}
            ips -= virtual - {main_ip}
    except Exception:
        pass
    good = [ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254.")]
    return sorted(good, key=lambda ip: (ip != main_ip, not ip.startswith("192.168."), ip))


def _is_tailscale(ip: str) -> bool:
    """Adresses Tailscale : 100.64.0.0 à 100.127.255.255."""
    parts = ip.split(".")
    return len(parts) == 4 and parts[0] == "100" and 64 <= int(parts[1]) <= 127


def _mobile_url(partout: bool = False) -> str:
    ips = [ip for ip in _lan_ips() if _is_tailscale(ip) == partout]
    port = env("PORT", "8765")
    return f"http://{ips[0]}:{port}/m?t={env('MOBILE_TOKEN', '')}" if ips else ""


@app.get("/m")
def mobile_page():
    return FileResponse(STATIC / "mobile.html")


@app.get("/manifest.webmanifest")
def manifest(t: str = ""):
    import hmac
    from fastapi.responses import JSONResponse
    ok = t and env("MOBILE_TOKEN") and hmac.compare_digest(t, env("MOBILE_TOKEN"))
    start = f"/m?t={t}" if ok else "/m"  # l'icône de l'écran d'accueil garde le code secret
    return JSONResponse({"name": "JobPilot", "short_name": "JobPilot", "start_url": start, "scope": "/", "display": "standalone",
                         "background_color": "#f6f7fb", "theme_color": "#2f5bea",
                         "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                                   {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]},
                        media_type="application/manifest+json")


@app.get("/api/mobile")
def mobile_info():
    on = env("MOBILE_ACCESS", "0") == "1"
    listening = os.environ.get("JOBPILOT_HOST", "127.0.0.1") == "0.0.0.0"
    return {"actif": on, "pret": on and listening, "url": _mobile_url() if on else "",
            "url_partout": _mobile_url(partout=True) if on else "",
            "telegram": bool(env("TELEGRAM_BOT_TOKEN")), "telegram_relie": bool(env("TELEGRAM_CHAT_ID"))}


@app.post("/api/mobile")
def mobile_toggle(data: dict = Body(...)):
    import secrets
    on = bool(data.get("actif"))
    vals = {"MOBILE_ACCESS": "1" if on else "0"}
    if on and not env("MOBILE_TOKEN"):
        vals["MOBILE_TOKEN"] = secrets.token_urlsafe(24)
    if data.get("nouveau_code"):
        vals["MOBILE_TOKEN"] = secrets.token_urlsafe(24)  # l'ancien QR code ne marche plus
    save_settings(vals)
    _restart_soon()
    return {"ok": True, "message": "JobPilot redémarre (10 secondes)" + (" : Windows peut demander d'autoriser l'accès au réseau, "
                                                                          "accepte pour « réseaux privés »." if on else ".")}


@app.get("/api/mobile/qr.svg")
def mobile_qr(ou: str = ""):
    from fastapi.responses import Response
    url = _mobile_url(partout=(ou == "partout"))
    if not url or env("MOBILE_ACCESS", "0") != "1":
        raise HTTPException(404, "option désactivée")
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=12)
    import io
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), media_type="image/svg+xml")


def _tailscale_exe() -> str | None:
    import shutil
    for c in (shutil.which("tailscale"), os.path.expandvars(r"%ProgramFiles%\Tailscale\tailscale.exe")):
        if c and os.path.exists(c):
            return c
    return None


@app.get("/api/tailscale")
def tailscale_state():
    exe = _tailscale_exe()
    return {"installe": bool(exe), "connecte": bool(_mobile_url(partout=True)), "installation": _TS.get("etat", "")}


_TS: dict = {}


@app.post("/api/tailscale/install")
def tailscale_install():
    """Installe Tailscale (logiciel officiel, via winget) puis ouvre sa page de connexion dans le navigateur.
    Windows demande une autorisation administrateur ; la connexion au compte se fait par la personne."""
    import subprocess
    if _tailscale_exe():
        subprocess.Popen([_tailscale_exe(), "up"], creationflags=0x08000000 if os.name == "nt" else 0)
        return {"ok": True, "message": "Tailscale est déjà installé : sa page de connexion va s'ouvrir dans ton navigateur."}
    if _TS.get("etat") == "en cours":
        return {"ok": True, "message": "Installation déjà en cours…"}

    def run():
        _TS["etat"] = "en cours"
        try:
            nw = 0x08000000 if os.name == "nt" else 0
            r = subprocess.run(["winget", "install", "-e", "--id", "Tailscale.Tailscale", "--silent",
                                "--accept-package-agreements", "--accept-source-agreements"],
                               capture_output=True, text=True, timeout=900, creationflags=nw)
            log.info("Installation de Tailscale (winget) : code %s %s", r.returncode, (r.stdout or "")[-200:])
            if not _tailscale_exe():
                # sans winget : installeur officiel téléchargé sur pkgs.tailscale.com
                import tempfile
                import httpx
                dest = Path(tempfile.gettempdir()) / "tailscale-setup.exe"
                with httpx.stream("GET", "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe",
                                  follow_redirects=True, timeout=300) as resp:
                    resp.raise_for_status()
                    with open(dest, "wb") as fh:
                        for chunk in resp.iter_bytes():
                            fh.write(chunk)
                r2 = subprocess.run([str(dest), "/quiet"], timeout=900)
                log.info("Installation de Tailscale (installeur officiel) : code %s", r2.returncode)
            exe = _tailscale_exe()
            if exe:
                subprocess.Popen([exe, "up"], creationflags=0x08000000 if os.name == "nt" else 0)
                _TS["etat"] = "installé"
            else:
                _TS["etat"] = "échec"
        except Exception as e:
            log.info("Installation de Tailscale impossible : %s", e)
            _TS["etat"] = "échec"

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "message": "Installation de Tailscale lancée : accepte la demande de Windows (« Oui »), "
                                   "puis connecte-toi dans la page qui s'ouvrira."}


# ---------------------------------------------------------------- Claude (facultatif)
_CLAUDE_TEST: dict = {}


@app.get("/api/claude")
def claude_state():
    cli = llm.claude_cli()
    mode = env("LLM_BACKEND", "auto")
    return {"mode": mode, "cli": bool(cli), "cle_api": bool(env("ANTHROPIC_API_KEY")), "disponible": llm.available(),
            "test": _CLAUDE_TEST.get("res")}


def _console(cmd: str) -> None:
    """Ouvre une fenêtre PowerShell visible (la personne y suit l'installation / la connexion)."""
    import subprocess
    subprocess.Popen(["powershell", "-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                     creationflags=0x00000010 if os.name == "nt" else 0)


@app.post("/api/claude/install")
def claude_install():
    """Installe Claude Code (installeur officiel d'Anthropic) puis lance la connexion au compte Claude."""
    if os.name != "nt":
        raise HTTPException(400, "Windows seulement")
    if llm.claude_cli():
        _console(f'Write-Host "Connexion a Claude : suis les instructions, puis ferme cette fenetre." ; & "{llm.claude_cli()}"')
        return {"ok": True, "message": "Une fenêtre s'ouvre : connecte-toi à ton compte Claude, puis ferme-la et clique « Tester »."}
    _console('Write-Host "Installation de Claude Code (installeur officiel d\'Anthropic)..." ; '
             'irm https://claude.ai/install.ps1 | iex ; '
             '$c = Join-Path $env:USERPROFILE ".local\\bin\\claude.exe" ; '
             'Write-Host "" ; Write-Host "Connexion a ton compte Claude : suis les instructions ci-dessous." ; & $c')
    return {"ok": True, "message": "Une fenêtre s'ouvre : laisse l'installation se faire, puis connecte-toi à ton compte Claude "
                                   "(une page s'ouvre dans le navigateur). Ferme ensuite la fenêtre et clique « Tester »."}


@app.post("/api/claude/key")
def claude_key(data: dict = Body(...)):
    key = (data.get("cle") or "").strip()
    if key and not key.startswith("sk-ant-"):
        return {"ok": False, "message": "Ce n'est pas une clé API Anthropic (elle commence par « sk-ant- »)."}
    save_settings({"ANTHROPIC_API_KEY": key, "LLM_BACKEND": "auto"})
    return claude_test() if key else {"ok": True, "message": "Clé API retirée."}


@app.post("/api/claude/mode")
def claude_mode(data: dict = Body(...)):
    mode = data.get("mode", "auto")
    if mode not in ("auto", "none", "api", "claude_code"):
        raise HTTPException(400, "mode inconnu")
    save_settings({"LLM_BACKEND": mode})
    return {"ok": True, "message": "JobPilot fonctionne maintenant sans IA." if mode == "none" else "Claude sera utilisé s'il est disponible."}


@app.post("/api/claude/test")
def claude_test():
    if not llm.available():
        res = {"ok": False, "message": "Claude n'est pas encore relié : installe Claude Code ou colle une clé API."}
    else:
        try:
            out = llm.ask_text("Réponds uniquement par le mot OK.", "Test de connexion JobPilot.",
                               env("SCORING_MODEL", "claude-haiku-4-5"), max_tokens=10)
            res = {"ok": "ok" in (out or "").lower(), "message": "✅ Claude répond : il est bien relié à JobPilot." if "ok" in (out or "").lower()
                   else f"Réponse inattendue de Claude : {str(out)[:80]}"}
        except Exception as e:
            msg = str(e)
            hint = " Ouvre la connexion (bouton « Installer / connecter Claude Code ») et connecte-toi." if re.search(r"log ?in|auth|credential|401|403", msg, re.I) else ""
            res = {"ok": False, "message": f"Claude ne répond pas : {msg[:160]}.{hint}"}
    _CLAUDE_TEST["res"] = res
    return res


@app.post("/api/telegram")
def telegram_setup(data: dict = Body(...)):
    from . import telegram_bot
    token = (data.get("token") or "").strip()
    if not token:
        save_settings({"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "", "TELEGRAM_OFFSET": "0"})
        return {"ok": True, "message": "Telegram déconnecté."}
    res = telegram_bot.test_token(token)
    if res["ok"]:
        save_settings({"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": "", "TELEGRAM_OFFSET": "0"})
    return res


def _restart_soon():
    """Relance JobPilot (pour changer d'adresse d'écoute). Le nouveau processus attend que celui-ci soit arrêté."""
    import subprocess
    import sys
    run = ROOT / "run.py"
    flags = (0x00000008 | 0x00000200) if os.name == "nt" else 0  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen([sys.executable, str(run), "--background", "--restart"], cwd=str(ROOT), creationflags=flags,
                     close_fds=True)
    threading.Timer(1.5, lambda: os._exit(0)).start()


@app.get("/api/update")
def update_check(force: int = 0):
    from . import updater
    if force:
        updater._CACHE.clear()  # « Vérifier maintenant »
    return updater.check()


@app.post("/api/update/install")
def update_install():
    from . import updater
    up = updater.check()["disponible"]
    if not up:
        return {"ok": False, "message": "Aucune mise à jour disponible."}
    try:
        return updater.install(up)
    except Exception as e:
        return {"ok": False, "message": f"Échec : {e}"}



# ---------------------------------------------------------------- écran d'accueil
CANAUX = {"candidature": "par e-mail", "site": "sur le site du recruteur", "francetravail": "sur France Travail",
          "relance": "relance par e-mail"}
CATEGORIES = {"entretien": "📅 Proposition d'entretien", "refus": "Réponse négative", "test": "📝 Test à passer",
              "proposition": "🎉 Proposition", "accuse_reception": "Accusé de réception", "autre": "Message reçu"}


@app.post("/api/pause")
def set_pause(data: dict = Body(...)):
    save_settings({"PAUSED": "1" if data.get("paused") else "0"})
    return {"ok": True, "paused": paused(),
            "message": "JobPilot est en pause : plus aucune candidature ne part." if paused() else "JobPilot reprend les candidatures."}


@app.get("/api/home")
def home():
    from . import activity
    now = datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with get_session() as s:
        sent = s.exec(select(MailLog).where(MailLog.sens == "envoye", MailLog.type.in_(["candidature", "site", "francetravail"]),
                                            MailLog.date >= today - timedelta(days=6))).all()
        events = s.exec(select(MailLog).where(MailLog.type != "test").order_by(MailLog.date.desc()).limit(30)).all()
        offers = {o.id: o for o in s.exec(select(Offer).where(Offer.id.in_([e.offer_id for e in events if e.offer_id]))).all()}
        en_file = s.exec(select(func.count()).select_from(Offer).where(Offer.statut == "En file")).one()
        a_la_main = s.exec(select(func.count()).select_from(Offer).where(Offer.statut == "Action requise")).one()
        total = s.exec(select(func.count()).select_from(Offer).where(Offer.date_candidature.is_not(None))).one()
        trouvees = s.exec(select(func.count()).select_from(Offer).where(Offer.source != "spontanee")).one()
        trouvees_jour = s.exec(select(func.count()).select_from(Offer).where(Offer.source != "spontanee",
                                                                         Offer.cree_le >= today)).one()
        # vraies réponses = un humain a répondu (refus, entretien, test, proposition, question) ;
        # les accusés de réception automatiques ne comptent pas
        humains = s.exec(select(MailLog.offer_id, MailLog.categorie).where(
            MailLog.sens == "recu", col(MailLog.categorie).in_(["refus", "entretien", "test", "proposition", "demande_info"]))).all()
        rep_cat: dict[str, set] = {}
        for oid_, cat_ in humains:
            rep_cat.setdefault(cat_, set()).add(oid_)
        reponses = len({o for v in rep_cat.values() for o in v})
        n_entretiens = len(rep_cat.get("entretien", set()) | rep_cat.get("test", set()) | rep_cat.get("proposition", set()))
        n_refus = len(rep_cat.get("refus", set()))
        # ce qui marche : vraies réponses par canal de candidature
        rep_ids = {o for v in rep_cat.values() for o in v}
        ent_ids = rep_cat.get("entretien", set()) | rep_cat.get("test", set()) | rep_cat.get("proposition", set())
        par_canal: dict[str, list[int]] = {}
        for oid_, canal_, src_ in s.exec(select(Offer.id, Offer.canal, Offer.source).where(Offer.date_candidature.is_not(None))).all():
            k = "Candidatures spontanées" if src_ == "spontanee" else {"Site recruteur": "Sites des recruteurs",
                                                                        "France Travail": "France Travail",
                                                                        "E-mail": "E-mail"}.get(canal_ or "", "Autre")
            v = par_canal.setdefault(k, [0, 0, 0])
            v[0] += 1
            v[1] += oid_ in rep_ids
            v[2] += oid_ in ent_ids
        efficacite = [{"canal": k, "envoyees": v[0], "reponses": v[1], "entretiens": v[2],
                       "taux": round(100 * v[1] / v[0], 1) if v[0] else 0} for k, v in sorted(par_canal.items(), key=lambda x: -x[1][0])]
        entretiens = s.exec(select(MailLog).where(MailLog.sens == "recu", MailLog.categorie == "entretien")
                            .order_by(MailLog.date.desc()).limit(5)).all()
    par_jour = []
    for k in range(6, -1, -1):
        d = (today - timedelta(days=k)).date()
        par_jour.append({"jour": d.isoformat(), "n": sum(1 for m in sent if m.date.date() == d)})
    du_jour = [m for m in sent if m.date >= today]
    canaux = Counter(CANAUX.get(m.type, m.type) for m in du_jour)
    objectif = env_int("FT_MAX_DAY", 60) * (env("FT_AUTO", "1") == "1") + env_int("SITE_MAX_DAY", 60) * (env("SITE_AUTO", "1") == "1") \
        + mailer.daily_quota()

    feed = []
    for e in events:
        o = offers.get(e.offer_id)
        quoi = f"{o.titre} — {o.entreprise or 'entreprise non communiquée'}" if o else (e.objet or "")
        if e.sens == "envoye":
            feed.append({"date": e.date.isoformat(), "type": "envoi", "titre": f"Candidature envoyée {CANAUX.get(e.type, '')}".strip(),
                         "detail": quoi, "offre": e.offer_id})
        else:
            feed.append({"date": e.date.isoformat(), "type": e.categorie or "autre",
                         "titre": CATEGORIES.get(e.categorie, "Message reçu"), "detail": (e.resume or quoi)[:200], "offre": e.offer_id})

    # ce que JobPilot fait, ou quand il reprend
    act = activity.get()
    window = mailer.in_send_window()
    if paused():
        etat, texte = "pause", "En pause : aucune candidature ne part. Clique sur « Reprendre » pour relancer."
    elif act["texte"]:
        etat, texte = "travail", act["texte"]
    elif not window:
        etat = "attente"
        texte = (f"Hors horaires d'envoi ({env('SEND_HOURS')}" + (", du lundi au vendredi" if env("SEND_WEEKDAYS_ONLY", "1") == "1" else "")
                 + f") : il est {datetime.now(mailer.PARIS):%H:%M} sur ce PC, JobPilot reprend tout seul à {mailer.next_window_start()}. "
                 "Pour changer : Paramètres → Réglages → Plage horaire d'envoi, puis Enregistrer.")
    else:
        nxt = [j.next_run_time for j in scheduler.get_jobs() if j.id in ("site_apply", "ft_apply", "send") and j.next_run_time]
        etat = "attente"
        texte = f"Prochaine candidature vers {min(nxt):%H:%M}." if nxt else "En attente."

    a_faire = []
    hw = site_apply.hw_pause()
    # une pause après une vérification anti-robot n'est pas une déconnexion : JobPilot reprend tout seul
    if hw and hw[0] == "captcha":
        # JobPilot ne répond jamais à une vérification anti-robot : la personne peut la faire elle-même
        a_faire.append({"texte": f"HelloWork a affiché une vérification anti-robot : ses offres sont en pause jusqu'à {hw[1]}. "
                                 "Pour reprendre tout de suite : ouvre HelloWork, fais la vérification toi-même si elle "
                                 "s'affiche, puis ferme la fenêtre.", "bouton": "Ouvrir HelloWork", "action": "compte:hellowork"})
    elif hw and hw[0] == "compte":
        a_faire.append({"texte": "HelloWork t'a déconnecté : reconnecte-toi pour débloquer ses offres.", "bouton": "Me reconnecter",
                        "action": "compte:hellowork"})
    if trouvees == 0:
        a_faire.append({"texte": "Recherche en cours : les premières offres arrivent dans quelques minutes." if pipeline.state["running"]
                        else "Aucune offre trouvée pour l'instant.", "bouton": "Chercher maintenant", "action": "run"})
    if not mailer.configured():
        a_faire.append({"texte": "Ta boîte mail n'est pas reliée : JobPilot ne peut ni envoyer d'e-mails ni lire les réponses.",
                        "bouton": "Configurer", "action": "onglet:parametres"})
    if not CV_PATH.exists():
        a_faire.append({"texte": "Ton CV n'est pas encore importé.", "bouton": "Importer mon CV", "action": "onglet:parametres"})
    elif env("PROFILE_OK", "1") == "0":
        a_faire.append({"texte": "Vérifie ton profil lu dans le CV (nom, prénom, téléphone…) : c'est lui qui remplit les candidatures.",
                        "bouton": "Vérifier mon profil", "action": "onglet:profil"})
    if not ft_apply.configured():
        a_faire.append({"texte": "France Travail n'est pas connecté.", "bouton": "Me connecter", "action": "compte:francetravail"})
    try:
        from . import health as _h
        _last = _h.last()
        if _last and not _last.get("ok"):
            ko = [x.get("source") or x.get("site") for x in (_last.get("sources", []) + _last.get("sites", [])) if not x.get("ok")]
            a_faire.append({"texte": "Contrôle de nuit : " + ", ".join(ko[:3]) + " ne fonctionne plus normalement.",
                            "bouton": "Voir les problèmes", "action": "onglet:problemes"})
    except Exception:
        pass
    for m in entretiens:
        if m.entretien_le:
            a_faire.append({"texte": f"Entretien le {m.entretien_le}" + (f" avec {m.contact}" if m.contact else ""),
                            "bouton": "Voir", "action": "onglet:entretiens"})
    return {"etat": etat, "texte": texte, "depuis": act["depuis"], "paused": paused(),
            "aujourdhui": len(du_jour), "objectif": objectif, "canaux": dict(canaux), "par_jour": par_jour,
            "en_file": en_file, "a_la_main": a_la_main, "total": total, "reponses": reponses,
            "entretiens": n_entretiens, "refus": n_refus, "efficacite": efficacite,
            "taux_reponse": round(100 * reponses / total, 1) if total else 0,
            "trouvees": trouvees, "trouvees_jour": trouvees_jour,
            "horaires": env("SEND_HOURS") + (" (lundi-vendredi)" if env("SEND_WEEKDAYS_ONLY", "1") == "1" else " (tous les jours)"),
            "a_faire": a_faire, "fil": feed, "maj": _maj_dispo()}


def _maj_dispo():
    try:
        from . import updater
        d = updater.check()["disponible"]
        return d["version"] if d else None
    except Exception:
        return None


@app.get("/api/sites/stats")
def sites_stats():
    from . import sites
    rows = [{"site": d, "envoyees": e.get("ok", 0), "echecs": e.get("ko", 0), "dernier": e.get("last", ""),
             "detail": e.get("results", {}), "priorite": round(sites.weight("https://" + d), 2),
             "secondes": round(e.get("secondes", 0) / e["chronos"]) if e.get("chronos") else None,
             "claude": e.get("ia", 0)}
            for d, e in sites.stats().items()]
    return sorted(rows, key=lambda r: (-r["envoyees"], -r["echecs"]))


@app.post("/api/comptes/{key}/verifier")
def compte_verifier(key: str):
    """Vérifie que la connexion est bien ouverte (sans fenêtre) et met à jour l'état affiché."""
    if key == "francetravail":
        return ft_apply.verify_session()
    if key == "tous":
        msgs = [ft_apply.verify_session()["message"]]
        keys = ["hellowork", "meteojob"] + [k for k in site_apply.login_states() if k not in ("hellowork", "meteojob")]
        st = site_apply.verify_logins(keys)
        nom = {k: n for k, n, *_ in site_apply.SITES}
        msgs += [f"{nom[k]} : {'connecté' if (st.get(k) or {}).get('ok') else 'pas connecté'}" for k in keys]
        return {"ok": True, "message": " · ".join(msgs)}
    if not any(k == key for k, *_ in site_apply.SITES):
        raise HTTPException(404, "site inconnu")
    st = site_apply.verify_logins([key])
    ok = (st.get(key) or {}).get("ok")
    nom = next(n for k, n, *_ in site_apply.SITES if k == key)
    return {"ok": bool(ok), "message": f"{nom} : connecté." if ok else
            f"{nom} : pas connecté. Clique « Se connecter », connecte-toi en cochant « Rester connecté », puis ferme la fenêtre."}


def _dom_of(key: str) -> str:
    return next((d for k, _n, d, *_ in site_apply.SITES if k == key), "")


# ---------------------------------------------------------------- entretiens
@app.get("/api/entretiens")
def entretiens():
    out = []
    with get_session() as s:
        mails = s.exec(select(MailLog).where(MailLog.sens == "recu", MailLog.categorie.in_(["entretien", "test", "proposition"]))
                       .order_by(MailLog.date.desc())).all()
        seen = set()
        for m in mails:
            o = s.get(Offer, m.offer_id) if m.offer_id else None
            out.append({"mail_id": m.id, "offre_id": m.offer_id, "type": m.categorie, "entreprise": o.entreprise if o else "",
                        "poste": o.titre if o else m.objet, "lieu": o.lieu if o else "", "quand": m.entretien_le,
                        "lien": m.lien, "contact": m.contact or m.expediteur, "resume": m.resume,
                        "action": m.action or (o.prochaine_action if o else ""), "recu": m.date.isoformat()})
            seen.add(m.offer_id)
        # un seul bloc par entretien : plusieurs e-mails pour la même offre → on garde le plus complet
        best: dict = {}
        for e in out:
            k = e["offre_id"] or f"m{e['mail_id']}"
            score = (bool(e["quand"]), bool(e["lien"]), e["recu"])
            if k not in best or score > best[k][0]:
                best[k] = (score, e)
        out = sorted((v[1] for v in best.values()), key=lambda e: e["recu"], reverse=True)
        for o in s.exec(select(Offer).where(Offer.statut == "Entretien planifié")).all():
            if o.id not in seen:
                out.append({"offre_id": o.id, "type": "entretien", "entreprise": o.entreprise, "poste": o.titre,
                            "lieu": o.lieu, "quand": "", "lien": "", "contact": "", "action": o.prochaine_action,
                            "resume": (o.historique or "").strip().split("\n")[-1], "recu": o.maj_le.isoformat()})
    return out


def _parse_quand(txt: str):
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2})[:h](\d{2})?)?", txt or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)), int(m.group(4) or 9), int(m.group(5) or 0))
    except ValueError:
        return None


@app.get("/api/entretiens/{mail_id}.ics")
def entretien_ics(mail_id: int):
    """Fichier agenda (Outlook, Google Agenda, iPhone…) pour un entretien."""
    from fastapi.responses import Response
    with get_session() as s:
        m = s.get(MailLog, mail_id)
        if not m:
            raise HTTPException(404)
        o = s.get(Offer, m.offer_id) if m.offer_id else None
        start = _parse_quand(m.entretien_le)
        if not start:
            raise HTTPException(400, "date de l'entretien inconnue")
        end = start + timedelta(hours=1)
        title = f"Entretien — {(o.entreprise if o else '') or ''} {('(' + o.titre + ')') if o else ''}".strip()
        def esc_ics(t):
            return (t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
        desc = "\n".join(x for x in (m.resume, m.action, m.contact, m.lien) if x)
        ics = "\r\n".join([
            "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//JobPilot//FR", "BEGIN:VEVENT",
            f"UID:jobpilot-{m.id}@jobpilot", f"DTSTAMP:{datetime.now():%Y%m%dT%H%M%S}",
            f"DTSTART;TZID=Europe/Paris:{start:%Y%m%dT%H%M%S}", f"DTEND;TZID=Europe/Paris:{end:%Y%m%dT%H%M%S}",
            f"SUMMARY:{esc_ics(title)}", f"DESCRIPTION:{esc_ics(desc)}", f"LOCATION:{esc_ics(m.lien or (o.lieu if o else ''))}",
            "BEGIN:VALARM", "TRIGGER:-PT1H", "ACTION:DISPLAY", "DESCRIPTION:Entretien dans 1 heure", "END:VALARM",
            "END:VEVENT", "END:VCALENDAR", ""])
    return Response(ics, media_type="text/calendar",
                    headers={"Content-Disposition": f"attachment; filename=entretien-{mail_id}.ics"})


@app.post("/api/ft/candidatures/sync")
def ft_sync():
    return ft_apply.sync_candidatures()


@app.post("/api/ft/candidatures/explorer")
def ft_explorer():
    return ft_apply.explore_candidatures()


@app.get("/api/file/pourquoi")
def file_pourquoi():
    return site_apply.queue_explain()


@app.get("/api/sauvegardes")
def sauvegardes():
    from .db import backups
    return backups()


@app.post("/api/sauvegardes")
def sauvegarder():
    from .db import backup_now
    return {"ok": True, "nom": backup_now()}


@app.post("/api/sauvegardes/restaurer")
def restaurer(data: dict = Body(...)):
    import shutil
    from .db import BACKUP_DIR, RESTORE_PENDING, backup_now
    nom = Path(str(data.get("nom", ""))).name
    src = BACKUP_DIR / nom
    if not nom.startswith("jobpilot-") or not src.exists():
        raise HTTPException(404, "sauvegarde introuvable")
    backup_now(keep=8)  # copie de l'état actuel, au cas où
    shutil.copyfile(src, RESTORE_PENDING)
    threading.Timer(1.0, _restart_soon).start()
    return {"ok": True, "message": "Retour à la sauvegarde : JobPilot redémarre dans quelques secondes."}


@app.get("/api/problemes")
def problemes():
    from . import bugs, health
    return {"items": bugs.listing(), "sante": health.last()}


@app.post("/api/sante/lancer")
def sante_lancer():
    """Lance le contrôle de santé tout de suite (en arrière-plan)."""
    from . import health
    threading.Thread(target=_safe, args=[health.nightly], daemon=True).start()
    return {"ok": True, "message": "Contrôle lancé : résultat dans quelques minutes."}


@app.get("/api/problemes.txt")
def problemes_txt():
    from fastapi.responses import PlainTextResponse
    from . import bugs
    try:
        etat = _etat_envois()
    except Exception as e:  # noqa: BLE001 — le rapport doit toujours sortir
        etat = f"(état des envois indisponible : {type(e).__name__} : {e})\n"
    return PlainTextResponse(etat + "\n" + bugs.report(),
                             headers={"Content-Disposition": "inline; filename=jobpilot-problemes.txt"})


def _etat_envois() -> str:
    """En tête du rapport : combien de candidatures partent chaque jour, et pourquoi la file attend.
    Sert à comprendre un « il n'envoie presque plus rien » sans fouiller le PC."""
    from . import sites
    from .llm import available as ai_av, quota_blocked, usage_today
    lignes = ["=== État des envois ==="]
    depuis = datetime.now() - timedelta(days=7)
    with get_session() as s:
        rows = s.exec(select(Offer.date_candidature, Offer.canal).where(Offer.date_candidature >= depuis)).all()
    par_jour: dict[str, Counter] = {}
    for d, canal in rows:
        par_jour.setdefault(f"{d:%Y-%m-%d}", Counter())[canal or "?"] += 1
    for j in sorted(par_jour):
        c = par_jour[j]
        lignes.append(f"{j[8:10]}/{j[5:7]} : {sum(c.values())} envoyées (" + ", ".join(f"{k} {v}" for k, v in c.most_common()) + ")")
    if not par_jour:
        lignes.append("Aucune candidature envoyée depuis 7 jours.")
    u = usage_today()
    lignes.append(f"Claude aujourd'hui : {'disponible' if ai_av() else 'absent'}"
                  + (", limite de l'abonnement atteinte" if quota_blocked() else "")
                  + f" — appels sites {u.get('site', 0)}/{env_int('SITE_AI_MAX_DAY', 60)}"
                  + "".join(f", {k} {v}" for k, v in u.items() if k != "site"))
    par_site = site_apply.ia_sites_today()
    if par_site:
        lignes.append("Claude aujourd'hui par site : " + ", ".join(
            f"{d} {n}" for d, n in sorted(par_site.items(), key=lambda x: -x[1])[:10]))
    from urllib.parse import urlparse
    with get_session() as s:
        envoyes = s.exec(select(Offer.url_candidature, Offer.url, Offer.date_candidature).where(
            Offer.canal == "Site recruteur", Offer.date_candidature >= depuis)).all()
        hw_last = max((d for uc, u, d in s.exec(select(Offer.url_candidature, Offer.url, Offer.date_candidature).where(
            Offer.canal == "Site recruteur", Offer.date_candidature.is_not(None))).all()
            if "hellowork.com" in (uc or u or "")), default=None)
    sc = Counter((urlparse(uc or u or "").hostname or "?").removeprefix("www.") for uc, u, _d in envoyes)
    if sc:
        lignes.append("Envoyées sur les sites (7 j) : " + ", ".join(f"{d} {n}" for d, n in sc.most_common(10)))
    lignes.append("HelloWork : dernière candidature envoyée " + (f"le {hw_last:%d/%m à %H:%M}" if hw_last else "jamais"))
    try:
        pu = ft_apply.paused_until()
        lignes.append(f"France Travail : {'relié' if ft_apply.configured() else 'NON relié'}"
                      + (f", en pause jusqu'à {pu:%d/%m %H:%M}" if pu else "")
                      + f", aujourd'hui {ft_apply.sent_today()}/{ft_apply.daily_quota()}"
                      + f", envoi auto {'oui' if env('FT_AUTO', '1') == '1' else 'NON'}"
                      + f", session vérifiée {env('FT_SESSION_OK') or 'jamais'}")
    except Exception as e:  # noqa: BLE001
        lignes.append(f"France Travail : état illisible ({e})")
    try:
        lignes.append(f"E-mails : boîte {'reliée' if mailer.configured() else 'NON reliée'}"
                      + f", aujourd'hui {mailer.sent_today()}/{mailer.daily_quota()}"
                      + f", spontanées auto {'oui' if env('SPONT_AUTO', '1') == '1' else 'NON'}"
                      + f", envoi auto {'oui' if env('AUTO_SEND', '1') == '1' else 'NON'}"
                      + (", JobPilot en PAUSE" if env("PAUSED", "0") == "1" else ""))
    except Exception as e:  # noqa: BLE001
        lignes.append(f"E-mails : état illisible ({e})")
    with get_session() as s:
        en_file = Counter(m or "?" for m in s.exec(select(Offer.mode_candidature).where(Offer.statut == "En file")).all())
        sans_lettre = s.exec(select(func.count()).select_from(Offer).where(Offer.statut == "En file", Offer.lettre == "")).one()
    lignes.append("Offres en file par canal : " + ", ".join(f"{k} {v}" for k, v in en_file.most_common())
                  + f" — dont {sans_lettre} sans lettre (attendent leur lettre)")
    raisons = site_apply.block_reasons()
    pauses = site_apply.blocked_domains()
    if pauses:
        lignes.append("Sites en pause : " + ", ".join(f"{d} jusqu'à {t[11:16]} ({raisons.get(d, '?')})"
                                                        for d, t in sorted(pauses.items())[:15]))
    log_st = site_apply.login_states()
    if log_st:
        lignes.append("Connexions vérifiées : " + ", ".join(
            f"{k} {'OK' if (v or {}).get('ok') else 'non'} le {(v or {}).get('date', '')[:16]}" for k, v in log_st.items()))
    try:
        q = site_apply.queue_explain()
        lignes.append(f"File des sites : {q['total']} offres")
        lignes += [f"  - {x['n']} {x['texte']}" for x in q["lignes"]]
    except Exception as e:  # noqa: BLE001
        lignes.append(f"File des sites : illisible ({e})")
    st = sites.stats()
    gros = sorted(((d, e) for d, e in st.items() if not d.startswith("ent:") and not e.get("ok") and e.get("ko", 0) >= 4),
                  key=lambda x: -x[1].get("ko", 0))[:10]
    if gros:
        lignes.append("Sites qui n'aboutissent jamais : " + ", ".join(
            f"{d} ({e.get('ko', 0)} échecs, Claude {e.get('ia', 0)}×)" for d, e in gros))
    return "\n".join(lignes) + "\n"


@app.post("/api/problemes/clear")
def problemes_clear():
    from . import bugs
    bugs.clear()
    return {"ok": True}


@app.get("/api/log")
def read_log(lines: int = 200):
    """Dernières lignes du journal (data/jobpilot.log) pour le diagnostic."""
    path = ROOT / "data" / "jobpilot.log"
    if not path.exists():
        return {"lines": []}
    with open(path, encoding="utf-8", errors="replace") as f:
        data = f.readlines()[-max(20, min(lines, 2000)):]
    return {"lines": [l.rstrip("\n") for l in data]}


@app.post("/api/ft/run_now")
def ft_run_now():
    """Lance immédiatement une tentative France Travail (même logique que l'envoi automatique)."""
    from .config import save_settings
    save_settings({"FT_PAUSE_UNTIL": "", "FT_FAILS": "0"})  # essai demandé à la main : on lève la pause
    try:
        return ft_apply.apply_next()
    except Exception as e:
        log.exception("Envoi France Travail")
        return {"ok": False, "message": f"{type(e).__name__} : {e}"[:400]}
