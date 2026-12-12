"""Candidature automatique via le bouton « Postuler » de France Travail.

Pilote Microsoft Edge (déjà installé sur Windows) avec Playwright, dans un profil dédié à JobPilot.
Connexion automatique avec l'identifiant et le mot de passe France Travail saisis dans Réglages.
Une candidature à la fois, espacées de plusieurs minutes, dans la limite d'un quota journalier.
"""
from __future__ import annotations

import logging
import random
import re
import time
import threading
from datetime import datetime, timedelta
from pathlib import Path

from sqlmodel import func, select

from .config import CV_PATH, DATA_DIR, env, env_int
from .db import MailLog, Offer, get_session
from .notify import telegram

log = logging.getLogger(__name__)
BASE = "https://candidat.francetravail.fr"
PROFILE_DIR = DATA_DIR / "navigateur_ft"
PROOFS = DATA_DIR / "preuves"
_lock = threading.Lock()
MAX_LETTER = 1450


class OfferUnavailable(RuntimeError):
    """L'offre ne se postule pas (ou plus) en ligne sur France Travail : on la saute sans pénaliser le compte."""


class NeedsHuman(RuntimeError):
    """Captcha, vérification ou identifiants refusés : intervention requise."""


def configured() -> bool:
    """Prêt à postuler : identifiants enregistrés, OU connexion faite dans la fenêtre « Mes comptes » (session gardée)."""
    return bool(env("FT_IDENTIFIANT") and env("FT_PASSWORD")) or bool(env("FT_SESSION_OK"))


def has_credentials() -> bool:
    return bool(env("FT_IDENTIFIANT") and env("FT_PASSWORD"))


def sent_today() -> int:
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    with get_session() as s:
        return s.exec(select(func.count()).select_from(MailLog).where(
            MailLog.sens == "envoye", MailLog.type == "francetravail", MailLog.date >= start)).one()


def daily_quota() -> int:
    """Montée en charge : 60/jour la 1re semaine, +20 par semaine, plafonné par FT_MAX_DAY."""
    with get_session() as s:
        first = s.exec(select(func.min(MailLog.date)).where(MailLog.sens == "envoye", MailLog.type == "francetravail")).one()
    weeks = 0 if not first else max(0, (datetime.now() - first).days // 7)
    return min(env_int("FT_MAX_DAY", 60), env_int("FT_RAMP_START", 60) + weeks * env_int("FT_RAMP_STEP", 20))


def in_ft_window(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    try:
        a, b = env("FT_HOURS", "08:00-20:00").split("-")
        ha, ma = map(int, a.split(":"))
        hb, mb = map(int, b.split(":"))
    except ValueError:
        return True
    m = now.hour * 60 + now.minute
    return ha * 60 + ma <= m <= hb * 60 + mb


def paused_until() -> datetime | None:
    raw = env("FT_PAUSE_UNTIL", "")
    try:
        t = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None
    return t if t and t > datetime.now() else None


def pause(hours: float, reason: str) -> None:
    from .config import save_settings

    until = datetime.now() + timedelta(hours=hours)
    save_settings({"FT_PAUSE_UNTIL": until.isoformat(timespec="minutes")})
    telegram(f"⏸️ France Travail en pause jusqu'à {until:%H:%M} ({reason}). Reprise automatique.")
    log.warning("France Travail en pause jusqu'à %s : %s", until, reason)


def short_letter(o: Offer) -> str:
    """Texte pour le champ « lettre de motivation » (1500 caractères maximum chez France Travail)."""
    text = (o.lettre_courte or "").strip() if hasattr(o, "lettre_courte") else ""
    if not text:
        text = "Madame, Monsieur,\n\n" + (o.lettre or "").strip()
    if len(text) <= MAX_LETTER:
        return text
    closing = "\n\nBien cordialement,\n" + _name()
    budget = MAX_LETTER - len(closing)
    paras = [p for p in text.split("\n") if p.strip()]
    out = ""
    for p in paras:
        if len(out) + len(p) + 2 > budget:
            if len(out) < budget * 0.6:  # paragraphe trop long : on coupe à la dernière phrase complète
                room = budget - len(out)
                cut = p[:room]
                end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
                out += (cut[: end + 1] if end > 0 else cut.rsplit(" ", 1)[0]) + "\n\n"
            break
        out += p + "\n\n"
    return (out.strip() + closing).strip()[:MAX_LETTER]


def _name() -> str:
    from .profile import load_profile

    ident = load_profile().get("identite", {}) or {}
    return f"{ident.get('prenom', '')} {ident.get('nom', '')}".strip()


CONNECTING = threading.Event()  # une fenêtre de connexion (Edge normal) est ouverte par la personne


def _free_profile(profile_dir: Path) -> None:
    """Ferme un Edge resté ouvert sur le dossier de session de JobPilot (fenêtre de connexion oubliée,
    Edge resté en arrière-plan) : sinon le robot ne peut pas ouvrir ce même dossier et reste bloqué."""
    import os
    import subprocess
    if os.name != "nt" or CONNECTING.is_set():
        return
    lock = profile_dir / "lockfile"
    if not lock.exists():
        return
    try:
        lock.unlink()  # fichier oublié par un Edge déjà fermé
        return
    except OSError:
        pass  # vraiment utilisé par un Edge ouvert
    ps = ("Get-CimInstance Win32_Process -Filter \"name='msedge.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile_dir.name}*' -and $_.CommandLine -notlike '*--type=*' }} | "
          "ForEach-Object { $_.ProcessId }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=30,
                             creationflags=0x08000000).stdout
        pids = [x.strip() for x in out.split() if x.strip().isdigit()]
        for pid in pids:  # fermeture normale (les cookies sont enregistrés), puis forcée si besoin
            subprocess.run(["taskkill", "/PID", pid, "/T"], capture_output=True, timeout=15, creationflags=0x08000000)
        if pids:
            time.sleep(5)
            for pid in pids:
                subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True, timeout=15, creationflags=0x08000000)
            time.sleep(2)
            log.info("Edge resté ouvert sur %s fermé (%s)", profile_dir.name, ", ".join(pids))
    except Exception as e:
        log.info("Impossible de vérifier les fenêtres Edge : %s", e)


def _launch(p, profile_dir: Path | None = None):
    """Edge automatisé sur un dossier de session (France Travail par défaut, ou celui des sites)."""
    profile_dir = profile_dir or PROFILE_DIR
    profile_dir.mkdir(parents=True, exist_ok=True)
    _free_profile(profile_dir)
    headless = env("FT_HEADLESS", "1") == "1"
    kwargs = dict(user_data_dir=str(profile_dir), headless=headless, locale="fr-FR",
                  viewport={"width": 1280, "height": 900})
    for attempt in range(3):  # Edge peut être momentanément indisponible (mise à jour, autre fenêtre qui démarre)
        try:
            return p.chromium.launch_persistent_context(channel="msedge", **kwargs)
        except Exception:
            if attempt < 2:
                time.sleep(8)
    return p.chromium.launch_persistent_context(**kwargs)  # Chromium de Playwright s'il est installé


def _accept_cookies_min(page) -> None:
    for label in ("Continuer sans accepter", "Tout refuser", "Refuser"):
        try:
            btn = page.get_by_text(label, exact=False).first
            if btn.is_visible(timeout=1500):
                btn.click()
                return
        except Exception:
            pass


def _on_login_form(page) -> bool:
    return "/connexion" in page.url or "authentification-candidat" in page.url and "login" in page.url


def _first_visible(page, selectors: list[str], timeout: int = 1500):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=timeout):
                return loc
        except Exception:
            continue
    return None


def _read_code_from_mail(since: datetime) -> str:
    """Code de vérification France Travail reçu par e-mail (lecture IMAP de la boîte configurée)."""
    import email as emaillib
    import re
    import time as _t

    from .mailer import _body, _imap, configured

    if not configured():
        return ""
    for _ in range(12):  # jusqu'à 2 minutes
        try:
            m = _imap()
            m.select("INBOX", readonly=True)
            _, data = m.search(None, '(SINCE "%s")' % since.strftime("%d-%b-%Y"))
            for num in reversed(data[0].split()[-15:]):
                _, raw = m.fetch(num, "(BODY.PEEK[])")
                msg = emaillib.message_from_bytes(raw[0][1])
                frm = (msg.get("From") or "").lower()
                if "francetravail" not in frm and "pole-emploi" not in frm:
                    continue
                code = re.search(r"\b(\d{6})\b", _body(msg))
                if code:
                    m.logout()
                    return code.group(1)
            m.logout()
        except Exception as e:
            log.info("Lecture du code : %s", e)
        _t.sleep(10)
    return ""


def _login_if_needed(page) -> None:
    if not _on_login_form(page):
        return
    if not has_credentials():
        # connexion faite à la main, sans mot de passe enregistré : la session a expiré
        from .config import save_settings
        save_settings({"FT_SESSION_OK": ""})
        raise NeedsHuman("Session France Travail expirée : reconnecte-toi dans « Mes comptes ».")
    started = datetime.now() - timedelta(minutes=1)
    _accept_cookies_min(page)
    ident = _first_visible(page, ["#idToken1", "input[name=callback_0]", "input[autocomplete=username]"], 8000) \
        or page.get_by_label("Identifiant", exact=False).first
    ident.fill(env("FT_IDENTIFIANT"))
    pwd = _first_visible(page, ["#idToken2", "input[type=password]"], 2000)
    if pwd is None:
        btn = _first_visible(page, ["#loginButton_0", "button:has-text('Poursuivre')", "input[type=submit]"])
        if btn:
            btn.click()
        page.wait_for_timeout(2500)
        pwd = _first_visible(page, ["#idToken2", "input[type=password]"], 10000)
    if pwd is None:
        raise NeedsHuman("Page de connexion France Travail inattendue.")
    pwd.fill(env("FT_PASSWORD"))
    btn = _first_visible(page, ["#loginButton_0", "button:has-text('Se connecter')", "input[type=submit]", "button[type=submit]"])
    (btn or page.get_by_role("button", name="Se connecter").first).click()
    # Attendre que le formulaire disparaisse (la suite peut rester sur le même domaine)
    for _ in range(30):
        page.wait_for_timeout(1000)
        if page.locator("input[type=password]").count() == 0:
            break
    text = page.inner_text("body")[:3000].lower()
    if page.locator("input[type=password]").count() and ("incorrect" in text or "erron" in text):
        raise NeedsHuman("Identifiant ou mot de passe France Travail refusé.")
    # Code de vérification envoyé par e-mail ?
    if "code" in text and _first_visible(page, ["input[autocomplete=one-time-code]", "input[inputmode=numeric]", "input[type=text]"], 2000):
        code = _read_code_from_mail(started)
        if not code:
            raise NeedsHuman("France Travail demande un code de vérification : utilise le bouton « Me connecter à France Travail (fenêtre) ».")
        field = _first_visible(page, ["input[autocomplete=one-time-code]", "input[inputmode=numeric]", "input[type=text]"])
        field.fill(code)
        btn = _first_visible(page, ["button[type=submit]", "input[type=submit]", "button:has-text('Valider')", "button:has-text('Poursuivre')"])
        if btn:
            btn.click()
        page.wait_for_timeout(5000)
    if page.locator("input[type=password]").count():
        raise NeedsHuman("Connexion France Travail non aboutie (vérification supplémentaire ?). Utilise le bouton « Me connecter à France Travail (fenêtre) ».")
    # Pages intermédiaires éventuelles (consentements…) : on laisse l'appelant renaviguer vers la cible


def _in_personal_space(page) -> bool:
    """Vraiment sur l'espace personnel (et pas sur une page de connexion dont l'adresse le mentionne)."""
    from urllib.parse import urlparse

    u = urlparse(page.url)
    if u.netloc != "candidat.francetravail.fr" or not u.path.startswith("/espacepersonnel"):
        return False
    try:
        return page.locator("input[type=password]").count() == 0
    except Exception:
        return False


def connect_interactive(timeout_s: int = 600) -> dict:
    """Ouvre une fenêtre visible pour se connecter à la main (code, captcha…). La session est ensuite mémorisée."""
    from playwright.sync_api import sync_playwright

    with _lock, sync_playwright() as p:
        old = env("FT_HEADLESS", "1")
        import os
        os.environ["FT_HEADLESS"] = "0"
        from . import config as _cfg
        s = _cfg.load_settings()
        s_headless = s.get("FT_HEADLESS")
        _cfg.save_settings({"FT_HEADLESS": "0"})
        try:
            ctx = _launch(p)
        finally:
            _cfg.save_settings({"FT_HEADLESS": s_headless or old})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if has_credentials() and _on_login_form(page):
                try:
                    _login_if_needed(page)
                except NeedsHuman:
                    pass  # la personne termine à la main dans la fenêtre
            stable = 0
            for _ in range(timeout_s // 2):
                page.wait_for_timeout(2000)
                if _in_personal_space(page):
                    stable += 1
                    if stable >= 3:  # 6 secondes d'affilée sur l'espace personnel
                        from .config import save_settings
                        save_settings({"FT_SESSION_OK": datetime.now().isoformat(timespec="minutes")})
                        return {"ok": True, "message": "Connecté à France Travail. La connexion est mémorisée pour les envois automatiques."}
                else:
                    stable = 0
            return {"ok": False, "message": "Connexion non terminée dans la fenêtre (délai dépassé)."}
        finally:
            ctx.close()


def verify_session() -> dict:
    """Vérifie sans fenêtre que la session France Travail est ouverte (après « Se connecter »)."""
    from playwright.sync_api import sync_playwright
    from .config import save_settings
    ok = False
    try:
        with _lock, sync_playwright() as p:
            ctx = _launch(p)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
                for _ in range(6):
                    page.wait_for_timeout(2000)
                    if _in_personal_space(page):
                        ok = True
                        break
                if not ok and has_credentials() and _on_login_form(page):
                    try:
                        _login_if_needed(page)
                        page.wait_for_timeout(3000)
                        ok = _in_personal_space(page)
                    except Exception:
                        ok = False
            finally:
                ctx.close()
    except Exception as e:
        log.info("Vérification France Travail impossible : %s", e)
        return {"ok": False, "message": f"Vérification impossible : {str(e)[:120]}"}
    save_settings({"FT_SESSION_OK": datetime.now().isoformat(timespec="minutes") if ok else ""})
    return {"ok": ok, "message": "France Travail : connecté." if ok else
            "France Travail : pas connecté. Clique « Se connecter » et va jusqu'à ton espace personnel avant de fermer la fenêtre."}


def _force_check(page, selector: str) -> bool:
    """Coche une case même si la vraie case est masquée derrière un dessin (cas de France Travail)."""
    el = page.locator(selector).first
    try:
        if el.is_checked():
            return True
    except Exception:
        pass
    el_id = selector[1:] if selector.startswith("#") else ""
    if el_id:
        try:
            lab = page.locator(f'label[for="{el_id}"]').first
            lab.scroll_into_view_if_needed(timeout=5000)
            lab.click(timeout=5000)
        except Exception:
            pass
    try:
        if not el.is_checked():
            page.evaluate("s => { const e = document.querySelector(s); if (e && !e.checked) e.click(); }", selector)
        if not el.is_checked():
            page.evaluate("""s => { const e = document.querySelector(s); e.checked = true;
                e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); }""", selector)
        return el.is_checked()
    except Exception:
        return False


CV_LIST = "[data-jp-cv] "
TAG_CV_LIST = """() => { for (const lg of document.querySelectorAll('legend')) {
    if (/lection d.{0,3}un CV/i.test(lg.textContent)) { const f = lg.closest('fieldset') || lg.parentElement; f.setAttribute('data-jp-cv', '1'); return true; } }
  return false; }"""


def _select_cv_item(page, stem: str) -> bool:
    """Sélectionne dans la liste le CV dont le nom contient `stem` (ou le plus récent). True si sélectionné."""
    page.evaluate(TAG_CV_LIST)
    items = page.locator(CV_LIST + "li")
    n = items.count()
    if n == 0:
        return False
    target = None
    for i in range(n):
        txt = (items.nth(i).inner_text() or "").lower()
        if stem.lower()[:14] in txt.replace(" ", "_"):
            target = i
    if target is None:
        return False
    item = items.nth(target)
    radio = item.locator("input[type=radio], input[type=checkbox]").first
    if radio.count() == 0:
        # Pas de bouton radio : le CV unique est utilisé d'office
        return True
    rid = radio.get_attribute("id")
    if rid and _force_check(page, f"#{rid}"):
        return True
    try:
        item.click(timeout=3000)
    except Exception:
        pass
    try:
        if not radio.is_checked():
            radio.check(force=True)
        return radio.is_checked()
    except Exception:
        return False


def _attach_cv(page, cv_path: Path) -> None:
    """Réutilise le CV déjà déposé sur France Travail, sinon le dépose (avec l'étape « Valider »)."""
    if not page.evaluate(TAG_CV_LIST):
        # la zone se charge parfois tard ou plus bas dans la page
        try:
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(3000)
        except Exception:
            pass
    if not page.evaluate(TAG_CV_LIST):
        # variante du formulaire sans liste de CV : simple champ « Joindre un CV »
        if page.locator("input[type=file]").count():
            page.locator("input[type=file]").first.set_input_files(str(cv_path))
            page.wait_for_timeout(2500)
            return
        raise RuntimeError("zone « Sélection d'un CV » introuvable : candidature non envoyée")
    if _select_cv_item(page, cv_path.stem):
        return
    page.locator("input[type=file]").first.set_input_files(str(cv_path))
    # France Travail affiche alors « Intitulé du fichier » + Annuler / Valider
    validated = False
    for _ in range(40):
        page.wait_for_timeout(1000)
        btn = page.locator("button:has-text('Valider')").first
        try:
            if btn.is_visible(timeout=300):
                btn.scroll_into_view_if_needed(timeout=3000)
                btn.click(timeout=5000)
                validated = True
                break
        except Exception:
            continue
    for _ in range(30):
        page.wait_for_timeout(1000)
        if _select_cv_item(page, cv_path.stem):
            return
    raise RuntimeError("le CV n'apparaît pas dans la liste après l'envoi" + ("" if validated else " (bouton « Valider » non trouvé)")
                       + " : candidature non envoyée")


def _click_send(page) -> None:
    btn = page.locator("button[type=submit]:has-text('Envoyer')").last
    try:
        btn.scroll_into_view_if_needed(timeout=5000)
        btn.click(timeout=10000)
    except Exception:
        page.evaluate("""() => { const b = [...document.querySelectorAll('button[type=submit]')]
            .filter(x => /Envoyer/.test(x.innerText)).pop(); if (b) b.click(); }""")


def apply_offer(offer_id: int, dry_run: bool = False) -> dict:
    """Postule à une offre France Travail. dry_run=True remplit tout sans cliquer sur « Envoyer »."""
    from playwright.sync_api import sync_playwright

    if not configured():
        return {"ok": False, "message": "Identifiant ou mot de passe France Travail manquant (Réglages)."}
    if not CV_PATH.exists():
        return {"ok": False, "message": "CV non importé."}
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o or not o.lettre:
            return {"ok": False, "message": "offre introuvable ou lettre non rédigée"}
        from . import activity
        activity.set(f"Candidature en cours sur France Travail : {o.titre} — {o.entreprise or 'entreprise'}")
        ref = o.source_id
        letter = short_letter(o)
    cv_named = CV_PATH.parent / f"CV_{_name().replace(' ', '_') or 'Candidat'}.pdf"
    from .cvs import cv_for
    cv_named.write_bytes(cv_for(o.titre, CV_PATH).read_bytes())
    PROOFS.mkdir(exist_ok=True)
    proof = PROOFS / f"ft_{ref}.png"
    with _lock, sync_playwright() as p:
        ctx = _launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(f"{BASE}/candidature/postulerenligne/{ref}", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
            _login_if_needed(page)
            if "postulerenligne" not in page.url or _on_login_form(page):
                page.goto(f"{BASE}/candidature/postulerenligne/{ref}", wait_until="domcontentloaded", timeout=45000)
            _accept_cookies_min(page)
            textarea = page.locator("#lettre-motivation")
            try:
                textarea.wait_for(timeout=20000)
            except Exception:
                url = page.url
                try:
                    txt = page.inner_text("body")[:6000].lower()
                except Exception:
                    txt = ""
                # même sur la page « postuler », France Travail affiche « L'offre … n'est plus en ligne »
                if "déjà postulé" in txt or "deja postule" in txt or "vous avez postulé" in txt:
                    raise OfferUnavailable("déjà postulé à cette offre")
                if "n'est plus disponible" in txt or "plus en ligne" in txt or "expir" in txt or "n'existe plus" in txt:
                    raise OfferUnavailable("offre retirée par le recruteur")
                if "/offres/recherche/detail" in url or "postulerenligne" not in url:
                    raise OfferUnavailable("cette offre ne se postule pas en ligne sur France Travail")
                raise
            _attach_cv(page, cv_named)
            textarea.scroll_into_view_if_needed()
            textarea.fill(letter)
            if not _force_check(page, "#confirmcoordonnees"):
                raise RuntimeError("impossible de cocher la confirmation des coordonnées")
            page.wait_for_timeout(random.randint(800, 2000))
            if dry_run:
                page.screenshot(path=str(proof), full_page=True)
                return {"ok": True, "message": "Simulation : formulaire rempli, rien n'a été envoyé.", "preuve": str(proof)}
            _click_send(page)
            page.wait_for_timeout(8000)
            body = page.inner_text("body")[:4000].lower()
            page.screenshot(path=str(proof), full_page=True)
            ok = any(k in body for k in ("bien été envoyée", "a été envoyée", "candidature envoyée", "merci pour votre candidature"))
            if not ok and "postulerenligne" in page.url and "lettre-motivation" in page.content():
                raise RuntimeError("le formulaire est resté affiché après l'envoi (champ manquant ?)")
        except (NeedsHuman, OfferUnavailable):
            raise
        except Exception as e:
            try:
                page.screenshot(path=str(proof), full_page=True)
            except Exception:
                pass
            from . import bugs
            bugs.record("candidature_ft", f"{type(e).__name__} : {e}", site="francetravail.fr", offer_id=offer_id)
            return {"ok": False, "message": f"échec : {e}"[:300], "preuve": str(proof)}
        finally:
            ctx.close()
            cv_named.unlink(missing_ok=True)
    now = datetime.now()
    with get_session() as s:
        o = s.get(Offer, offer_id)
        o.statut, o.canal, o.date_candidature, o.maj_le = "Postulé", "France Travail", now, now
        o.prochaine_action = ""
        o.historique += f"\n{now:%d/%m %H:%M} candidature envoyée via France Travail (preuve : {proof.name})"
        s.add(o)
        s.add(MailLog(sens="envoye", type="francetravail", offer_id=o.id, objet=o.titre))
        s.commit()
    return {"ok": True, "message": "Candidature envoyée via France Travail.", "preuve": str(proof)}


def apply_next() -> dict:
    """Appelé par le planificateur : écarte d'abord les offres d'entreprises déjà contactées, puis postule à une offre."""
    res = {}
    for _ in range(15):
        res = _apply_next_once()
        if res.get("message") != "entreprise déjà contactée récemment":
            return res
    return res


def _apply_next_once() -> dict:
    if env("FT_AUTO", "1") != "1" or not configured():
        return {"ok": False, "message": "désactivé ou non configuré"}
    if paused_until():
        return {"ok": False, "message": f"en pause jusqu'à {paused_until():%H:%M}"}
    if not in_ft_window():
        return {"ok": False, "message": "hors plage horaire France Travail"}
    if sent_today() >= daily_quota():
        return {"ok": False, "message": f"quota France Travail du jour atteint ({daily_quota()})"}
    with get_session() as s:
        # identifiant purement numérique = offre partenaire : jamais postulable via France Travail
        o = s.exec(select(Offer).where(Offer.statut == "En file", Offer.source == "france_travail",
                                       Offer.mode_candidature == "francetravail", Offer.lettre != "",
                                       Offer.source_id.op("GLOB")("*[A-Za-z]*"))
                   .order_by(Offer.date_publication.desc(), Offer.score.desc())).first()  # la plus récente d'abord
        from .dedup import already_contacted
        if o and o.entreprise:
            if already_contacted(s, o):
                o.statut = "Ignorée"
                o.notes = (o.notes + "\nDéjà candidaté chez cette entreprise il y a moins de 30 jours.").strip()
                s.add(o)
                s.commit()
                return {"ok": False, "message": "entreprise déjà contactée récemment"}
    if not o:
        return {"ok": False, "message": "rien à envoyer"}
    try:
        res = apply_offer(o.id)
    except NeedsHuman as e:
        pause(6, str(e))  # disjoncteur : captcha / vérification → on laisse reposer le compte
        from . import bugs
        bugs.record("candidature_ft", str(e), site="francetravail.fr", offer_id=o.id)
        return {"ok": False, "message": str(e)}
    except OfferUnavailable as e:
        # problème propre à cette offre : on la sort de la file et on passe à la suivante, sans pause
        with get_session() as s:
            x = s.get(Offer, o.id)
            now = datetime.now()
            if "déjà postulé" in str(e):
                x.statut, x.canal, x.date_candidature = "Postulé", "France Travail", x.date_candidature or now
                x.prochaine_action = ""
            elif "retirée" in str(e):
                x.statut, x.prochaine_action = "Ignorée", ""
                x.notes = ((x.notes or "") + "\nOffre retirée par le recruteur (plus en ligne).").strip()
            else:
                x.statut = "Action requise"
                x.mode_candidature = "site"
                x.prochaine_action = "Voir l'annonce : candidature hors France Travail (lettre prête)"
            x.historique += f"\n{now:%d/%m %H:%M} France Travail : {e}"
            x.maj_le = now
            s.add(x)
            s.commit()
        return {"ok": False, "message": f"offre sautée : {e}"}
    from .config import save_settings
    if res["ok"]:
        save_settings({"FT_FAILS": "0"})
        return res
    fails = env_int("FT_FAILS", 0) + 1
    save_settings({"FT_FAILS": str(fails)})
    low = res["message"].lower()
    if any(w in low for w in ("captcha", "robot", "trop de", "too many", "429", "bloqu")):
        pause(6, f"signal anti-robot : {res['message'][:80]}")
        save_settings({"FT_FAILS": "0"})
    elif fails >= 3:
        pause(1, f"{fails} échecs de suite : {res['message'][:80]}")  # courte pause, puis on reprend
        save_settings({"FT_FAILS": "0"})
    with get_session() as s:
        x = s.get(Offer, o.id)
        prev = x.historique.count("échec France Travail")
        x.historique += f"\n{datetime.now():%d/%m %H:%M} échec France Travail : {res['message']}"
        if prev >= 1:
            x.statut = "Action requise"
            x.prochaine_action = "Postuler à la main sur France Travail (échec automatique)"
        else:
            x.score = (x.score or 0) - 50  # repasse en fin de file : la suivante est tentée d'abord
        s.add(x)
        s.commit()
    return res


def test_login() -> dict:
    """Vérifie la connexion (sans postuler)."""
    from playwright.sync_api import sync_playwright

    if not configured():
        return {"ok": False, "message": "Renseigne ton identifiant et ton mot de passe France Travail."}
    try:
        with _lock, sync_playwright() as p:
            ctx = _launch(p)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
                _login_if_needed(page)
                page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
                ok = _in_personal_space(page)
            finally:
                ctx.close()
        return {"ok": ok, "message": "Connexion France Travail OK." if ok else "Connexion impossible : vérifie l'identifiant et le mot de passe."}
    except NeedsHuman as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        return {"ok": False, "message": f"Erreur : {e}"[:300]}


def _open_personal_space(page) -> bool:
    """Ouvre l'espace personnel (en se reconnectant avec les identifiants enregistrés si besoin)."""
    page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
    for _ in range(6):
        page.wait_for_timeout(2000)
        if _in_personal_space(page):
            return True
    if has_credentials():
        try:
            _login_if_needed(page)
            page.goto(f"{BASE}/espacepersonnel/", wait_until="domcontentloaded", timeout=45000)
            for _ in range(5):
                page.wait_for_timeout(2000)
                if _in_personal_space(page):
                    return True
        except Exception as e:  # noqa: BLE001
            log.info("Connexion France Travail : %s", e)
    return False


def explore_candidatures() -> dict:
    """Diagnostic : ouvre « Mes candidatures » dans l'espace France Travail (session existante, sans rien envoyer)
    et enregistre la page (HTML + capture) dans data/preuves pour en étudier la structure."""
    from playwright.sync_api import sync_playwright
    out = {"ok": False, "pages": []}
    try:
        with _lock, sync_playwright() as p:
            ctx = _launch(p)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                if not _open_personal_space(page):
                    try:
                        page.screenshot(path=str(PROOFS / "ft_candidatures_echec.png"), full_page=True)
                    except Exception:
                        pass
                    return {"ok": False, "message": f"pas connecté à France Travail ({page.url[:120]})"}
                links = page.eval_on_selector_all("a", "els => els.map(a => [a.innerText.trim().slice(0,80), a.href]).filter(x => /candidat/i.test(x[0] + ' ' + x[1]))")
                out["liens"] = links[:40]
                targets = [h for t, h in links if re.search(r"mes candidatures|candidatures et propositions", t, re.I) and h]
                targets += [f"{BASE}/espacepersonnel/notifications/", f"{BASE}/candidature/mescandidatures",
                            f"{BASE}/mescandidatures", f"{BASE}/espacepersonnel/mescandidatures",
                            f"{BASE}/candidatures/", f"{BASE}/mes-candidatures/"]
                for i, h in enumerate(targets[:7]):
                    page.goto(h, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(5000)
                    for _ in range(3):
                        page.mouse.wheel(0, 4000)
                        page.wait_for_timeout(800)
                    name = f"ft_candidatures_{i}"
                    (PROOFS / f"{name}.html").write_text(page.content(), encoding="utf-8")
                    page.screenshot(path=str(PROOFS / f"{name}.png"), full_page=True)
                    crumbs = page.eval_on_selector_all("a", "els => els.map(a => [a.innerText.trim().slice(0,60), a.href]).filter(x => /candidat|proposition/i.test(x[0]))")
                    out["pages"].append({"demande": h, "url": page.url, "titre": page.title()[:80], "fichier": name,
                                         "liens": crumbs[:15], "texte": page.inner_text("body")[:600]})
                out["ok"] = True
            finally:
                ctx.close()
    except Exception as e:
        out["message"] = f"{type(e).__name__} : {e}"[:300]
    return out


# ---------- Réponses dans l'espace France Travail ----------
# Les recruteurs qui reçoivent une candidature via France Travail répondent souvent dans l'espace personnel
# (« Mes candidatures et propositions »), pas par e-mail : on lit ces statuts et on les rattache aux offres.

_FT_LIST_JS = """els => els.map(li => {
  const a = li.querySelector('h3 a');
  const q = s => (li.querySelector(s) || {}).textContent || '';
  return {id: a ? a.id : '', titre: a ? a.textContent.replace('(voir le détail de la candidature)', '').replace(/\s+/g, ' ').trim() : '',
          employeur: q('.emphasis').trim(), description: q('.description').replace(/\\s+/g, ' ').trim(),
          etat: q('.state-text').trim()};
})"""

FT_STATE_MAP = [  # (motif de l'état affiché par France Travail, catégorie JobPilot, texte pour la personne)
    (r"non retenue|refus", "refus", "Le recruteur n'a pas retenu ta candidature (espace France Travail)."),
    (r"retenue|s[ée]lectionn|entretien|pr[ée]s[ée]lection", "entretien",
     "Le recruteur a retenu ta candidature : ouvre le détail dans ton espace France Travail pour la suite."),
    (r"consult[ée]e|vue par", "accuse_reception", "Le recruteur a consulté ta candidature (espace France Travail)."),
    (r"cl[ôo]tur", "cloturee", "Offre clôturée sur France Travail, sans réponse du recruteur."),
]


def parse_ft_date(txt: str):
    m = re.search(r"envoy[ée]e le\s*(\d{2})/(\d{2})/(\d{4})\s*à\s*(\d{1,2})h(\d{2})", txt or "")
    if not m:
        return None
    d, mo, y, h, mi = map(int, m.groups())
    return datetime(y, mo, d, h, mi)


def _norm(t: str) -> str:
    from .connectors.base import normalize
    return normalize(t or "")


def match_ft_candidature(item: dict, offers: list) -> object | None:
    """Retrouve l'offre JobPilot d'une candidature affichée par France Travail (intitulé + employeur + date)."""
    sent = parse_ft_date(item.get("description", ""))
    t, e = _norm(item.get("titre")), _norm(item.get("employeur"))
    cands = [o for o in offers if _norm(o.titre) == t]
    if e:
        same = [o for o in cands if not o.entreprise or _norm(o.entreprise) == e]
        cands = same or cands
    if sent:
        near = [o for o in cands if o.date_candidature and abs((o.date_candidature - sent).total_seconds()) < 3 * 3600]
        if near:
            return min(near, key=lambda o: abs((o.date_candidature - sent).total_seconds()))
    return cands[0] if len(cands) == 1 else None


def apply_ft_states(items: list[dict]) -> dict:
    """Enregistre les nouveaux statuts (refus, candidature retenue, consultée) comme des réponses."""
    from .mailer import CATEGORY_STATUS
    out = {"lues": len(items), "rattachees": 0, "nouvelles": 0}
    with get_session() as s:
        offers = s.exec(select(Offer).where(Offer.date_candidature.is_not(None),
                                            Offer.date_candidature >= datetime.now() - timedelta(days=120))).all()
        for it in items:
            o = match_ft_candidature(it, offers)
            if not o:
                continue
            out["rattachees"] += 1
            etat = it.get("etat", "")
            for motif, cat, texte in FT_STATE_MAP:
                if re.search(motif, etat, re.I):
                    break
            else:
                continue
            mid = f"ft-{it.get('id')}-{cat}"
            if s.exec(select(MailLog).where(MailLog.message_id == mid)).first():
                continue
            s.add(MailLog(sens="recu", type="reponse", offer_id=o.id, message_id=mid, expediteur="France Travail",
                          objet=f"{o.titre} — {etat.capitalize()}", categorie=cat, resume=texte,
                          action="Voir le détail dans ton espace France Travail (Mes candidatures)" if cat == "entretien" else ""))
            new = "Sans réponse" if cat == "cloturee" else CATEGORY_STATUS.get(cat)
            if new in ("Vu", "Sans réponse") and o.statut not in ("Postulé", "Relancé", "Vu"):
                new = None
            if new:
                o.statut = new
            o.maj_le = datetime.now()
            o.historique = (o.historique or "") + f"\n{datetime.now():%d/%m %H:%M} France Travail : {etat}"
            s.add(o)
            out["nouvelles"] += 1
            if cat == "entretien":
                telegram(f"🎉 France Travail : candidature retenue — {o.titre} ({o.entreprise or 'entreprise'})")
        s.commit()
    return out


def sync_candidatures(max_more: int = 15) -> dict:
    """Lit « Mes candidatures » dans l'espace France Travail (sans rien envoyer) et met à jour les statuts."""
    from playwright.sync_api import sync_playwright
    if not configured():
        return {"ok": False, "message": "France Travail n'est pas connecté"}
    items: list[dict] = []
    try:
        with _lock, sync_playwright() as p:
            ctx = _launch(p)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                if not _open_personal_space(page):
                    return {"ok": False, "message": "pas connecté à France Travail"}
                page.goto(f"{BASE}/candidature/mescandidatures", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_selector("li.candidature", timeout=30000)
                for _ in range(max_more):
                    more = page.get_by_text("Afficher plus de candidatures", exact=False)
                    if more.count() == 0 or not more.first.is_visible():
                        break
                    n = page.locator("li.candidature").count()
                    more.first.click()
                    try:
                        page.wait_for_function(f"document.querySelectorAll('li.candidature').length > {n}", timeout=15000)
                    except Exception:
                        break
                items = page.eval_on_selector_all("li.candidature", _FT_LIST_JS)
            finally:
                ctx.close()
    except Exception as e:  # noqa: BLE001
        log.info("Lecture des candidatures France Travail : %s", e)
        return {"ok": False, "message": f"{type(e).__name__} : {e}"[:200]}
    res = apply_ft_states(items)
    etats: dict[str, int] = {}
    for it in items:
        etats[it.get("etat", "?")] = etats.get(it.get("etat", "?"), 0) + 1
    res.update({"ok": True, "etats": etats})
    log.info("Espace France Travail : %s candidatures lues, %s rattachées, %s nouveaux statuts",
             res["lues"], res["rattachees"], res["nouvelles"])
    return res
