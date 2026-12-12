"""Envoi des candidatures par e-mail (SMTP) et lecture des réponses (IMAP)."""
from __future__ import annotations

import email
import imaplib
import logging
import re
import smtplib
import ssl
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlmodel import col, func, select

from .config import CV_PATH, env, env_int
from .connectors.base import normalize
from .db import MailLog, Offer, get_session
from .llm import ask_json
from .notify import telegram

log = logging.getLogger(__name__)
PARIS = ZoneInfo("Europe/Paris")

PROVIDERS = {
    "gmail.com": ("smtp.gmail.com", "465", "imap.gmail.com"),
    "googlemail.com": ("smtp.gmail.com", "465", "imap.gmail.com"),
    "outlook.fr": ("smtp-mail.outlook.com", "587", "outlook.office365.com"),
    "outlook.com": ("smtp-mail.outlook.com", "587", "outlook.office365.com"),
    "hotmail.fr": ("smtp-mail.outlook.com", "587", "outlook.office365.com"),
    "hotmail.com": ("smtp-mail.outlook.com", "587", "outlook.office365.com"),
    "live.fr": ("smtp-mail.outlook.com", "587", "outlook.office365.com"),
    "yahoo.fr": ("smtp.mail.yahoo.com", "465", "imap.mail.yahoo.com"),
    "yahoo.com": ("smtp.mail.yahoo.com", "465", "imap.mail.yahoo.com"),
    "orange.fr": ("smtp.orange.fr", "465", "imap.orange.fr"),
    "free.fr": ("smtp.free.fr", "465", "imap.free.fr"),
    "sfr.fr": ("smtp.sfr.fr", "465", "imap.sfr.fr"),
    "laposte.net": ("smtp.laposte.net", "465", "imap.laposte.net"),
    "icloud.com": ("smtp.mail.me.com", "587", "imap.mail.me.com"),
}


def provider_for(address: str) -> tuple[str, str, str] | None:
    return PROVIDERS.get(address.split("@")[-1].lower()) if "@" in address else None


def configured() -> bool:
    return bool(env("EMAIL_ADDRESS") and env("EMAIL_APP_PASSWORD"))


# ---------- Envoi ----------
def _smtp_connect(host: str, port: int):
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        s.ehlo()
        s.starttls(context=ssl.create_default_context())
        s.ehlo()
    return s


def _smtp():
    host, port = env("SMTP_HOST"), int(env("SMTP_PORT", "465"))
    user, pwd = env("EMAIL_ADDRESS"), env("EMAIL_APP_PASSWORD").replace(" ", "")
    try:
        s = _smtp_connect(host, port)
    except (smtplib.SMTPServerDisconnected, ssl.SSLError, ConnectionError, OSError):
        # mauvais couple port / chiffrement : on essaie l'autre (465 SSL <-> 587 STARTTLS)
        other = 587 if port == 465 else 465
        s = _smtp_connect(host, other)
        from .config import save_settings
        save_settings({"SMTP_PORT": str(other)})
    s.login(user, pwd)
    return s


def _sender_name() -> str:
    from .profile import load_profile

    ident = load_profile().get("identite", {}) or {}
    return f"{ident.get('prenom', '')} {ident.get('nom', '')}".strip()


def send_mail(to: str, subject: str, body: str, attachments: list[Path] = (), in_reply_to: str = "") -> str:
    msg = EmailMessage()
    sender = env("EMAIL_ADDRESS")
    name = _sender_name()
    msg["From"] = f"{name} <{sender}>" if name else sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    for p in attachments:
        p = Path(p)
        if p.exists():
            msg.add_attachment(p.read_bytes(), maintype="application", subtype="pdf", filename=p.name)
    with _smtp() as s:
        s.send_message(msg)
    return msg["Message-ID"]


def test_connection() -> dict:
    if not configured():
        return {"ok": False, "message": "Adresse e-mail ou mot de passe d'application manquant."}
    try:
        mid = send_mail(env("EMAIL_ADDRESS"), "JobPilot – test d'envoi",
                        "Ceci est un e-mail de test envoyé par JobPilot. Tout fonctionne.")
        with get_session() as s:
            s.add(MailLog(sens="envoye", type="test", message_id=mid, destinataire=env("EMAIL_ADDRESS"), objet="test"))
            s.commit()
        imap = _imap()
        imap.logout()
        return {"ok": True, "message": "Envoi et lecture OK : un e-mail de test vient d'arriver dans ta boîte."}
    except smtplib.SMTPAuthenticationError:
        return {"ok": False, "message": "Identifiants refusés : il faut un « mot de passe d'application » (pas ton mot de passe habituel). "
                + _help_for(env("EMAIL_ADDRESS"))}
    except Exception as e:
        return {"ok": False, "message": f"Erreur : {str(e)[:120]}. " + _help_for(env("EMAIL_ADDRESS"), str(e))}


MICROSOFT = ("outlook.", "hotmail.", "live.", "msn.")


def _help_for(address: str, err: str = "") -> str:
    dom = address.split("@")[-1].lower() if "@" in address else ""
    if dom.startswith(MICROSOFT):
        return ("Microsoft (Hotmail / Outlook / Live) n'autorise plus les logiciels comme JobPilot à envoyer avec un mot de passe : "
                "utilise plutôt une adresse Gmail (gratuite) pour JobPilot.")
    if dom in ("gmail.com", "googlemail.com"):
        return ("Gmail : active la validation en deux étapes sur ton compte Google, puis crée un mot de passe d'application sur "
                "myaccount.google.com/apppasswords et colle les 16 lettres ici.")
    if dom and dom not in PROVIDERS:
        return (f"Ta messagerie ({dom}) n'est pas reconnue automatiquement : renseigne le serveur d'envoi (SMTP) et de lecture (IMAP) "
                "indiqués par ton fournisseur, ou utilise une adresse Gmail.")
    return "Vérifie l'adresse et le mot de passe d'application de ta messagerie."


def file_name_safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text)[:40]


def daily_quota(now: datetime | None = None) -> int:
    """Montée en charge : RAMP_START/jour la 1re semaine, +RAMP_STEP chaque semaine, plafonné."""
    now = now or datetime.now()
    with get_session() as s:
        first = s.exec(select(func.min(MailLog.date)).where(MailLog.sens == "envoye", MailLog.type.in_(["candidature", "relance"]))).one()
    weeks = 0 if not first else max(0, (now - first).days // 7)
    return min(env_int("MAX_EMAILS_DAY", 80), env_int("RAMP_START", 20) + weeks * env_int("RAMP_STEP", 20))


def sent_today(now: datetime | None = None) -> int:
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with get_session() as s:
        return s.exec(select(func.count()).select_from(MailLog).where(
            MailLog.sens == "envoye", MailLog.type.in_(["candidature", "relance"]), MailLog.date >= start)).one()


def parse_hours(text: str) -> tuple[int, int] | None:
    """« 08:30-18:30 », « 8h-20h », « 8h30 - 22h », « 00:00-23:59 », « 9-0 »… → minutes de début et de fin.
    Une fin à 0h (« 00:00 », « 24h ») veut dire minuit le soir."""
    import re as _re
    parts = _re.findall(r"(\d{1,2})\s*(?:[:hH.]\s*(\d{2})?)?", text or "")
    if len(parts) < 2:
        return None
    (ha, ma), (hb, mb) = parts[0], parts[1]
    start = int(ha) % 24 * 60 + int(ma or 0)
    end = int(hb) * 60 + int(mb or 0)
    if end == 0 or end >= 24 * 60:
        end = 24 * 60
    return start, end


def in_send_window(now: datetime | None = None) -> bool:
    now = now or datetime.now(PARIS)
    if env("SEND_WEEKDAYS_ONLY", "1") == "1" and now.weekday() >= 5:
        return False
    rng = parse_hours(env("SEND_HOURS", "08:30-18:30"))
    if not rng:
        return True
    start, end = rng
    minutes = now.hour * 60 + now.minute
    if start <= end:
        return start <= minutes <= end
    return minutes >= start or minutes <= end  # plage de nuit, ex. 20:00-06:00


def next_window_start(now: datetime | None = None) -> str:
    """Heure (texte) à laquelle les envois reprendront."""
    now = now or datetime.now(PARIS)
    rng = parse_hours(env("SEND_HOURS", "08:30-18:30")) or (510, 1110)
    h, m = divmod(rng[0], 60)
    weekend = env("SEND_WEEKDAYS_ONLY", "1") == "1" and (now.weekday() >= 5 or (now.weekday() == 4 and now.hour * 60 + now.minute > rng[1]))
    return ("lundi " if weekend else "") + f"{h:02d}:{m:02d}"


def can_send() -> tuple[bool, str]:
    if not configured():
        return False, "e-mail non configuré"
    if not CV_PATH.exists():
        return False, "CV non importé"
    if sent_today() >= daily_quota():
        return False, f"quota du jour atteint ({daily_quota()})"
    return True, ""


def send_application(offer_id: int, force_window: bool = False) -> dict:
    """Envoie la candidature d'une offre ayant un e-mail de contact et une lettre prête."""
    ok, why = can_send()
    if not ok:
        return {"ok": False, "message": why}
    if not force_window and not in_send_window():
        return {"ok": False, "message": "hors plage horaire d'envoi"}
    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o or not o.contact_email or not o.lettre_pdf:
            return {"ok": False, "message": "offre sans e-mail de contact ou sans lettre"}
        if o.statut not in ("En file", "À valider", "Échec envoi"):
            return {"ok": False, "message": f"statut « {o.statut} » : déjà traitée"}
        # Pas plus d'une candidature par entreprise sur 30 jours
        from .dedup import already_contacted
        if o.entreprise:
            if already_contacted(s, o):
                o.statut, o.notes = "Ignorée", (o.notes + "\nDéjà candidaté chez cette entreprise il y a moins de 30 jours.").strip()
                s.add(o)
                s.commit()
                return {"ok": False, "message": "déjà candidaté chez cette entreprise récemment"}
        from . import activity
        activity.set(f"Envoi par e-mail : {o.titre} — {o.entreprise or o.contact_email}")
        name = file_name_safe(_sender_name() or "Candidat")
        cv_named = CV_PATH.parent / f"CV_{name}.pdf"
        from .cvs import cv_for
        cv_named.write_bytes(cv_for(o.titre, CV_PATH).read_bytes())
        letter_named = Path(o.lettre_pdf).parent / f"Lettre_motivation_{name}_{o.id}.pdf"
        letter_named.write_bytes(Path(o.lettre_pdf).read_bytes())
        try:
            mid = send_mail(o.contact_email, o.email_objet, o.email_corps, [cv_named, letter_named])
        except Exception as e:
            from . import bugs
            bugs.record("envoi_email", f"{type(e).__name__} : {e}", site=o.contact_email.split("@")[-1], offer_id=o.id)
            o.statut = "Échec envoi"
            o.historique += f"\n{datetime.now():%d/%m %H:%M} échec d'envoi : {e}"
            s.add(o)
            s.commit()
            return {"ok": False, "message": f"échec : {e}"}
        finally:
            letter_named.unlink(missing_ok=True)
        now = datetime.now()
        o.message_id, o.statut, o.canal, o.date_candidature, o.maj_le = mid, "Postulé", "E-mail", now, now
        o.prochaine_action = f"Relance auto le {(now + timedelta(days=env_int('FOLLOWUP_DAYS', 10))):%d/%m}"
        o.historique += f"\n{now:%d/%m %H:%M} candidature envoyée à {o.contact_email}"
        s.add(o)
        s.add(MailLog(sens="envoye", type="candidature", offer_id=o.id, message_id=mid,
                      destinataire=o.contact_email, objet=o.email_objet))
        s.commit()
    return {"ok": True, "message": "Candidature envoyée."}


def send_next() -> dict:
    """Appelé régulièrement par le planificateur : envoie UNE candidature si tout est réuni."""
    if env("AUTO_SEND", "1") != "1":
        return {"ok": False, "message": "envoi automatique désactivé"}
    ok, why = can_send()
    if not ok or not in_send_window():
        return {"ok": False, "message": why or "hors plage horaire"}
    from .spontaneous import spontaneous_today

    with get_session() as s:
        q = select(Offer).where(Offer.statut == "En file", Offer.contact_email != "", Offer.lettre_pdf != "")
        if spontaneous_today() >= env_int("SPONT_MAX_DAY", 30):
            q = q.where(Offer.source != "spontanee")
        fresh = Offer.date_publication >= datetime.now() - timedelta(hours=48)  # offres récentes d'abord
        o = s.exec(q.order_by(fresh.desc(), col(Offer.date_publication).desc(), col(Offer.score).desc())).first()
    if not o:
        return {"ok": False, "message": "rien à envoyer"}
    return send_application(o.id)


FOLLOWUP_BODY = """Madame, Monsieur,

Je me permets de revenir vers vous au sujet de ma candidature au poste de {titre}, envoyée le {date}.
Ce poste m'intéresse toujours vivement et je reste disponible immédiatement pour un entretien.

Vous trouverez à nouveau mon CV en pièce jointe.

Bien cordialement,
{nom}"""


FOLLOWUP_SITE_BODY = """Madame, Monsieur,

J'ai postulé le {date} à votre offre « {titre} »{via}.
Ce poste m'intéresse toujours vivement : je me permets de vous transmettre à nouveau mon CV et je reste
disponible immédiatement pour un échange.

Bien cordialement,
{nom}"""

_NOREPLY = re.compile(r"no-?reply|ne-?pas-?repondre|noreply|notification|mailer-daemon|postmaster|alert|"
                      r"@(?:[\w-]+\.)?(hellowork|meteojob|francetravail|indeed|linkedin|welcometothejungle|"
                      r"jobteaser|apec|cadremploi|jobijoba|talent|taleez|flatchr|beetween|teamtailor|"
                      r"smartrecruiters|workday|successfactors|lever|greenhouse|recruitee|werecruit|"
                      r"mytalentplug|aplitrak|labonnealternance)\.", re.I)


def _followup_address(s, o: Offer) -> str:
    """Adresse d'une vraie personne pour relancer : celle de l'annonce, sinon celle qui a déjà répondu."""
    if o.contact_email and not _NOREPLY.search(o.contact_email):
        return o.contact_email
    for m in s.exec(select(MailLog).where(MailLog.offer_id == o.id, MailLog.sens == "recu")
                    .order_by(col(MailLog.date).desc())).all():
        if m.expediteur and "@" in m.expediteur and not _NOREPLY.search(m.expediteur):
            return m.expediteur
    return ""


def send_followups() -> int:
    """Une relance unique sans réponse après FOLLOWUP_DAYS jours : par e-mail (même fil), et aussi pour les
    candidatures faites sur un site ou sur France Travail quand une adresse de recruteur est connue.
    Après une relance restée sans réponse 14 jours, la candidature passe en « Sans réponse »."""
    n = 0
    limit = datetime.now() - timedelta(days=env_int("FOLLOWUP_DAYS", 10))
    maxi = env_int("FOLLOWUP_MAX_DAY", 30)
    with get_session() as s:
        # relances restées sans réponse : on range la candidature
        for o in s.exec(select(Offer).where(Offer.statut == "Relancé",
                                            Offer.relance_le <= datetime.now() - timedelta(days=14))).all():
            o.statut, o.maj_le = "Sans réponse", datetime.now()
            s.add(o)
        s.commit()
    with get_session() as s:
        offers = s.exec(select(Offer).where(col(Offer.statut).in_(["Postulé", "Vu"]), Offer.relance_le.is_(None),
                                            Offer.date_candidature <= limit,
                                            Offer.date_candidature >= datetime.now() - timedelta(days=45))
                        .order_by(col(Offer.date_candidature).desc())).all()
        targets = [(o, _followup_address(s, o)) for o in offers]
        s.expunge_all()
    for o, to in targets:
        if n >= maxi or not to:
            continue
        ok, _ = can_send()
        if not ok or not in_send_window():
            break
        date_txt = o.date_candidature.strftime("%d/%m/%Y")
        if o.canal == "E-mail" and o.message_id and to == o.contact_email:
            subject, body, reply = "Re: " + (o.email_objet or o.titre), FOLLOWUP_BODY.format(
                titre=o.titre, date=date_txt, nom=_sender_name()), o.message_id
        else:
            via = {"France Travail": " via France Travail", "Site recruteur": " sur votre site"}.get(o.canal, "")
            subject = f"Ma candidature — {o.titre}"
            body, reply = FOLLOWUP_SITE_BODY.format(titre=o.titre, date=date_txt, via=via, nom=_sender_name()), None
        try:
            from .cvs import cv_for
            mid = send_mail(to, subject, body, [cv_for(o.titre, CV_PATH)], in_reply_to=reply or "")
        except Exception as e:
            log.warning("Relance %s : %s", o.id, e)
            continue
        with get_session() as s:
            o = s.get(Offer, o.id)
            now = datetime.now()
            o.relance_le, o.statut, o.maj_le, o.prochaine_action = now, "Relancé", now, ""
            o.historique += f"\n{now:%d/%m %H:%M} relance envoyée à {to}"
            s.add(o)
            s.add(MailLog(sens="envoye", type="relance", offer_id=o.id, message_id=mid, destinataire=to, objet=subject))
            s.commit()
        n += 1
    return n


# ---------- Lecture des réponses ----------
CLASSIFY_SYSTEM = """Tu classes la réponse d'un recruteur à une candidature.
La date d'envoi de l'e-mail est donnée : sers-t'en pour convertir « demain », « lundi prochain »… en date exacte.
Réponds UNIQUEMENT en JSON :
{"categorie": "accuse_reception" | "refus" | "entretien" | "test" | "proposition" | "demande_info" | "autre",
 "resume": "1 phrase",
 "date_entretien": "JJ/MM/AAAA HH:MM ou vide",
 "lieu_ou_lien": "lien Teams/Meet/Zoom, numéro de téléphone ou adresse de l'entretien, ou vide",
 "contact": "nom et fonction de la personne qui écrit, ou vide",
 "action": "ce que le candidat doit faire, ou vide"}"""

CATEGORY_STATUS = {
    "accuse_reception": "Vu", "refus": "Refusé", "entretien": "Entretien planifié", "test": "Test",
    "proposition": "Proposition", "demande_info": "Action requise", "non_distribue": "Échec envoi",
}


def keyword_classify(text: str) -> dict:
    """Classement sans IA, par mots-clés (utilisé si Claude est absent ou indisponible)."""
    low = text.lower()
    link = re.search(r"https?://[^\s<>\"]*(teams\.microsoft|teams\.live|meet\.google|zoom\.us|whereby|webex)[^\s<>\"]*", text, re.I)
    date = re.search(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b[^\n]{0,25}?\b(\d{1,2})\s*[h:]\s*(\d{2})?", text)
    when = ""
    if date:
        y = date.group(3) or str(datetime.now().year)
        y = "20" + y if len(y) == 2 else y
        when = f"{int(date.group(1)):02d}/{int(date.group(2)):02d}/{y} {int(date.group(4)):02d}:{date.group(5) or '00'}"
    def has(*words):
        return any(w in low for w in words)
    ack = has("bien reçu", "bien recu", "accusé de réception", "accuse de reception", "nous avons reçu",
              "étudier votre candidature", "candidature a été transmise", "merci pour votre candidature",
              "a bien été transmise", "a bien été reçue")
    conditional = has("si votre profil", "si votre candidature", "le cas échéant", "en cas de suite favorable",
                      "si nous retenons", "si elle retient")
    if has("malheureusement", "pas été retenu", "pas retenue", "pas été retenue", "ne pas donner suite",
           "pas donner suite", "pas de suite favorable", "pas pouvoir donner une suite favorable",
           "retenu un autre candidat", "d'autres candidats", "d'autres candidatures", "ne correspond pas",
           "regrettons", "ne recrutons pas", "pas en mesure de donner suite"):
        cat = "refus"
    elif link or (date and has("entretien", "rendez-vous", "visio", "rencontre")) or (
            not conditional and has("vous proposer un entretien", "vous proposons un entretien", "convier à un entretien",
                                    "vous rencontrer", "échange téléphonique", "echange telephonique",
                                    "vos disponibilités", "vos disponibilites")):
        cat = "entretien"
    elif has("test technique", "évaluation", "questionnaire", "cas pratique"):
        cat = "test"
    elif ack:
        cat = "accuse_reception"
    else:
        cat = "autre"
    first = re.sub(r"\s+", " ", text.split("\n\n", 1)[-1])[:160]
    return {"categorie": cat, "resume": first, "date_entretien": when if cat == "entretien" else "",
            "lieu_ou_lien": link.group(0) if link else "", "contact": "", "action": ""}


def _imap():
    m = imaplib.IMAP4_SSL(env("IMAP_HOST"), 993, ssl_context=ssl.create_default_context())
    m.login(env("EMAIL_ADDRESS"), env("EMAIL_APP_PASSWORD").replace(" ", ""))
    return m


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return value or ""


def _html_text(html: str) -> str:
    import html as _h
    html = re.sub(r"(?is)<(style|script|head)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", html)
    text = _h.unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _body(msg: email.message.Message) -> str:
    def dec(part):
        return (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                t = dec(part)
                return _html_text(t) if re.match(r"\s*<(!doctype|html)", t, re.I) else t
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return _html_text(dec(part))
        return ""
    t = dec(msg)
    if msg.get_content_type() == "text/html" or re.match(r"\s*<(!doctype|html)", t, re.I):
        return _html_text(t)
    return t


# Noms d'entreprise qui sont aussi des mots courants des e-mails (« Merci pour votre candidature »…) :
# ils ne suffisent pas à rattacher un e-mail à une candidature.
_NOM_COURANT = {"merci", "candidature", "candidat", "recrutement", "emploi", "offre", "poste", "job", "jobs", "talent",
                "talents", "travail", "service", "services", "conseil", "france", "groupe", "group", "interim",
                "mairie", "ville", "cabinet", "societe", "entreprise", "experts", "expertise", "partners", "rh",
                "agence", "association", "comptable", "compta", "finance", "audit", "solutions", "consulting"}
# Alertes et publicités des sites d'emploi : ce ne sont pas des réponses à une candidature
_ALERTE = re.compile(r"nouvelles? offres?|offres? (?:qui )?correspond|alerte|recrute (?:un|une|des)\b|jobs? pour vous|"
                     r"offres? pour vous|newsletter|vous pourriez (?:aussi )?(?:aimer|etre interesse)|ces offres", re.I)
_BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)
_BOUNCE_SUBJ = re.compile(r"undeliver|delivery status notification|delivery failure|mail delivery failed|"
                          r"non remis|non distribu|échec de (?:la )?remise|echec de (?:la )?remise|returned mail|"
                          r"adresse introuvable|address not found", re.I)


def is_bounce(msg: email.message.Message) -> bool:
    return bool(_BOUNCE_FROM.search(msg.get("From", "")) or _BOUNCE_SUBJ.search(_decode(msg.get("Subject", ""))))


def _name_in(name: str, text: str) -> bool:
    ent = normalize(name)
    if not ent or len(ent) <= 3:
        return False
    words = ent.split()
    if all(w in _NOM_COURANT or len(w) <= 2 for w in words):
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(ent) + r"(?![a-z0-9])", text) is not None


def match_offer(msg: email.message.Message, offers: list[Offer], body: str | None = None) -> Offer | None:
    refs = " ".join([msg.get("In-Reply-To", ""), msg.get("References", "")])
    for o in offers:
        if o.message_id and o.message_id in refs:
            return o
    subject_raw = _decode(msg.get("Subject", ""))
    if body is None:
        body = _body(msg)
    if is_bounce(msg):  # e-mail non distribué : on retrouve l'adresse d'origine dans le message d'erreur
        low = body.lower()
        hits = [o for o in offers if o.contact_email and o.contact_email.lower() in low]
        return max(hits, key=lambda o: o.date_candidature or datetime.min) if hits else None
    sender = parseaddr(msg.get("From", ""))[1].lower()
    for o in offers:
        if o.contact_email and sender == o.contact_email.lower():
            return o
    domain = sender.split("@")[-1]
    generic = ("gmail.com", "outlook.fr", "outlook.com", "hotmail.fr", "hotmail.com", "yahoo.fr", "orange.fr", "free.fr",
               "wanadoo.fr", "icloud.com", "live.fr", "laposte.net", "sfr.fr")
    if domain and domain not in generic:
        same = [o for o in offers if o.contact_email and o.contact_email.lower().endswith("@" + domain)]
        if len({(o.contact_email or "").lower() for o in same}) == 1:
            return max(same, key=lambda o: o.date_candidature or datetime.min)
    if _ALERTE.search(normalize(subject_raw)):
        return None
    display = normalize(parseaddr(msg.get("From", ""))[0])
    head = normalize(subject_raw) + " | " + display + " | " + normalize(body[:1500])
    hits = [o for o in offers if _name_in(o.entreprise, head)]
    if not hits:
        return None
    # le nom le plus précis l'emporte ; à égalité, la candidature la plus récente
    best = max(len(normalize(o.entreprise)) for o in hits)
    hits = [o for o in hits if len(normalize(o.entreprise)) == best]
    if len({normalize(o.entreprise) for o in hits}) > 1:
        return None
    return max(hits, key=lambda o: o.date_candidature or datetime.min)


_CODE_RE = re.compile(r"(?:code(?!\s*postal)|otp|v[ée]rification|confirmation)[^0-9]{0,80}?(?<![\d-])(\d{4,8})(?![\d-])", re.I | re.S)


def wait_for_code(since: datetime, timeout: int = 150, hints: tuple[str, ...] = ()) -> str | None:
    """Code de vérification envoyé par e-mail par un site de candidature (lu dans la boîte du candidat)."""
    import time
    from email.utils import parsedate_to_datetime
    if not configured():
        return None
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(10)
        try:
            m = _imap()
            try:
                m.select("INBOX", readonly=True)
                _, data = m.search(None, f"(SINCE {since:%d-%b-%Y})")
                for num in reversed(data[0].split()[-15:]):
                    _, raw = m.fetch(num, "(BODY.PEEK[])")
                    if not raw or not isinstance(raw[0], tuple):
                        continue
                    msg = email.message_from_bytes(raw[0][1])
                    try:
                        d = parsedate_to_datetime(msg.get("Date"))
                        if d.tzinfo:
                            d = d.astimezone().replace(tzinfo=None)
                        if d < since - timedelta(minutes=2):
                            continue
                    except Exception:
                        pass
                    text = _decode(msg.get("Subject", "")) + "\n" + _body(msg)
                    if hints and not any(h.lower() in (text + msg.get("From", "")).lower() for h in hints) \
                            and not re.search(r"code", text, re.I):
                        continue
                    found = _CODE_RE.search(text)
                    if found:
                        return found.group(1)
            finally:
                try:
                    m.logout()
                except Exception:
                    pass
        except Exception as e:
            log.info("Lecture du code de vérification : %s", e)
    return None


def check_inbox(days: int = 3, classifier=None) -> int:
    """Lit les e-mails récents, rattache les réponses aux candidatures et met à jour les statuts."""
    if not configured():
        return 0
    if classifier is None:
        from .llm import available

        def classifier(text):
            if not available():
                return keyword_classify(text)
            try:
                return ask_json(CLASSIFY_SYSTEM, text, env("SCORING_MODEL"), 500)
            except Exception:
                return keyword_classify(text)  # limite Claude atteinte, etc.
    with get_session() as s:
        offers = s.exec(select(Offer).where(Offer.date_candidature.is_not(None))).all()
        seen = set(s.exec(select(MailLog.message_id).where(MailLog.sens == "recu")).all())
    if not offers:
        return 0
    m = _imap()
    updated = 0
    try:
        m.select("INBOX", readonly=True)
        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        _, data = m.search(None, f"(SINCE {since})")
        for num in data[0].split()[-300:]:
            try:
                _, raw = m.fetch(num, "(BODY.PEEK[])")
            except imaplib.IMAP4.abort:  # connexion coupée par le serveur (« socket error: EOF ») : on se reconnecte
                try:
                    m.logout()
                except Exception:
                    pass
                m = _imap()
                m.select("INBOX", readonly=True)
                try:
                    _, raw = m.fetch(num, "(BODY.PEEK[])")
                except imaplib.IMAP4.abort as e:
                    log.warning("Lecture des e-mails interrompue (%s) : reprise au prochain passage", e)
                    break
            if not raw or not raw[0] or not isinstance(raw[0], tuple):
                continue
            msg = email.message_from_bytes(raw[0][1])
            mid = msg.get("Message-ID", f"num-{num.decode()}")
            sender = parseaddr(msg.get("From", ""))[1].lower()
            if mid in seen or sender == env("EMAIL_ADDRESS").lower():
                continue
            body = _body(msg)
            offer = match_offer(msg, offers, body)
            if not offer:
                continue
            subject = _decode(msg.get("Subject", ""))
            text = (f"Date de l'e-mail : {_decode(msg.get('Date', ''))}\nObjet : {subject}\nDe : {sender}\n\n"
                    f"{body[:5000]}")
            if is_bounce(msg):
                res = {"categorie": "non_distribue", "resume": f"E-mail non distribué : l'adresse {offer.contact_email} "
                       "n'existe pas ou refuse les messages.", "action": "Postuler autrement (site de l'entreprise)"}
            else:
                try:
                    res = classifier(text)
                except Exception as e:
                    log.warning("Classification : %s", e)
                    continue
            cat = res.get("categorie", "autre")
            with get_session() as s:
                o = s.get(Offer, offer.id)
                new = CATEGORY_STATUS.get(cat)
                # ne jamais redescendre un statut plus avancé (ex. entretien → accusé de réception)
                if new in ("Vu", "Échec envoi") and o.statut not in ("Postulé", "Relancé"):
                    new = None
                if new:
                    o.statut = new
                o.historique += f"\n{datetime.now():%d/%m %H:%M} réponse ({cat}) : {res.get('resume', '')}"
                if res.get("action"):
                    o.prochaine_action = res["action"]
                o.maj_le = datetime.now()
                s.add(o)
                s.add(MailLog(sens="recu", type="reponse", offer_id=o.id, message_id=mid, expediteur=sender,
                              objet=subject, categorie=cat, resume=res.get("resume", ""),
                              entretien_le=str(res.get("date_entretien") or "")[:40],
                              lien=str(res.get("lieu_ou_lien") or "")[:500],
                              contact=str(res.get("contact") or "")[:200],
                              action=str(res.get("action") or "")[:500]))
                s.commit()
                seen.add(mid)
                updated += 1
                if cat not in ("accuse_reception", "autre"):
                    icon = {"entretien": "🎯", "proposition": "🎉", "refus": "❌", "test": "📝", "demande_info": "❓"}.get(cat, "📩")
                    telegram(f"{icon} <b>{o.entreprise or o.titre}</b> — {res.get('resume', '')}"
                             + (f"\nDate : {res['date_entretien']}" if res.get("date_entretien") else ""))
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return updated


def fix_html_replies() -> int:
    """Une seule fois : les réponses lues en HTML brut (sans texte) ont pu être classées « entretien » à tort
    (mots du code de la page). On les neutralise et on rend à l'offre le statut « Vu »."""
    from .config import save_settings
    if env("FIX_HTML_REPLIES", "") == "1":
        return 0
    n = 0
    with get_session() as s:
        bad = s.exec(select(MailLog).where(MailLog.sens == "recu", col(MailLog.resume).contains("<"))).all()
        bad = [m for m in bad if re.search(r"<!doctype|<html", m.resume or "", re.I)]
        for m in bad:
            cat = m.categorie
            m.categorie, m.resume = "autre", "E-mail reçu (contenu illisible) : " + (m.objet or "")[:150]
            s.add(m)
            o = s.get(Offer, m.offer_id) if m.offer_id else None
            if o and CATEGORY_STATUS.get(cat) == o.statut:
                others = s.exec(select(MailLog).where(MailLog.offer_id == o.id, MailLog.sens == "recu",
                                                      MailLog.id != m.id, MailLog.categorie == cat)).first()
                if not others:
                    o.statut = "Vu"
                    o.prochaine_action = ""
                    s.add(o)
            n += 1
        s.commit()
    save_settings({"FIX_HTML_REPLIES": "1"})
    return n
