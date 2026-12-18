"""Agent de candidature sur les sites des recruteurs (formulaires externes).

Boucle : JobPilot lit les champs de la page → Claude décide quoi remplir (à partir du profil réel, sans
rien inventer) → JobPilot exécute → recommence, jusqu'à la confirmation d'envoi (10 étapes max).
Garde-fous : pas de création de compte, pas de mot de passe, pas de captcha → « Action requise ».
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
from datetime import date, datetime, timedelta

from sqlmodel import col, func, select

from .config import CV_PATH, DATA_DIR, env, env_int
from .db import MailLog, Offer, get_session
from .llm import ask_json, budget_ok, note_call
from . import recipes, sites
from .cvs import cv_for

log = logging.getLogger(__name__)
PROFILE_DIR = DATA_DIR / "navigateur_sites"
PROOFS = DATA_DIR / "preuves"
# Un navigateur pour les sites, indépendant de celui de France Travail (dossiers de session différents) :
# les deux agents travaillent en même temps.
_lock = threading.Lock()
MAX_STEPS = 18

EXTRACT_JS = r"""
(start) => {
  const vis = e => { const r = e.getBoundingClientRect(); const st = getComputedStyle(e);
    return (r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none') || e.type === 'file'; };
  const lab = e => {
    let t = '';
    const root = e.getRootNode ? e.getRootNode() : document;
    if (e.id && root.querySelector) { const l = root.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
    if (!t && e.closest('label')) t = e.closest('label').innerText;
    t = t || e.getAttribute('aria-label') || e.placeholder || '';
    if (!t && ['INPUT', 'TEXTAREA', 'SELECT'].includes(e.tagName)) {
      const box = e.closest('div, fieldset, section');
      const near = box && box.querySelector('label, legend, p, span, h3, h4');
      if (near && near !== e) t = near.innerText;
    }
    if (!t && e.tagName === 'INPUT' && ['submit', 'button'].includes(e.type)) t = e.value || '';
    t = t || e.name || e.innerText || e.value || '';
    return t.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 120);
  };
  // intitulé de la question d'un groupe de boutons radio / d'une liste (« Avez-vous le permis B ? »)
  const question = e => {
    const box = e.closest('fieldset, [role=radiogroup], [role=group], .form-group, .field, .question, li, tr') || e.parentElement?.parentElement;
    if (!box) return '';
    const lg = box.querySelector('legend, [class*=label], [class*=question], h3, h4, p');
    let t = (lg && !lg.contains(e) ? lg.innerText : box.innerText) || '';
    return t.replace(/\s+/g, ' ').trim().slice(0, 160);
  };
  // éléments du document ET des composants web (shadow DOM), comme sur Michael Page
  const deep = (root, sel, out = []) => {
    root.querySelectorAll(sel).forEach(x => out.push(x));
    root.querySelectorAll('*').forEach(x => { if (x.shadowRoot) deep(x.shadowRoot, sel, out); });
    return out;
  };
  deep(document, '[data-jp]').forEach(x => x.removeAttribute('data-jp'));  // numéros de l'étape précédente
  const APPLY = /postul|candidat|apply|offre (d'origine|originale|compl)|site (du|de l'|de l’)?(recruteur|entreprise|employeur)|voir l'offre|voir l’offre|continuer|suivant/i;
  // tuiles cliquables (« Postuler avec mon CV » dessinée en <div>, <label>…), seulement si leur texte parle de candidature
  const TILE = /postuler|candidat|d[ée]poser (mon|un|votre) cv|avec (mon|un|votre) cv|importer (mon|votre) cv|sans compte|apply|resume/i;
  const native = new Set(deep(document, 'input, textarea, select, button, a'));
  const tiles = deep(document, '[role=button], [role=radio], [role=tab], [role=option], [onclick], [tabindex="0"], label')
    .filter(e => !native.has(e) && !e.querySelector('input, textarea, select, button') && vis(e))
    .filter(e => { const t = (e.innerText || '').trim(); return t.length > 3 && t.length < 70 && TILE.test(t); });
  const els = deep(document, 'input, textarea, select, button, a[role=button], [type=submit], a[href]')
    .filter(e => vis(e) && !['hidden'].includes(e.type))
    .filter(e => e.tagName !== 'A' || e.getAttribute('role') === 'button' || APPLY.test((e.innerText || '') + ' ' + (e.title || '') + ' ' + (e.getAttribute('aria-label') || '')))
    .concat(tiles.slice(0, 6));
  return {
    url: location.href,
    title: document.title,
    // messages d'erreur de validation visibles (champ obligatoire, format invalide…)
    errors: [...new Set(deep(document, '[role=alert], .error, .errors, .invalid-feedback, .v-messages__message, .help-block, .field-error, .form-error, .error-message, .mat-error, .MuiFormHelperText-root.Mui-error, [class*="error-msg"], [class*="errorMessage"], [aria-live=assertive]')
      .filter(e => vis(e)).map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(t => t && t.length < 160))].slice(0, 8),
    form_count: deep(document, 'input:not([type=hidden]), textarea, select').filter(e => vis(e)).length,
    text: document.body.innerText.replace(/\s+/g, ' ').slice(0, 2500),
    // seulement un vrai défi visible (le reCAPTCHA « invisible » présent sur beaucoup de sites ne bloque rien)
    captcha: [...document.querySelectorAll('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], iframe[src*="challenges.cloudflare"], iframe[src*="friendlycaptcha"]')]
      .some(f => { const r = f.getBoundingClientRect(); const src = f.src || '';
        return r.width > 60 && r.height > 60 && !/size=invisible/.test(src) && getComputedStyle(f).visibility !== 'hidden'; })
      || [...document.querySelectorAll('.h-captcha, .cf-turnstile, .frc-captcha')].some(e => e.getBoundingClientRect().height > 30),
    fields: els.slice(0, 70).map((e, k) => { const i = start + k; e.setAttribute('data-jp', i); return {
      i, tag: e.tagName.toLowerCase(), type: e.type || '', label: lab(e), required: !!e.required,
      href: e.tagName === 'A' ? (e.href || '').slice(0, 200) : undefined,
      value: (e.type === 'password' ? '' : (e.value || '')).slice(0, 60),
      options: e.tagName === 'SELECT' ? [...e.options].slice(0, 25).map(o => o.text.trim()) : undefined,
      checked: (e.type === 'checkbox' || e.type === 'radio') ? e.checked : undefined,
      name: (e.name || '').slice(0, 80),
      dialog: !!e.closest('[role=dialog], [role=alertdialog], [aria-modal=true], dialog[open], .modal.show, .modal.in, .v-dialog--active, .v-overlay--active, .MuiDialog-root, .swal2-popup, .ReactModal__Content'),
      accept: e.type === 'file' ? (e.accept || '') : undefined,
      placeholder: (e.placeholder || '').slice(0, 40),
      maxlength: e.maxLength > 0 ? e.maxLength : undefined,
      // liste d'indicatifs (+33) à côté du champ téléphone : il faut alors le numéro sans +33
      near_country: (e.type === 'tel' || /t[ée]l|phone|mobile/i.test(e.name + ' ' + e.id)) ? (() => {
        const box = e.closest('.iti, .intl-tel-input, .react-tel-input, .PhoneInput, [class*=phone], [class*=Phone], .form-group, .field') || e.parentElement;
        return !!(box && (box.querySelector('.iti__flag-container, .iti__selected-flag, .selected-flag, .flag-dropdown, .PhoneInputCountry, [class*=country], [aria-label*=ountry], select')
               || /\+\d{2,3}/.test((box.innerText || '').slice(0, 60))));
      })() : undefined,
      question: (e.type === 'radio' || e.tagName === 'SELECT' || e.type === 'checkbox') ? question(e) : undefined }; })
  };
}
"""

AGENT_SYSTEM = """Tu remplis un formulaire de candidature sur le site d'un recruteur, pour le candidat ci-dessous.
Utilise UNIQUEMENT les informations fournies (profil, réponses types, lettre). N'invente pas d'expérience,
de diplôme ou de compétence. Questions fermées du recruteur (oui/non, liste) : réponds honnêtement d'après le profil
(ex. dématérialisation : oui, il utilise Pennylane ; disponibilité : immédiate ; télétravail : accepté). Si le profil
ne permet pas de savoir, choisis la réponse la plus prudente (« Non », « Débutant », « Autre ») plutôt que de bloquer.
Ne renvoie "blocked" que si une question ouverte obligatoire exige un fait absent du profil.

Règles :
- Ne crée JAMAIS de compte et ne remplis JAMAIS de champ mot de passe : dans ce cas status "need_account".
  Une case du type « J'accepte de créer un compte » obligatoire pour postuler compte aussi comme "need_account".
- Captcha ou vérification anti-robot : status "blocked".
- Pour joindre le CV sur un champ de type file : action "upload_cv". Lettre en fichier : "upload_letter".
- Cases obligatoires de consentement RGPD / conditions de traitement des données : tu peux les cocher.
- Ne coche pas d'inscription à une newsletter ou d'alerte marketing.
- Si la page est une annonce avec un bouton ou lien « Postuler » / « Je postule » / « Candidater », clique dessus.
- Si la page ne fait que relayer l'annonce (France Travail, Indeed, Jobijoba, Handicap, Meteojob, agrégateur…)
  avec un lien vers l'offre d'origine ou le site du recruteur : clique ce lien, ou action "goto" avec son URL (champ href).
- Si le formulaire n'est pas visible (chargé plus bas dans la page) : action "scroll".
- Salaire / prétentions : si le champ est FACULTATIF, laisse-le vide. S'il est obligatoire et que le profil n'a pas
  de prétentions : « À négocier » (champ texte) ou le montant le plus BAS de la fourchette de l'offre (champ numérique,
  sinon 25000) ; dans une liste, la tranche la plus basse qui convient. Ne mets jamais un minimum élevé.
  Disponibilité : immédiate.
- Formulaires en plusieurs étapes : remplis l'étape visible puis clique « Suivant » / « Continuer ».
- Quand tous les champs nécessaires sont remplis, clique sur le bouton d'envoi final.
- Si la page confirme l'envoi de la candidature : status "submitted" et aucune action.
- Si l'offre est expirée / pourvue / introuvable : status "expired".
- Un intitulé un peu différent entre l'annonce relayée et la page du recruteur est normal : continue.
- Choix « Postuler avec mon CV » / « Déposer mon CV » : choisis-le (pas LinkedIn, Google ni Indeed). S'il est
  déjà sélectionné (le champ e-mail ou CV est visible), NE reclique PAS dessus (ça le désélectionne) :
  remplis directement les champs puis clique « Suivant ».

Réponds UNIQUEMENT en JSON :
{"status": "continue" | "submitted" | "need_account" | "blocked" | "expired",
 "raison": "courte explication",
 "actions": [{"i": <numéro du champ>, "action": "fill" | "select" | "check" | "click" | "upload_cv" | "upload_letter" | "goto" | "scroll", "value": "... (URL pour goto)"}]}

CANDIDAT :
{candidat}"""


def _candidate(o: Offer) -> str:
    from .profile import load_profile

    p = load_profile()
    ident = p.get("identite", {}) or {}
    data = {
        "identite": ident,
        "titre": p.get("titre"),
        "experiences": [{k: e.get(k) for k in ("poste", "entreprise", "debut", "fin")} for e in p.get("experiences", [])],
        "formations": p.get("formations"),
        "langues": p.get("langues"),
        "logiciels": p.get("logiciels"),
        "reponses_types": p.get("reponses_types"),
        "lettre_pour_champ_message": o.lettre_courte or o.lettre,
        "offre": {"intitule": o.titre, "entreprise": o.entreprise},
    }
    return json.dumps(data, ensure_ascii=False)


def sent_today() -> int:
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    with get_session() as s:
        return s.exec(select(func.count()).select_from(MailLog).where(
            MailLog.sens == "envoye", MailLog.type == "site", MailLog.date >= start)).one()


SUCCESS_WORDS = ("candidature a bien été", "candidature a été envoyée", "candidature envoyée", "merci pour votre candidature",
                 "nous avons bien reçu", "thank you for applying", "application has been submitted", "application submitted",
                 "candidature a bien été transmise", "candidature a été transmise", "candidature est envoyée",
                 "merci d'avoir postulé", "merci d’avoir postulé", "candidature enregistrée", "votre candidature a bien",
                 "your application has been", "thanks for applying", "va être transmise", "a bien été transmise",
                 "félicitations ! votre candidature", "envoyée avec succès", "candidature a été prise en compte",
                 "candidature a bien été prise en compte", "bien reçu votre candidature", "application received",
                 "vous avez déjà postulé", "vous avez deja postulé", "déjà postulé à cette offre", "already applied",
                 "vous avez déjà candidaté", "félicitations ! votre dossier",
                 "we have received your application", "candidature a été enregistrée", "candidature réussie")
EXPIRED_WORDS = ("offre n'est plus disponible", "offre n’est plus disponible", "offre a expiré", "offre expirée",
                 "n'est plus en ligne", "poste est pourvu", "offre a été pourvue", "page introuvable",
                 "annonce dépubliée", "offre dépubliée", "n'est plus active", "offre clôturée", "offre est clôturée",
                 "recrutement est terminé", "offre terminée", "annonce expirée", "no longer available",
                 "no longer open for applications", "no longer accepting applications", "job is closed", "position has been filled")



# ---------- Remplissage par règles (sans Claude) ----------
import re as _re

_CONSENT = _re.compile(r"accept|rgpd|donn[ée]es personnelles|confidentialit|privacy|conditions g[ée]n[ée]rales|consent|traitement de mes|j'ai lu|i agree|terms", _re.I)
_NO_CHECK = _re.compile(r"newsletter|offres similaires|alerte|partenaire|marketing|cr[ée]er (un|mon) compte|create an account|inscri|sms|promotion", _re.I)
_ACCOUNT = _re.compile(r"cr[ée]er (un|mon) compte|create (an|your) account|s.inscrire et postuler|inscription obligatoire", _re.I)
_APPLY = _re.compile(r"^\s*(je postule|postuler(?!\s+avec)|candidater|postuler (à|a) (l'|cette )?offre|apply( now)?|je candidate|postuler maintenant|déposer ma candidature|deposer ma candidature)\b", _re.I)
_SOCIAL = _re.compile(r"linkedin|google|facebook|apple|indeed|microsoft|github|\bvia\b.*compte|se connecter|connexion|log ?in|sign ?in|"
                     r"s.inscrire|cr[ée]er (un|mon) compte", _re.I)
_CONFIRM = _re.compile(r"^\s*(envoyer|confirmer|valider (ma|la|l.envoi)|oui,? (envoyer|postuler|je confirme)|postuler|je confirme|"
                      r"confirm|send|submit)\b", _re.I)
_CV_CHOICE = _re.compile(r"postuler avec (mon|un|votre) cv|d[ée]poser (mon|un|votre) cv|postuler sans (compte|inscription)|"
                        r"continuer sans (compte|inscription|me connecter)|candidature (simplifi[ée]e|express|rapide)|"
                        r"en tant qu.invit|apply (without|as guest)|guest|importer (mon|votre) cv|je n.ai pas de compte|"
                        r"sans cr[ée]er de compte", _re.I)
_RELAY = _re.compile(r"offre (d'origine|originale|compl[eè]te)|site (du|de l'|de l’)?(recruteur|entreprise|employeur)|voir l.offre sur|postuler sur le site", _re.I)
_SUBMIT = [_re.compile(p, _re.I) for p in (
    r"envoyer (ma|la) candidature|soumettre (ma|la) candidature|valider (ma|la) candidature|send application|submit application",
    r"^\s*(envoyer|envoi|soumettre|postuler|candidater|submit|apply|send|terminer|finish|je postule|je candidate|"
    r"valider et envoyer|confirmer (ma|la) candidature)\b",
    r"^\s*(continuer|suivant|next|valider|étape suivante|continue)\b")]


def _salary_nums(txt: str) -> list[int]:
    nums = [int(a + b) for a, b in _re.findall(r"(\d{2})\s?(\d{3})(?!\d)", txt)]
    rng = _re.search(r"(\d{2,3})\s*(?:-|à|a)\s*(\d{2,3})\s?k", txt, _re.I)
    if rng:
        nums += [int(rng.group(1)) * 1000, int(rng.group(2)) * 1000]
    else:
        nums += [int(k) * 1000 for k in _re.findall(r"(\d{2,3})\s?k", txt, _re.I)]
    return [n for n in nums if 12000 <= n <= 250000]


def _salary_target(info: dict) -> int | None:
    """Montant à indiquer quand un salaire est OBLIGATOIRE : les prétentions saisies par la personne,
    sinon le bas de la fourchette de l'annonce (jamais plus haut : on ne veut pas se fermer de portes)."""
    prof = info.get("profil") or {}
    rt = prof.get("reponses_types") or {}
    pret = _salary_nums((rt.get("pretentions") or "") + " " + (rt.get("fourchette_salariale") or ""))
    if pret:
        return min(pret)
    offre = _salary_nums(info.get("salaire_offre") or "")
    return min(offre) if offre else None


def _years_experience(info: dict):
    """Années d'expérience calculées à partir des expériences du profil (jamais inventées)."""
    rep = ((info.get("profil") or {}).get("reponses_types") or {}).get("annees_experience")
    if rep:
        return str(rep)
    months = 0
    for e in (info.get("profil") or {}).get("experiences") or []:
        d = [_re.search(r"(?:(\d{1,2})/)?((?:19|20)\d{2})", str(e.get(k) or "")) for k in ("debut", "fin")]
        if not d[0]:
            continue
        y1, m1 = int(d[0].group(2)), int(d[0].group(1) or 1)
        if d[1]:
            y2, m2 = int(d[1].group(2)), int(d[1].group(1) or 12)
        else:
            y2, m2 = datetime.now().year, datetime.now().month
        months += max(0, (y2 - y1) * 12 + (m2 - m1) + 1)
    return str(max(0, round(months / 12))) if months else None


def _pick_range(options: list, target: int | None):
    """Dans une liste « 25 000 - 30 000 € », l'option qui contient le montant visé."""
    if target is None:
        return None
    for o in options:
        nums = [int(x.replace(" ", "").replace("\u202f", "")) for x in _re.findall(r"\d[\d \u202f]*", o)]
        nums = [n * 1000 if n < 1000 else n for n in nums]
        if len(nums) >= 2 and nums[0] <= target <= nums[1]:
            return o
        if len(nums) == 1 and _re.search(r"plus de|\+|>|sup", o, _re.I) and target >= nums[0]:
            return o
    return None


def _civilite(info: dict):
    """Civilité choisie dans le questionnaire (jamais devinée à partir du prénom)."""
    c = ((info.get("identite") or {}).get("civilite") or "").strip()
    return c or None


def _niveau(info: dict):
    """Niveau d'études déduit des formations du profil (« Bac+3 »…), sinon None."""
    prof = info.get("profil") or {}
    rep = prof.get("reponses_types") or {}
    if rep.get("niveau_etudes"):
        return rep["niveau_etudes"]
    forms = [f if isinstance(f, str) else " ".join(str(v) for v in f.values()) for f in (prof.get("formations") or [])]
    txt = " ".join(f for f in forms if not _re.search(r"en cours|pr[ée]paration|non obtenu|inachev", f, _re.I)).lower()
    best = 0
    for rx, n in ((r"bac\s*\+\s*(\d)", None), (r"\b(master|mba|dscg|ing[ée]nieur|m2)\b", 5), (r"\b(licence|bachelor|dcg|l3|but)\b", 3),
                  (r"\b(bts|dut|deug|dcg)\b", 2), (r"\b(bac|baccalaur[ée]at)\b", 0)):
        for m in _re.finditer(rx, txt):
            best = max(best, int(m.group(1)) if n is None else n)
    if best:
        return f"Bac+{best}"
    return "Bac" if _re.search(r"\bbac", txt) else None


def _phone(raw: str | None, f: dict) -> str | None:
    """Numéro au format attendu par le champ : « 0762… » (format français, le plus courant, et obligatoire quand
    le site a une liste d'indicatifs à côté) ou « +33762… » si le champ le demande."""
    digits = _re.sub(r"[^\d+]", "", raw or "")
    if not digits:
        return None
    if digits.startswith("+33"):
        national = "0" + digits[3:]
    elif digits.startswith("0033"):
        national = "0" + digits[4:]
    else:
        national = digits
    intl = "+33" + national[1:] if national.startswith("0") and len(national) == 10 else digits
    hint = " ".join(str(f.get(k) or "") for k in ("placeholder", "label")).lower()
    try:
        maxlen = int(f.get("maxlength") or 0)
    except ValueError:
        maxlen = 0
    wants_intl = ("+33" in hint or "+ 33" in hint or "international" in hint) and not f.get("near_country")
    if wants_intl and (not maxlen or maxlen >= len(intl)):
        return intl
    return national


def _value_for(lab: str, f: dict, info: dict):
    ident = info["identite"]
    t = f.get("type", "")
    if t == "email":
        return ident.get("email")
    if t == "tel":
        return _phone(ident.get("telephone"), f)
    if _re.search(r"pr[ée]nom|first ?name|firstname|given", lab):
        return ident.get("prenom")
    if _re.search(r"nom complet|full ?name|^name$|^nom et pr[ée]nom|pr[ée]nom et nom", lab):
        return f"{ident.get('prenom', '')} {ident.get('nom', '')}".strip()
    if _re.search(r"(^|\W)nom(\W|$)|last ?name|lastname|surname|family", lab) and not _re.search(r"utilisateur|entreprise|soci[ée]t[ée]|user", lab):
        return ident.get("nom")
    if _re.search(r"e-?mail|courriel", lab):
        return ident.get("email")
    if _re.search(r"t[ée]l[ée]phone|\bt[ée]l\b|phone|mobile|portable", lab):
        return _phone(ident.get("telephone"), f)
    if _re.search(r"code postal|postal|zip", lab):
        m = _re.search(r"\b\d{5}\b", ident.get("ville", ""))
        return m.group(0) if m else None
    if _re.search(r"ville|city|localit|commune", lab):
        return _re.sub(r"^\d{5}\s*", "", ident.get("ville", "")) or None
    if _re.search(r"adresse|address", lab) and "mail" not in lab:
        return info.get("adresse") or ident.get("ville")
    if _re.search(r"indicatif|code pays|country code|dial|phone code|code t[ée]l", lab):
        return "+33"
    if _re.search(r"\bpays\b|country|nationalit", lab):
        return "France"
    if "linkedin" in lab:
        return ident.get("linkedin")
    if _re.search(r"salaire|r[ée]mun[ée]ration|pr[ée]tention|salary|package", lab):
        # salaire facultatif : on le laisse vide ; obligatoire : prétentions saisies, sinon « À négocier »
        # (ou, pour un champ chiffré, le bas de la fourchette de l'annonce)
        rt = (info.get("profil") or {}).get("reponses_types") or {}
        rep = (rt.get("pretentions") or rt.get("fourchette_salariale") or "").strip()
        if not f.get("required") and not rep:
            return None
        if t == "number":
            target = _salary_target(info)
            if target is None:
                return None
            return str(round(target / 1000)) if _re.search(r"k€|k ?eur|milliers", lab) else str(target)
        return rep or "À négocier"
    if _re.search(r"disponibilit|date de d[ée]but|start date|pr[ée]avis|notice", lab):
        return datetime.now().strftime("%Y-%m-%d") if t == "date" else "Immédiate"
    if _re.search(r"ann[ée]es d.exp[ée]rience|years of experience|exp[ée]rience \(ann|nombre d.ann[ée]es", lab):
        return _years_experience(info)
    if _re.search(r"message|motivation|lettre|cover|pr[ée]sente[zr]|commentaire|pourquoi|why|compl[ée]ment", lab) or (
            f.get("tag") == "textarea" and not lab):
        return info["lettre"]
    if _re.search(r"civilit|genre|gender|salutation|^titre$", lab):
        return _civilite(info)
    if _re.search(r"dipl[ôo]me|niveau d.[ée]tudes|niveau de formation|education|degree", lab):
        return _niveau(info)
    if _re.search(r"comment avez|o[uù] avez-vous|source|how did you hear", lab):
        return "Site d'emploi"
    return None


def _pick_option(options: list, val: str):
    v = (val or "").lower()
    alias = {"monsieur": ["monsieur", "m.", "mr", "homme", "male"], "madame": ["madame", "mme", "mrs", "ms", "femme", "female"], "bac+3": ["bac+3", "bac +3", "licence", "bachelor", "bac + 3"], "bac+2": ["bac+2", "bac +2", "bts", "dut", "bac + 2"],
             "bac+5": ["bac+5", "bac +5", "master", "bac + 5"], "bac": ["bac", "baccalauréat"],
             "site d'emploi": ["site", "internet", "job", "france travail", "hellowork", "annonce", "autre"],
             "france": ["france"], "+33": ["+33", "(+33)", "france", "fr ", "33"]}
    for cand in alias.get(v, [v]):
        for o in options or []:
            if cand and cand in o.lower():
                return o
    return None


_YES_Q = _re.compile(r"disponib|autoris|droit de travailler|work in france|permis|mobil|t[ée]l[ée]travail|accept|d[ée]placement|"
                     r"exp[ée]rience (en|sur|dans)|ma[iî]tris|connaiss|utilis|majeur|18 ans|plein|temps complet|cdi|"
                     r"int[ée]ress|horaires|v[ée]hicul|motiv", _re.I)
_NO_Q = _re.compile(r"handicap|rqth|th[ /]|travailleur handicap|ancien salari|d[ée]j[àa] (travaill|postul)|parrain|r[ée]f[ée]r|"
                    r"recommand|sponsor|visa|non.?concurrence|condamn|newsletter|alerte", _re.I)
_PLACEHOLDER = _re.compile(r"^\s*(-+|s[ée]lection|choisi|choose|select|veuillez|--|\.\.\.|aucun|$)", _re.I)


def _profile_answer(lab: str, info: dict):
    """Réponse à une question ouverte tirée du profil (jamais inventée), sinon None."""
    prof = info.get("profil") or {}
    rep = prof.get("reponses_types") or {}
    exps = prof.get("experiences") or []
    for key, val in rep.items():  # réponses types saisies dans le questionnaire
        k = key.replace("_", " ").lower()
        if val and len(k) > 3 and (k in lab or lab in k):
            return str(val)
    if exps and _re.search(r"poste (actuel|occup)|fonction actuelle|intitul[ée] du poste actuel|current (title|position)|dernier poste", lab):
        return exps[0].get("poste")
    if exps and _re.search(r"(entreprise|employeur|soci[ée]t[ée]) actuel|current (company|employer)|dernier employeur", lab):
        return exps[0].get("entreprise")
    forms = prof.get("formations") or []
    if forms and _re.search(r"dipl[ôo]me|formation|[ée]cole|[ée]tablissement|degree|school", lab):
        f = forms[0]
        return f if isinstance(f, str) else " – ".join(str(x) for x in (f.get("diplome"), f.get("ecole")) if x)
    if _re.search(r"logiciel|outil|software|comp[ée]tence|skills", lab) and prof.get("logiciels"):
        return ", ".join(prof["logiciels"][:8])
    return None


def _radio_choice(question: str, options: list[dict], civilite: str | None = None) -> dict | None:
    """Choix prudent et honnête pour une question fermée."""
    q = (question or "").lower()
    labs = [(o, (o.get("label") or "").strip().lower()) for o in options]
    def find(*words):
        return next((o for o, l in labs for w in words if l == w or l.startswith(w + " ") or l.startswith(w + ",")), None)
    if _re.search(r"civilit|genre|gender|titre|salutation", q) or any(l in ("madame", "monsieur", "mme", "m.", "mr", "mrs")
                                                                    for _o, l in labs):
        civ = (civilite or "").lower()
        if civ.startswith("monsieur"):
            return find("monsieur", "m.", "m", "mr", "homme", "male")
        if civ.startswith("madame"):
            return find("madame", "mme", "mme.", "mrs", "ms", "femme", "female")
        return find("ne se prononce pas", "non précisé", "mx", "autre", "je ne souhaite pas répondre")
    if find("oui", "yes") and find("non", "no"):
        if _NO_Q.search(q):
            return find("non", "no")
        return find("oui", "yes") if _YES_Q.search(q) else find("non", "no")
    return find("autre", "other", "non précisé", "ne se prononce pas", "je ne souhaite pas répondre") or options[0]


_OTP = _re.compile(r"\bcode\b.{0,40}(v[ée]rif|re[çc]u|confirm|s[ée]curit|validation|e-?mail|chiffres)|"
                  r"(v[ée]rification|confirmation|validation).{0,25}\bcode\b|\botp\b|one.time", _re.I)


def rule_decide(state: dict, info: dict) -> dict | None:
    """Décide sans IA. None = cas non reconnu."""
    fields = state["fields"]
    # le site envoie un code de vérification par e-mail : on va le lire dans la boîte du candidat
    for f in fields:
        if f["tag"] == "input" and f.get("type") in ("text", "number", "tel", "") and not f.get("value") and \
                _OTP.search(" ".join(str(f.get(k) or "") for k in ("label", "placeholder", "name", "question"))):
            return {"status": "need_code", "raison": "code de vérification envoyé par e-mail", "i": f["i"]}
    actions, unknown = [], []
    inputs = [f for f in fields if f["tag"] in ("input", "textarea", "select")
              and f["type"] not in ("submit", "button", "image", "reset", "search")]
    # un vrai formulaire de candidature (et pas juste une recherche ou une inscription à la newsletter)
    is_form = any(f["type"] == "file" for f in inputs) or (
        any(f["type"] == "email" or _re.search(r"e-?mail", (f.get("label") or ""), _re.I) for f in inputs)
        and any(_re.search(r"nom|name|pr[ée]nom|t[ée]l|phone", (f.get("label") or ""), _re.I) for f in inputs)) \
        or (state.get("_form_seen") and bool(inputs)) \
        or (state.get("_cv_done") and bool(inputs))  # étapes suivantes (ex. Michael Page : e-mail puis « Suivant »)
    radios_done = set()
    for f in inputs:
        lab = (f.get("label") or "").lower()
        t = f["type"]
        if t == "file":
            if f.get("value"):
                continue
            acc = (f.get("accept") or "").lower()
            photo = _re.search(r"photo|portrait|avatar|image", lab) or (acc and "pdf" not in acc and ("image" in acc or "jpg" in acc)) \
                or (_re.search(r"jpg|png", lab) and "pdf" not in lab)
            if photo:
                continue  # champ photo : on ne met pas le CV dedans (et on n'envoie pas de photo)
            if _re.search(r"lettre|cover|motivation", lab):
                actions.append({"i": f["i"], "action": "upload_letter"})
            elif not any(a.get("action") == "upload_cv" for a in actions) or _re.search(r"\bcv\b|resume|curriculum", lab):
                actions.append({"i": f["i"], "action": "upload_cv"})
            continue
        if t == "checkbox":
            if _ACCOUNT.search(lab) and not f.get("checked") and f.get("required"):
                return {"status": "need_account", "raison": "le site impose la création d'un compte", "actions": []}
            if not f.get("checked") and (_CONSENT.search(lab) or (f.get("required") and not _NO_CHECK.search(lab))) \
                    and not _NO_CHECK.search(lab):
                actions.append({"i": f["i"], "action": "check"})
            continue
        if t == "radio":
            key = f.get("name") or f.get("question") or f["i"]
            if key in radios_done:
                continue
            radios_done.add(key)
            group = [g for g in inputs if g["type"] == "radio" and (g.get("name") or g.get("question") or g["i"]) == key]
            if any(g.get("checked") for g in group):
                continue
            if not is_form and not any(g.get("required") for g in group):
                continue
            choice = _radio_choice(f.get("question") or "", group, _civilite(info))
            if choice is None and _re.search(r"madame|monsieur", " ".join((g.get("label") or "").lower() for g in group)):
                unknown.append(f)  # civilité obligatoire non renseignée dans le profil
                continue
            if choice:
                actions.append({"i": choice["i"], "action": "check"})
            continue
        if f.get("value") and f["tag"] != "select":
            continue
        val = _value_for(lab, f, info)
        if val is None and is_form:
            val = _profile_answer(lab, info)
        if f["tag"] == "select":
            opts = [o for o in (f.get("options") or []) if not _PLACEHOLDER.match(o)]
            cur = (f.get("value") or "")
            already = cur and not _PLACEHOLDER.match(cur) and any(cur.lower() == o.lower() for o in opts)
            opt = _pick_option(opts, val) if val else None
            if not opt and _re.search(r"salai|salary|r[ée]mun|pr[ée]tention", lab):
                if not f.get("required") and not already:
                    continue  # salaire facultatif : on ne répond pas
                opt = _pick_range(opts, _salary_target(info)) or next(
                    (o for o in opts if _re.search(r"n[ée]goci|pas de pr[ée]f|indiff|non communiqu", o, _re.I)), None)
                if not opt and not already:
                    if f.get("required"):
                        unknown.append(f)  # pas de prétentions connues : on ne choisit pas un salaire au hasard
                    continue
            if not opt and not already and any("+33" in o or o.strip().lower() == "france" for o in opts) and \
                    (f.get("required") or is_form):
                opt = next((o for o in opts if "+33" in o), None) or next(o for o in opts if o.strip().lower() == "france")
            if not opt and (f.get("required") or is_form) and not already and opts:
                q = (f.get("question") or lab)
                fake = [{"i": k, "label": o} for k, o in enumerate(opts)]
                ch = _radio_choice(q, fake, _civilite(info))
                opt = ch["label"] if ch and (f.get("required") or val) else None
            if opt and cur.lower() != opt.lower():
                actions.append({"i": f["i"], "action": "select", "value": opt})
            continue
        if val is None:
            if f.get("required") and not f.get("value"):
                if t in ("text", "") and _re.search(r"\bdate\b|jj/mm|dd/mm|mm/dd", lab):
                    val = datetime.now().strftime("%d/%m/%Y")  # date de disponibilité : immédiate
                elif t in ("text", "textarea", "") and is_form and lab:
                    val = "Voir mon CV joint."  # question ouverte sans réponse dans le profil : on renvoie au CV
                else:
                    unknown.append(f)
                    continue
            else:
                continue
        actions.append({"i": f["i"], "action": "fill", "value": val})
    if unknown:
        return None
    # fenêtre « Confirmer votre candidature ? [Annuler] [Envoyer] » : on confirme
    for f in fields:
        if f.get("dialog") and f["tag"] not in ("input", "textarea", "select") and _CONFIRM.search(f.get("label") or ""):
            return {"status": "continue", "raison": "règle : confirmation de l'envoi", "actions": [{"i": f["i"], "action": "click"}]}
    clickables = [f for f in fields if (f["tag"] not in ("input", "textarea", "select") or f["type"] in ("submit", "button"))
                  and not _SOCIAL.search(f.get("label") or "") and not (f.get("href") or "").endswith("#postuler")]
    if not is_form and state.get("_form_seen"):
        # étape suivante d'un formulaire déjà rempli (ex. HelloWork « Continuer » puis « Envoyer ma candidature »)
        for rx in _SUBMIT:
            for f in clickables:
                if rx.search(f.get("label") or "") and f["tag"] != "a" and not _CV_CHOICE.search(f.get("label") or ""):
                    return {"status": "continue", "raison": "règle : étape suivante du formulaire",
                            "actions": [{"i": f["i"], "action": "click"}]}
    if not is_form:
        # page d'annonce : choix « postuler avec mon CV / sans compte », bouton « Postuler », lien vers l'offre d'origine
        for f in clickables:
            if _CV_CHOICE.search(f.get("label") or "") and state.get("_cv_done", 0) < 2:
                return {"status": "continue", "raison": "règle : postuler avec le CV", "actions": [{"i": f["i"], "action": "click"}]}
        for f in clickables:
            if _APPLY.search(f.get("label") or ""):
                return {"status": "continue", "raison": "règle : bouton postuler", "actions": [{"i": f["i"], "action": "click"}]}
        for f in clickables:
            if f["tag"] == "a" and _RELAY.search(f.get("label") or "") and f.get("href"):
                return {"status": "continue", "raison": "règle : offre d'origine", "actions": [{"i": f["i"], "action": "goto", "value": f["href"]}]}
        if not state.get("_scrolled"):
            return {"status": "continue", "raison": "règle : formulaire plus bas", "actions": [{"i": -1, "action": "scroll"}]}
        return None  # pas de formulaire de candidature (recherche, newsletter…) : on n'envoie rien
    for rx in _SUBMIT:
        for f in clickables:
            if rx.search(f.get("label") or "") and f["tag"] != "a" and not _CV_CHOICE.search(f.get("label") or ""):
                return {"status": "continue", "raison": "règle : formulaire rempli", "actions": actions + [{"i": f["i"], "action": "click"}]}
    if actions:
        # ex. Robert Half : on dépose d'abord le CV, les autres champs apparaissent ensuite
        return {"status": "continue", "raison": "règle : champs remplis, suite de la page attendue", "actions": actions}
    return None


def _domain(url: str) -> str:
    from urllib.parse import urlparse
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def blocked_domains() -> dict:
    """Sites qui demandent un compte : on ne les retente pas avant que le candidat se soit connecté."""
    try:
        data = json.loads(env("SITE_BLOCKED_DOMAINS", "{}") or "{}")
    except ValueError:
        return {}
    now = datetime.now().isoformat(timespec="minutes")
    return {d: t for d, t in data.items() if t > now}


def block_reasons() -> dict:
    """Pourquoi chaque site est en pause : « captcha » (vérification anti-robot) ou « compte » (connexion demandée)."""
    try:
        data = json.loads(env("SITE_BLOCKED_REASONS", "{}") or "{}")
    except ValueError:
        return {}
    actifs = blocked_domains()
    return {d: r for d, r in data.items() if d in actifs}


def _block_domain(dom: str, hours: int = 12, why: str = "compte") -> None:
    from .config import save_settings
    data = blocked_domains()
    data[dom] = (datetime.now() + timedelta(hours=hours)).isoformat(timespec="minutes")
    reasons = block_reasons()
    reasons[dom] = why
    save_settings({"SITE_BLOCKED_DOMAINS": json.dumps(data), "SITE_BLOCKED_REASONS": json.dumps(reasons)})


def hw_pause() -> tuple[str, str] | None:
    """HelloWork en pause ? Renvoie (raison, heure de reprise « HH:MM ») ou None."""
    b = blocked_domains()
    dom = next((d for d in b if d.endswith("hellowork.com")), None)
    if not dom:
        return None
    return block_reasons().get(dom, "inconnu"), b[dom][11:16]


def _unblock_domain(dom: str) -> None:
    """Après une connexion, on peut retenter ce site tout de suite."""
    from .config import save_settings
    data = {d: t for d, t in blocked_domains().items() if not (d == dom or d.endswith("." + dom))}
    save_settings({"SITE_BLOCKED_DOMAINS": json.dumps(data)})


HW_LOGIN = "https://www.hellowork.com/fr-fr/candidat/connexion-inscription.html#connexion"


def _hw_logged_out(page) -> bool:
    try:
        return page.locator('input[name="HasAcceptedCGU"]').count() > 0 or "Créez votre compte Hellowork" in page.inner_text("body")[:20000]
    except Exception:
        return False


HW_ESPACE = "https://www.hellowork.com/fr-fr/candidat/mes-candidatures.html"


def _hw_session_ok(page) -> bool:
    """Session HelloWork ouverte ? On ouvre « Mes candidatures », une page réservée aux personnes connectées :
    HelloWork renvoie vers sa page de connexion si la session est fermée. (Avant la v102, on regardait la page
    de connexion elle-même, qui garde son formulaire même quand on est connecté : « pas connecté » à tort.)"""
    page.goto(HW_ESPACE, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    return _hw_espace_ok(page.url, page.locator("input[type=password]:visible").count())


def _hw_espace_ok(final_url: str, visible_pwd: int) -> bool:
    return "connexion-inscription" not in (final_url or "").lower() and not visible_pwd


def _hw_login(page, back_url: str) -> bool:
    """Reconnecte l'agent à HelloWork avec l'e-mail et le mot de passe saisis dans Réglages."""
    email, pwd = env("HELLOWORK_EMAIL") or env("EMAIL_ADDRESS"), env("HELLOWORK_PASSWORD")
    # HelloWork affiche une vérification anti-robot sur sa page de connexion : on ne s'y connecte pas
    # automatiquement par défaut (la personne se connecte une fois dans la fenêtre, « Rester connecté·e » coché).
    if not (email and pwd) or env("HW_AUTO_LOGIN", "0") != "1":
        return False
    try:
        page.goto(HW_LOGIN, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        from .ft_apply import _accept_cookies_min
        _accept_cookies_min(page)
        if page.locator("#email2, input[name=email2]").count() == 0:
            page.get_by_text("Se connecter", exact=True).first.click()
            page.wait_for_timeout(1500)
        page.locator("#email2, input[name=email2]").first.fill(email)
        page.locator("#password2, input[name=password2]").first.fill(pwd)
        try:
            page.locator("#remember, input[name=remember]").first.check(force=True)
        except Exception:
            pass
        page.get_by_role("button", name="Je me connecte").first.click()
        page.wait_for_timeout(5000)
        page.goto(back_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        return not _hw_logged_out(page)
    except Exception as e:
        log.info("Connexion HelloWork impossible : %s", e)
        return False


def skipped_domains() -> set[str]:
    raw = env("SITE_SKIP_DOMAINS", "apec.fr,cadremploi.fr,indeed.com,fr.indeed.com")
    return {d.strip().lower() for d in raw.split(",") if d.strip()}


def _alive(ctx, page):
    """Page de travail encore ouverte (si le site a fermé la sienne, on reprend le dernier onglet ouvert)."""
    if not page.is_closed():
        return page
    import time
    for _ in range(16):  # un site relais ferme parfois sa fenêtre juste après en avoir ouvert une autre
        pages = [pg for pg in ctx.pages if not pg.is_closed()]
        if pages:
            return pages[-1]
        time.sleep(0.5)
    raise RuntimeError("le site a fermé la fenêtre de candidature")


def _state(page) -> tuple[dict, dict]:
    """Champs de la page et de ses cadres (iframes) ; renvoie l'état et {index: frame}."""
    state, where, start = None, {}, 0
    for fr in [page.main_frame] + [f for f in page.frames if f is not page.main_frame]:
        try:
            st = fr.evaluate(EXTRACT_JS, start)
        except Exception:
            continue
        for f in st["fields"]:
            where[f["i"]] = fr
        start += 100
        if state is None:
            state = st
        else:
            state["fields"] += st["fields"]
            state["captcha"] = state["captcha"] or st["captcha"]
            state["errors"] = (state.get("errors") or []) + (st.get("errors") or [])
            state["form_count"] = state.get("form_count", 0) + st.get("form_count", 0)
            if st["fields"]:
                state["text"] += " | CADRE : " + st["text"][:800]
    state = state or {"url": page.url, "title": "", "text": "", "captcha": False, "fields": [], "errors": [], "form_count": 0}
    state["fields"] = state["fields"][:120]
    return state, where


def _scroll(page) -> None:
    try:
        for _ in range(6):
            page.mouse.wheel(0, 1400)
            page.wait_for_timeout(350)
        page.evaluate("() => { const p = document.querySelector('#postuler, form, [id*=apply], [class*=apply]'); if (p) p.scrollIntoView(); }")
        page.wait_for_timeout(800)
    except Exception:
        pass


class _Stop(Exception):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _settle(page, max_ms: int = 15000) -> None:
    """Attend la fin des redirections (sites relais : aplitrak, xtramile, directemploi…)."""
    last, stable, waited = page.url, 0, 0
    while waited < max_ms and stable < 2:
        page.wait_for_timeout(1000)
        waited += 1000
        stable = stable + 1 if page.url == last else 0
        last = page.url


def _follow_module(page, module) -> bool:
    """Applique la fiche du site : URL directe du formulaire, ou lien vers l'offre d'origine. True si on a bougé."""
    if module is None:
        return False
    direct = module.direct_url(page.url)
    if direct != page.url:
        page.goto(direct, wait_until="domcontentloaded", timeout=45000)
        _settle(page)
        return True
    for sel in module.relay_selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            href = loc.get_attribute("href", timeout=3000) or ""
            if href.startswith("http") and sites.domain(href) != sites.domain(page.url):
                page.goto(href, wait_until="domcontentloaded", timeout=45000)
                _settle(page)
                return True
        except Exception:
            continue
    return False


# simulation : tout bouton dont le libellé ressemble de près ou de loin à un envoi arrête la simulation
_DRY_STOP = _re.compile(r"postul|candidat|envo|soumet|submit|apply|send|valid|termin|confirm|finish|go$|ok$", _re.I)


_AI_NEEDED: dict = {}
_IA_SITES = DATA_DIR / "claude_sites.json"


def ia_sites_today() -> dict:
    """Appels à Claude d'aujourd'hui, par site (pour voir où part le budget du jour)."""
    try:
        d = json.loads(_IA_SITES.read_text(encoding="utf-8"))
        return d.get("sites", {}) if d.get("jour") == date.today().isoformat() else {}
    except Exception:
        return {}


def note_ia_site(dom: str) -> None:
    data = ia_sites_today()
    data[dom] = data.get(dom, 0) + 1
    try:
        _IA_SITES.write_text(json.dumps({"jour": date.today().isoformat(), "sites": data}), encoding="utf-8")
    except Exception:
        pass
SANS_ISSUE = "site qui n'aboutit jamais automatiquement, même avec Claude"


def _sans_issue(d: str) -> bool:
    """Site où Claude a déjà été essayé plusieurs fois sans aucun envoi réussi (ex. hw-recruteur.com : 45 échecs
    en décembre 2026, 4 appels à Claude à chaque fois, soit tout le budget du jour). On n'y dépense plus Claude,
    sauf un essai par semaine au cas où le site aurait changé."""
    e = sites.stats().get(d) or {}
    if e.get("ok") or e.get("ko", 0) < 4 or e.get("ia", 0) < 3:
        return False
    essai = e.get("essai_ia", "")
    if essai and essai > (datetime.now() - timedelta(days=7)).isoformat(timespec="minutes"):
        return True
    sites.mark(d, "essai_ia", datetime.now().isoformat(timespec="minutes"))  # essai hebdomadaire autorisé
    return False
_AI_SKIP = DATA_DIR / "attente_claude.json"


def _ai_skip_today() -> set:
    try:
        d = json.loads(_AI_SKIP.read_text(encoding="utf-8"))
        return set(d.get("ids", [])) if d.get("jour") == date.today().isoformat() else set()
    except Exception:
        return set()


def _ai_skip_add(oid: int) -> None:
    ids = _ai_skip_today() | {oid}
    try:
        _AI_SKIP.write_text(json.dumps({"jour": date.today().isoformat(), "ids": sorted(ids)}), encoding="utf-8")
    except Exception:
        pass  # domaine -> jour où il a fallu Claude alors que le plafond était atteint


def _needs_account(o) -> bool:
    u = o.url_candidature or o.url
    m = sites.module_for(u)
    if m and m.needs_account:
        return True
    e = sites.stats().get(sites.domain(u)) or {}
    return not e.get("ok") and (e.get("results") or {}).get("need_login", 0) >= 2


def _is_final_submit(label: str) -> bool:
    return bool(_SUBMIT[0].search(label or "") or _SUBMIT[1].search(label or ""))


def _filled(state: dict) -> list:
    return [(f.get("label"), f.get("value")) for f in state["fields"]
            if f["tag"] in ("input", "textarea", "select") and f.get("value") and f["type"] not in ("submit", "button")]


def apply_offer(offer_id: int, dry_run: bool = False, decide=None, sans_ia: bool = False) -> dict:
    from playwright.sync_api import sync_playwright

    from .ft_apply import _accept_cookies_min, _launch
    from .llm import QuotaReached

    with get_session() as s:
        o = s.get(Offer, offer_id)
        if not o or not o.lettre:
            return {"ok": False, "status": "error", "message": "offre introuvable ou lettre non rédigée"}
        url = o.url_candidature or o.url
        o_ent = o.entreprise or ""
        from . import activity
        activity.set(f"Candidature en cours : {o.titre} — {o.entreprise or 'entreprise'} ({sites.domain(url)})")
        system = AGENT_SYSTEM.replace("{candidat}", _candidate(o))
        letter_pdf = o.lettre_pdf
        from .profile import load_profile
        prof = load_profile()
        info = {"identite": prof.get("identite", {}) or {}, "lettre": (o.lettre_courte or o.lettre or "")[:2800],
                "salaire_offre": o.salaire or "", "adresse": (prof.get("reponses_types") or {}).get("adresse", ""),
                "profil": prof, "titre": o.titre}
    model = env("SITE_MODEL", "") or env("SCORING_MODEL")
    use_rules = decide is None
    from .llm import available as _ai
    from .llm import quota_blocked
    q_blocked = bool(quota_blocked()) and not sans_ia
    ai_ok = _ai() and not sans_ia and not q_blocked
    decide = decide or (lambda page_state: ask_json(system, "PAGE ACTUELLE :\n" + json.dumps(page_state, ensure_ascii=False),
                                                     model=model, max_tokens=1500))
    PROOFS.mkdir(exist_ok=True)
    proof = PROOFS / f"site_{offer_id}.png"
    import app.ft_apply as fta
    status, reason, final_url = "error", "", url
    prev_sig, ai_calls = None, 0
    learned, rec_clicked = [], set()
    import time
    t_start = time.time()
    blocked_now = set(blocked_domains())
    last_submit, submit_fail = None, 0
    scrolled, form_seen = False, False
    last_state: dict = {}
    try:
        with _lock, sync_playwright() as p:
            ctx = _launch(p, PROFILE_DIR)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            known_pages = {id(pg) for pg in ctx.pages}
            hw_tried = False
            empty_rounds = 0
            code_tries, code_since = 0, datetime.now()
            cv_done, same_rule, last_rule = 0, 0, None
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                try:
                    _settle(page)
                except Exception:  # le site relais a ouvert l'offre dans un autre onglet et fermé le sien
                    page = _alive(ctx, page)
                    _settle(page)
                for _hop in range(3):  # relais successifs (France Travail → aplitrak → site du recruteur…)
                    if not _follow_module(page, sites.module_for(page.url)):
                        break
                mod = sites.module_for(page.url)
                if mod and mod.needs_account:
                    raise _Stop("need_account", mod.note or "ce site impose un compte")
                if "hellowork.com" in page.url and _hw_logged_out(page):
                    _scroll(page)
                    if _hw_logged_out(page):
                        hw_tried = True
                        _hw_login(page, page.url)
                for step in range(MAX_STEPS):
                    page = _alive(ctx, page)
                    here = sites.domain(page.url)
                    if step > 0 and here != sites.domain(url) and any(
                            here == b or here.endswith("." + b) for b in blocked_now):
                        # arrivé (depuis un autre site) sur un site connu pour son captcha : inutile d'aller plus loin
                        status, reason = "blocked", f"captcha (site {here} déjà connu)"
                        break
                    _accept_cookies_min(page)
                    if step == 0:
                        _scroll(page)
                    state, where = _state(page)
                    last_state = state
                    # les messages d'alerte (bandeau, « toast ») peuvent contenir la confirmation
                    low = (state["text"] + " " + " ".join(state.get("errors") or [])).lower()
                    mod = sites.module_for(page.url)
                    if any(w in low for w in SUCCESS_WORDS + (mod.success if mod else ())):
                        status, reason = "submitted", "confirmation affichée"
                        break
                    if step == 0 and any(w in low for w in EXPIRED_WORDS):
                        status, reason = "expired", "offre expirée ou retirée"
                        break
                    if state["captcha"] or any(w in low for w in (
                            "cloudflare", "vérifiez que vous êtes humain", "verify you are human", "attention required",
                            "clique ici pour vérifier", "cliquez ici pour vérifier", "friendlycaptcha", "friendly captcha",
                            "êtes-vous un robot", "are you a robot", "activité inhabituelle")):
                        status, reason = "blocked", "captcha"
                        break
                    if any(f["type"] == "password" for f in state["fields"]):
                        if "hellowork.com" in page.url and not hw_tried:
                            hw_tried = True
                            _hw_login(page, url)
                            continue
                        status, reason = "need_account", "le site demande de se connecter ou de créer un compte"
                        break
                    if last_submit is not None:
                        # on vient de cliquer sur « Envoyer » : le site a-t-il accepté ?
                        prev_url, prev_filled = last_submit
                        errs = [e for e in state.get("errors", []) if e]
                        same_page = sites.domain(page.url) == sites.domain(prev_url)
                        if same_page and prev_filled and not _filled(state) and not errs and state.get("form_count", 0) <= 2 \
                                and not re.search(r"une erreur|error|échec|a échoué|failed|réessayer|try again|invalide", low):
                            status, reason = "submitted", "formulaire envoyé (le site n'affiche pas de message de confirmation)"
                            break
                        dialog_open = any(f.get("dialog") for f in state["fields"])
                        if same_page and page.url == prev_url and _filled(state) == prev_filled and not dialog_open:
                            submit_fail += 1
                            prev_sig = None  # on relit la page (messages d'erreur) et on retente une fois
                            if submit_fail >= 2:
                                status = "rejected"
                                reason = ("le site refuse le formulaire : " + " ; ".join(errs[:3])) if errs else \
                                    "le site ne confirme pas l'envoi (formulaire inchangé)"
                                break
                        last_submit = None
                    state["_scrolled"], state["_form_seen"], state["_cv_done"] = scrolled, form_seen, cv_done
                    sig = json.dumps([state["url"]] + [(f.get("label"), f.get("value"), f.get("checked")) for f in state["fields"]])
                    res = rule_decide(state, info) if (use_rules and sig != prev_sig) else None
                    if res is None and use_rules:  # ce que Claude a déjà fait sur ce site : refait sans lui
                        res = recipes.decide(state, sites.domain(page.url), rec_clicked)
                    prev_sig = sig
                    if res is not None:
                        if res.get("raison") == "règle : postuler avec le CV":
                            cv_done += 1
                        # même règle appliquée sans effet plusieurs fois de suite : on arrête de boucler
                        key = (res.get("raison"), json.dumps(res.get("actions", []), sort_keys=True, default=str))
                        same_rule = same_rule + 1 if key == last_rule else 0
                        last_rule = key
                        if same_rule >= 3 and res.get("status") == "continue":
                            res = None
                    if res is not None and res.get("status") == "need_code":
                        if dry_run:
                            status, reason = "simulation", "arrêt : le site demande un code de vérification par e-mail"
                            break
                        if code_tries >= 1:
                            status, reason = "blocked", "code de vérification refusé ou non reçu"
                            break
                        code_tries += 1
                        from .mailer import wait_for_code
                        code = wait_for_code(code_since, hints=(sites.domain(page.url).split(".")[0],))
                        if not code:
                            status, reason = "blocked", "code de vérification non reçu par e-mail"
                            break
                        loc = where.get(res["i"], page.main_frame).locator(f'[data-jp="{res["i"]}"]').first
                        try:
                            loc.fill(code)
                        except Exception:
                            status, reason = "blocked", "impossible de saisir le code de vérification"
                            break
                        prev_sig = None
                        continue
                    if res is not None:
                        if any(a.get("action") == "scroll" for a in res.get("actions", [])):
                            scrolled = True
                        if any(a.get("action") in ("fill", "upload_cv") for a in res.get("actions", [])):
                            form_seen = True
                        status, reason = res["status"], res.get("raison", "")
                        if status == "need_account" and "hellowork.com" in page.url and not hw_tried:
                            hw_tried = True  # session HelloWork expirée : on se reconnecte et on recommence
                            _hw_login(page, url)
                            continue
                        if status != "continue":
                            break
                    elif use_rules and q_blocked:
                        status, reason = "quota", "limite de l'abonnement Claude atteinte"  # retenté demain, sans pénalité
                        break
                    elif use_rules and not ai_ok:
                        status, reason = "blocked", "formulaire non reconnu (JobPilot fonctionne sans IA)"
                        break
                    elif use_rules and not budget_ok("site", env_int("SITE_AI_MAX_DAY", 60)):
                        status, reason = "quota", "quota d'aide Claude du jour atteint"  # l'offre reste en file
                        break
                    elif use_rules and ai_calls == 0 and _sans_issue(sites.domain(page.url)):
                        # ce site n'a jamais abouti, même avec Claude : on garde l'aide de Claude pour les autres
                        status, reason = "blocked", SANS_ISSUE
                        break
                    elif use_rules and "hellowork.com" in page.url and ai_calls >= 2:
                        status, reason = "blocked", "HelloWork : formulaire non affiché (candidature externe)"
                        break
                    elif use_rules and ai_calls >= 4:
                        status, reason = "blocked", "formulaire trop complexe"
                        break
                    try:
                        if res is None:
                            ai_calls += 1
                            if use_rules:
                                note_call("site")
                                sites.note(page.url, "ia")
                                note_ia_site(sites.domain(page.url))
                            res = decide(state)
                            if use_rules:
                                learned.extend(recipes.from_ai(res, state, sites.domain(page.url), info.get("identite")))
                    except QuotaReached:
                        status, reason = "quota", "limite Claude atteinte"
                        break
                    except ValueError as e:  # réponse illisible : on retente au tour suivant
                        log.info("Réponse agent illisible : %s", e)
                        continue
                    status, reason = res.get("status", "blocked"), res.get("raison", "")
                    log.info("Agent offre %s, étape %s : %s — %s (%s)", offer_id, step, status, reason[:100], page.url[:90])
                    if status == "continue" and not res.get("actions"):
                        sub = next((f for rx in _SUBMIT for f in state["fields"]
                                    if f["tag"] != "a" and rx.search(f.get("label") or "") and not _SOCIAL.search(f.get("label") or "")), None)
                        if sub is None or empty_rounds >= 1:
                            status, reason = "blocked", "l'agent ne trouve pas comment envoyer"
                            break
                        empty_rounds += 1
                        res["actions"] = [{"i": sub["i"], "action": "click"}]
                    if status != "continue":
                        break
                    for a in res.get("actions", [])[:25]:
                        act, idx = a.get("action"), a.get("i")
                        fr = where.get(idx, page.main_frame) if isinstance(idx, int) else page.main_frame
                        loc = fr.locator(f'[data-jp="{idx}"]').first
                        field = next((f for f in state["fields"] if f["i"] == idx), {})
                        lbl = (field.get("label") or "").lower()
                        has_form = any(f2["tag"] in ("input", "textarea", "select") and f2["type"] not in ("submit", "button", "search")
                                       for f2 in state["fields"])
                        # simulation : on ne clique jamais un bouton qui pourrait envoyer (sur Meteojob ou HelloWork,
                        # « Postuler » envoie directement la candidature quand on est connecté) ; seuls les liens passent
                        if dry_run and act == "click" and (field.get("tag") != "a" or has_form) and not _CV_CHOICE.search(lbl) and (
                                _DRY_STOP.search(lbl) or _is_final_submit(lbl) or _APPLY.search(lbl)):
                            status, reason = "simulation", "arrêt avant le clic d'envoi final"
                            break
                        try:
                            if act == "fill":
                                loc.fill(str(a.get("value", ""))[:4000])
                            elif act == "select":
                                val = str(a.get("value", ""))
                                try:
                                    loc.select_option(label=val, timeout=5000)
                                except Exception:
                                    try:
                                        loc.select_option(val, timeout=5000)
                                    except Exception:  # liste dessinée (pas un vrai <select>) : on l'ouvre et on clique l'option
                                        try:
                                            loc.click(timeout=5000)
                                            page.wait_for_timeout(600)
                                        except Exception:
                                            pass
                                        opt = fr.get_by_role("option", name=val).first
                                        if opt.count() == 0:
                                            opt = fr.get_by_text(val, exact=True).first
                                        opt.click(timeout=5000)
                            elif act == "check":
                                try:
                                    loc.check(force=True, timeout=5000)
                                except Exception:  # case/radio dessinée : clic JS + événements
                                    loc.evaluate("e => { e.click(); if (!e.checked) { e.checked = true; "
                                                 "e.dispatchEvent(new Event('input', {bubbles: true})); "
                                                 "e.dispatchEvent(new Event('change', {bubbles: true})); } }", timeout=5000)
                            elif act == "upload_cv":
                                loc.set_input_files(str(cv_for(info.get("titre", ""), CV_PATH)))
                            elif act == "upload_letter" and letter_pdf:
                                loc.set_input_files(letter_pdf)
                            elif act == "click":
                                if field.get("tag") != "a" and _is_final_submit(field.get("label") or ""):
                                    last_submit = (page.url, _filled(state))
                                try:
                                    loc.click(timeout=8000)
                                except Exception:
                                    loc.evaluate("e => e.click()", timeout=5000)  # bouton masqué par un bandeau
                                page.wait_for_timeout(3000)
                            elif act == "goto":
                                target = str(a.get("value") or field.get("href") or "")
                                if target.startswith("http"):
                                    page.goto(target, wait_until="domcontentloaded", timeout=45000)
                                    page.wait_for_timeout(3000)
                                    break
                            elif act == "scroll":
                                _scroll(page)
                        except Exception as e:
                            log.info("Action %s ignorée : %s", a, str(e)[:200])
                        page = _alive(ctx, page)
                        page.wait_for_timeout(random.randint(300, 900))
                    if status == "simulation":
                        break
                    page = _alive(ctx, page)
                    page.wait_for_timeout(2500)
                    # Un clic a ouvert un nouvel onglet (bouton « Postuler » en target=_blank) : on le suit,
                    # sans fermer l'ancien (certains sites ouvrent puis referment une fenêtre de passage)
                    opened = [pg for pg in ctx.pages if not pg.is_closed() and pg is not page
                              and pg.url not in ("", "about:blank") and id(pg) not in known_pages]
                    if opened:
                        newest = opened[-1]
                        try:
                            newest.wait_for_load_state("domcontentloaded", timeout=20000)
                            newest.wait_for_timeout(2000)
                        except Exception:
                            pass
                        if not newest.is_closed():
                            page = newest
                    known_pages.update(id(pg) for pg in ctx.pages)
                    page = _alive(ctx, page)
                else:
                    status, reason = "blocked", "trop d'étapes sans confirmation"
                final_url = page.url
                if dry_run:
                    try:
                        last_state = _state(page)[0]  # état rempli, juste avant le clic d'envoi
                    except Exception:
                        pass
                try:
                    page.screenshot(path=str(proof), full_page=True)
                except Exception:
                    pass
            except _Stop as e:
                status, reason, final_url = e.status, e.reason, page.url
            except Exception as e:  # page fermée par le site, plantage du navigateur… : échec ponctuel
                status, reason = "error", f"erreur navigateur : {str(e)[:120]}"
            finally:
                ctx.close()
    finally:
        pass
    # résultat normalisé
    if status == "blocked" and re.search(r"captcha|anti-?robot|cloudflare", reason, re.I):
        result = "captcha"
    elif status == "need_account":
        result = "need_login"
    elif status in ("submitted", "expired", "rejected", "quota", "error"):
        result = status
    elif status == "simulation":
        result = "simulation"
    else:
        result = "unsupported"
    if dry_run:
        return {"ok": True, "status": status, "resultat": result, "message": f"Simulation : {status} ({reason})",
                "preuve": str(proof), "site": sites.domain(final_url),
                "diagnostic": {"url": last_state.get("url"), "erreurs": last_state.get("errors"),
                               "champs": [{k: f.get(k) for k in ("i", "tag", "type", "label", "value", "checked", "required")}
                                          for f in last_state.get("fields", [])][:60]}}
    if status == "quota":
        # ce site a besoin de Claude et le plafond du jour est atteint : on ne le retente pas avant demain
        _AI_NEEDED[sites.domain(final_url)] = date.today()
        sites.note(url, "vers", sites.domain(final_url))
        sites.note(final_url, "ia")  # ce site a eu besoin de Claude
        if sites.domain(url) == sites.domain(final_url):  # même site au départ : ses autres offres attendront demain
            _AI_NEEDED[_domain(url)] = date.today()
        _ai_skip_add(offer_id)
        return {"ok": False, "status": status, "message": reason}
    sites.record(final_url, result, time.time() - t_start)
    sites.note(url, "vers", sites.domain(final_url))
    if sites.domain(url) != sites.domain(final_url):
        sites.note_employer(o_ent, sites.domain(final_url))
    if result == "submitted" and learned:
        recipes.learn(learned)
        log.info("Recette apprise pour %s (%s étapes)", sites.domain(final_url), len(learned))
    if result in ("rejected", "unsupported", "error", "captcha"):
        from . import bugs
        bugs.record("candidature_site", f"{result} — {reason}", site=sites.domain(final_url), offer_id=offer_id,
                    url=final_url)
    now = datetime.now()
    with get_session() as s:
        o = s.get(Offer, offer_id)
        tries = (o.historique or "").count("agent :") + 1
        if status == "submitted":
            o.statut, o.canal, o.date_candidature, o.prochaine_action = "Postulé", "Site recruteur", now, ""
            o.historique += f"\n{now:%d/%m %H:%M} candidature envoyée sur le site du recruteur (preuve : {proof.name})"
            s.add(MailLog(sens="envoye", type="site", offer_id=o.id, objet=o.titre))
        elif status == "expired":
            o.statut, o.prochaine_action = "Ignorée", ""
            o.historique += f"\n{now:%d/%m %H:%M} agent : offre expirée ou retirée"
        elif status == "need_account":
            dom = _domain(final_url)
            _block_domain(dom)
            if dom.endswith("hellowork.com"):
                from .notify import telegram
                telegram("🔑 HelloWork t'a déconnecté : Réglages → « Connexion aux sites d'emploi (fenêtre) », "
                         "connecte-toi en laissant « Rester connecté·e » coché, puis ferme la fenêtre.")
            o.statut = "Action requise" if tries >= 3 else "En file"
            o.prochaine_action = f"Se connecter sur {dom} (bouton « Connexion aux sites d'emploi »)"
            o.historique += f"\n{now:%d/%m %H:%M} agent : need_account — {dom}"
        else:
            # échec ponctuel : on retente plus tard (jusqu'à 3 essais) avant de demander une action manuelle
            if reason == "captcha" or re.search(r"captcha|anti-?robot", reason, re.I):
                reason = "captcha"
                dom = _domain(final_url)
                # HelloWork : on laisse passer 3 h avant d'y revenir (rythme humain) ; autres sites : 24 h
                _block_domain(dom, 3 if dom.endswith("hellowork.com") else 24, why="captcha")
            # le site refuse ou ne gère pas le formulaire : inutile d'insister 3 fois
            o.statut = "Action requise" if (tries >= 3 or (result == "rejected" and tries >= 2)
                                            or reason == SANS_ISSUE) else "En file"
            if result != "error":
                o.score = (o.score or 0) - 20
            o.prochaine_action = f"Postuler à la main ({reason})" if o.statut == "Action requise" else o.prochaine_action
            o.historique += f"\n{now:%d/%m %H:%M} agent : {result} — {reason}"
        o.maj_le = now
        s.add(o)
        s.commit()
    return {"ok": status == "submitted", "status": status, "resultat": result, "message": reason, "preuve": str(proof),
            "domaine": sites.domain(final_url)}


def apply_next() -> dict:
    """Plusieurs candidatures d'affilée pendant 12 minutes au plus. Les pauses imposées par un site (HelloWork :
    une candidature toutes les 4 minutes) sont gérées au choix de l'offre ; entre deux sites différents, une
    courte pause suffit (avant : 20 à 60 s fixes, soit la moitié du temps passé à attendre)."""
    import time
    start, done, last = time.time(), 0, {"ok": False, "message": "rien à envoyer"}
    for _ in range(env_int("SITE_BATCH", 30)):
        res = _apply_one()
        log.info("Agent sites → %s : %s", res.get("status", ""), str(res.get("message", ""))[:150])
        if res.get("status") == "quota":
            continue  # ce formulaire attend Claude (plafond atteint) : on passe tout de suite à l'offre suivante
        if res.get("message", "").startswith(("rien à envoyer", "désactivé", "quota", "limite Claude")):
            return last if done else res
        last = res
        done += 1
        if time.time() - start > 12 * 60:
            break
        time.sleep(random.randint(env_int("SITE_PAUSE_MIN", 4), env_int("SITE_PAUSE_MAX", 10)))
    return last


_tried: dict[int, float] = {}
_last_dom: dict[str, float] = {}


def _interview_domains(s) -> dict[str, int]:
    """Sites (domaines) où une candidature a déjà débouché sur un entretien, un test ou une proposition."""
    rows = s.exec(select(Offer.url_candidature, Offer.url).where(
        col(Offer.statut).in_(["Entretien planifié", "Test", "Proposition", "Accepté"]))).all()
    out: dict[str, int] = {}
    for uc, u in rows:
        d = _domain(uc or u)
        out[d] = out.get(d, 0) + 1
    return out
_last_hw = 0.0


def _apply_one() -> dict:
    from .mailer import in_send_window

    if env("SITE_AUTO", "1") != "1" or not in_send_window():
        return {"ok": False, "message": "désactivé ou hors plage horaire"}
    if sent_today() >= env_int("SITE_MAX_DAY", 30):
        return {"ok": False, "message": "quota sites du jour atteint"}
    blocked = dict(blocked_domains())
    blocked.update({d: "toujours" for d in skipped_domains()})
    with get_session() as s:
        from sqlalchemy.orm import defer
        cands = s.exec(select(Offer).options(*(defer(getattr(Offer, c)) for c in (
                           "description", "lettre", "lettre_courte", "email_corps", "historique", "points_forts", "red_flags")))
                       .where(Offer.statut == "En file", Offer.mode_candidature == "site", Offer.lettre != "")
                       .order_by(Offer.date_publication.desc(), Offer.score.desc()).limit(3000)).all()
        _st_ok = sites.stats()
        def _ok(c):
            d = _domain(c.url_candidature or c.url)
            if any(d == b or d.endswith("." + b) for b in blocked):
                return False
            dest = sites.usual_destination(c.url_candidature or c.url, _st_ok) or \
                sites.employer_destination(c.entreprise, _st_ok)
            return not (dest and (any(dest == b or dest.endswith("." + b) for b in blocked) or sites.hopeless(dest, _st_ok)))
        import time as _t
        recent = {k for k, v in _tried.items() if _t.time() - v < 3 * 3600}
        global _last_hw
        is_hw = lambda c: _domain(c.url_candidature or c.url).endswith("hellowork.com")  # noqa: E731
        hw_ready = _t.time() - _last_hw > 240  # au plus une candidature HelloWork toutes les 4 minutes
        # priorité aux sites qui aboutissent ; ceux qui échouent toujours ne sont retentés qu'une fois par semaine
        w = {}
        def _w(c):
            u = c.url_candidature or c.url
            d = _domain(u)
            if d not in w:
                w[d] = sites.weight(u)
            return w[d]
        _all_st = sites.stats()
        def _refuses(c):  # site qui n'a jamais abouti malgré beaucoup d'essais (refus, formulaire inchangé…)
            e = _all_st.get(_domain(c.url_candidature or c.url)) or {}
            # 8 échecs, ou 4 échecs malgré l'aide de Claude : inutile d'y passer 2 minutes par offre
            return not e.get("ok") and (e.get("ko", 0) >= 8 or (e.get("ko", 0) >= 4 and e.get("ia", 0) >= 3))
        dead = [c for c in cands if (_w(c) <= 0 and _needs_account(c)) or _refuses(c)]
        if dead:  # sites à compte obligatoire : on les sort de la file pour que la personne les voie
            for c in dead[:200]:
                c.statut = "Action requise"
                c.prochaine_action = (f"Postuler à la main : {_domain(c.url_candidature or c.url)} demande un compte"
                                      if _needs_account(c) else
                                      f"Postuler à la main : {_domain(c.url_candidature or c.url)} refuse les candidatures automatiques")
                c.historique = (c.historique or "") + f"\n{datetime.now():%d/%m %H:%M} agent : need_login — compte obligatoire sur ce site"
                s.add(c)
            s.commit()
        # sites que la personne a exclus (APEC, Cadremploi, Indeed…) : ces offres ne partiront jamais toutes seules
        exclus = [d for d in skipped_domains()]
        hors = [c for c in cands if any(_domain(c.url_candidature or c.url) == d or
                                        _domain(c.url_candidature or c.url).endswith("." + d) for d in exclus)]
        for c in hors[:800]:
            c.statut = "Action requise"
            c.prochaine_action = f"À faire toi-même sur {_domain(c.url_candidature or c.url)} (site exclu des envois automatiques)"
            s.add(c)
        if hors:
            s.commit()
            ids_h = {c.id for c in hors[:800]}
            cands = [c for c in cands if c.id not in ids_h]
        skip_ai = _ai_skip_today()
        cands = [c for c in cands if _w(c) > 0 and _AI_NEEDED.get(_domain(c.url_candidature or c.url)) != date.today()
                 and c.id not in skip_ai]
        # Claude indisponible aujourd'hui (plafond, limite d'abonnement, ou pas de Claude) : on n'ouvre même pas
        # les offres des sites qui en ont toujours eu besoin — elles attendent, et on passe à celles qui aboutissent
        from .llm import available as _ai_av, quota_blocked as _qb
        if not _ai_av() or _qb() or not budget_ok("site", env_int("SITE_AI_MAX_DAY", 60)):
            _st, _kn, _memo = sites.stats(), set(recipes.load()), {}
            def _needs(c):
                d = _domain(c.url_candidature or c.url)
                if d not in _memo:
                    _memo[d] = sites.likely_needs_ai(c.url_candidature or c.url, _st, _kn)
                return _memo[d]
            cands = [c for c in cands if not _needs(c)]
        # 1) offres publiées depuis moins de 48 h (les recruteurs répondent surtout aux premiers candidats)
        # 2) sites qui aboutissent  3) sites où des candidatures ont déjà débouché sur un entretien  4) score
        fresh_limit = datetime.now() - timedelta(hours=48)
        bonus = _interview_domains(s)
        def _order(c):
            ts = c.date_publication.timestamp() if c.date_publication else 0
            if c.date_publication and c.date_publication >= fresh_limit:
                return (0, -ts)  # offres récentes : toujours la plus récente d'abord
            return (1, -round(_w(c), 1), -bonus.get(_domain(c.url_candidature or c.url), 0), -(c.score or 0), -ts)
        cands.sort(key=_order)
        # une seule candidature par entreprise sur 30 jours : les doublons sortent de la file en une fois
        from .dedup import already_contacted, is_agency, masked
        deja = {e for e in s.exec(select(Offer.entreprise).where(
            Offer.date_candidature >= datetime.now() - timedelta(days=30), Offer.entreprise != "")).all()}
        doublons = [c for c in cands if c.entreprise and c.entreprise in deja and not masked(c.entreprise)
                    and (not is_agency(c.entreprise) or already_contacted(s, c))]
        for c in doublons:
            c.statut = "Ignorée"
            c.notes = ((c.notes or "") + "\nDéjà candidaté chez cette entreprise il y a moins de 30 jours.").strip()
            s.add(c)
        if doublons:
            s.commit()
            ids = {c.id for c in doublons}
            cands = [c for c in cands if c.id not in ids]
        # ordre unique (le plus récent d'abord) ; HelloWork n'est possible que si son créneau de 4 min est libre
        pref = []
        rest = [c for c in cands if hw_ready or not is_hw(c)]
        gap = env_int("SITE_DOMAIN_GAP", 60)  # politesse : pas deux candidatures sur le même site en moins d'1 min
        def _spaced(c):
            d = _domain(c.url_candidature or c.url)
            return d.endswith("francetravail.fr") or _t.time() - _last_dom.get(d, 0) > gap
        o = next((c for c in pref + rest if _ok(c) and c.id not in recent and _spaced(c)), None)
        prev_hw = _last_hw
        if o:
            _last_dom[_domain(o.url_candidature or o.url)] = _t.time()
        if o and is_hw(o):
            _last_hw = _t.time()
        if o:
            _tried[o.id] = _t.time()
        if o and o.entreprise and already_contacted(s, o):
            o.statut = "Ignorée"
            o.notes = (o.notes + "\nDéjà candidaté chez cette entreprise il y a moins de 30 jours.").strip()
            s.add(o)
            s.commit()
            return {"ok": False, "message": "entreprise déjà contactée récemment"}
    if not o:
        return {"ok": False, "message": "rien à envoyer pour l'instant (voir « Pourquoi ça attend » dans Mes candidatures)"}
    was_hw = is_hw(o)
    r = apply_offer(o.id)
    if was_hw and not str(r.get("domaine", "")).endswith("hellowork.com"):
        _last_hw = prev_hw  # l'offre renvoyait vers un autre site : HelloWork n'a rien reçu, le créneau reste libre
    return r


def requeue_once() -> int:
    """Remet en file les offres « Action requise » bloquées par l'ancien agent (une seule fois)."""
    from .config import save_settings
    if env("SITE_REQUEUE_V2", "") == "1":
        return 0
    n = 0
    with get_session() as s:
        for o in s.exec(select(Offer).where(Offer.statut == "Action requise", Offer.mode_candidature == "site")).all():
            if "captcha" in (o.prochaine_action or "").lower():
                continue
            o.statut, o.prochaine_action = "En file", ("Postuler sur le site du recruteur (lettre prête)" if o.lettre else "")
            o.historique = (o.historique or "").replace("agent :", "ancien agent :")
            s.add(o)
            n += 1
        s.commit()
    save_settings({"SITE_REQUEUE_V2": "1"})
    log.info("Offres remises en file pour le nouvel agent : %s", n)
    return n


LOGIN_PAGES = [
    ("HelloWork", "https://www.hellowork.com/fr-fr/candidat/connexion-inscription.html#connexion"),
    ("Meteojob", "https://www.meteojob.com/"),
]
# Sites proposés dans « Mes comptes » : (clé, nom, domaine, page de connexion, page de création de compte)
SITES = [
    ("hellowork", "HelloWork", "hellowork.com", "https://www.hellowork.com/fr-fr/candidat/connexion-inscription.html#connexion",
     "https://www.hellowork.com/fr-fr/candidat/connexion-inscription.html"),
    ("meteojob", "Meteojob", "meteojob.com", "https://www.meteojob.com/", "https://www.meteojob.com/candidat/signup/informations"),
    ("apec", "APEC (cadres)", "apec.fr", "https://www.apec.fr/candidat.html", "https://www.apec.fr/candidat.html"),
    ("indeed", "Indeed", "indeed.com", "https://secure.indeed.com/auth", "https://secure.indeed.com/auth"),
    ("wttj", "Welcome to the Jungle", "welcometothejungle.com", "https://www.welcometothejungle.com/fr/signin",
     "https://www.welcometothejungle.com/fr/signup"),
    ("cadremploi", "Cadremploi", "cadremploi.fr", "https://www.cadremploi.fr/", "https://www.cadremploi.fr/"),
]


def _edge_path() -> str | None:
    import os
    import shutil
    for c in (shutil.which("msedge"),
              os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
              os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
              os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe")):
        if c and os.path.exists(c):
            return c
    return None


def _in_use(lock) -> bool:
    """Le profil est-il encore ouvert ? (sous Windows, Edge garde « lockfile » ouvert ; un fichier oublié se supprime)"""
    if not lock.exists():
        return False
    try:
        lock.unlink()
        return False
    except OSError:
        return True


def connect_normal_browser(urls: list[str], timeout_s: int = 1800) -> dict | None:
    """Ouvre un Edge NORMAL (non piloté) sur le dossier de session de l'agent, pour que la personne se connecte
    elle-même comme sur n'importe quel navigateur. Les cookies restent ensuite disponibles pour l'agent.
    Renvoie None si Edge est introuvable (on retombe alors sur la fenêtre pilotée)."""
    import subprocess
    import time
    exe = _edge_path()
    if not exe:
        return None
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    lock = PROFILE_DIR / "lockfile"
    from .ft_apply import CONNECTING, _free_profile
    with _lock:  # l'agent ne doit pas ouvrir ce même profil pendant la connexion
        _free_profile(PROFILE_DIR)
        CONNECTING.set()
        proc = subprocess.Popen([exe, f"--user-data-dir={PROFILE_DIR}", "--no-first-run", "--no-default-browser-check",
                                 "--disable-background-mode", "--new-window", *urls])
        start = time.time()
        time.sleep(6)
        # la fenêtre est ouverte tant que le profil est verrouillé (ou que le processus lancé tourne)
        try:
            while time.time() - start < timeout_s and (proc.poll() is None or _in_use(lock)):
                time.sleep(3)
        finally:
            CONNECTING.clear()
    return {"ok": True, "message": "Fenêtre fermée : ta session est enregistrée, JobPilot peut postuler sur ce site."}


_LOGGED_IN = _re.compile(r"d[ée]connexion|se d[ée]connecter|mon espace|mon compte|mes candidatures|mon profil|log ?out|sign ?out", _re.I)


def login_states() -> dict:
    try:
        return json.loads(env("SITES_CONNEXION", "") or "{}")
    except Exception:
        return {}


def verify_logins(keys: list[str]) -> dict:
    """Vérifie, sans fenêtre, que la session est bien ouverte sur chaque site (après « Se connecter »)."""
    from playwright.sync_api import sync_playwright

    from .config import save_settings
    import app.ft_apply as fta
    states = login_states()
    targets = [(k, n, u) for k, n, _d, u, _c in SITES if k in keys]
    if not targets:
        return states
    try:
        with _lock, sync_playwright() as p:
            ctx = fta._launch(p, PROFILE_DIR)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                for key, _n, url in targets:
                    ok = False
                    try:
                        if key == "hellowork":
                            ok = _hw_session_ok(page)
                        else:
                            page.goto(url, wait_until="domcontentloaded", timeout=45000)
                            page.wait_for_timeout(4000)
                            text = page.inner_text("body")[:30000]
                            pwd = page.locator("input[type=password]:visible").count()
                            ok = bool(_LOGGED_IN.search(text)) and not pwd
                    except Exception as e:
                        log.info("Vérification de connexion %s impossible : %s", key, e)
                    states[key] = {"ok": ok, "date": datetime.now().isoformat(timespec="minutes")}
            finally:
                ctx.close()
    finally:
        pass
    save_settings({"SITES_CONNEXION": json.dumps(states)})
    return states


def connect_sites(timeout_s: int = 1800, only: str | None = None) -> dict:
    """Ouvre une fenêtre visible (navigateur de l'agent) avec les pages de connexion des grands sites d'emploi.

    Le candidat se connecte ou crée ses comptes lui-même ; les sessions restent mémorisées pour l'agent.
    La fenêtre se ferme quand il la ferme (ou au bout de 30 minutes)."""
    pages = [(n, u) for key, n, _d, u, _c in SITES if key == only] if only else LOGIN_PAGES
    # 1er choix : un Edge normal, non piloté (certains sites, comme HelloWork, refusent la connexion
    # depuis une fenêtre pilotée : « essayez avec un autre navigateur »)
    res = connect_normal_browser([u for _n, u in (pages or LOGIN_PAGES)], timeout_s)
    if res is not None:
        keys = [only] if only else ["hellowork", "meteojob"]
        try:
            st = verify_logins(keys)
            bad = [k for k in keys if not (st.get(k) or {}).get("ok")]
            if bad:
                res = {"ok": False, "message": "La connexion n'a pas été retrouvée pour : " + ", ".join(bad) +
                       ". Reconnecte-toi en cochant « Rester connecté », puis ferme la fenêtre."}
            else:
                res = {"ok": True, "message": "Connexion vérifiée : JobPilot peut postuler sur ce site."}
        except Exception as e:
            log.info("Vérification des connexions impossible : %s", e)
        if only:
            dom = next((d for key, _n, d, _u, _c in SITES if key == only), "")
            if dom:
                _unblock_domain(dom)
        else:
            for _k, _n, d, _u, _c in SITES:
                _unblock_domain(d)
        return res
    from playwright.sync_api import sync_playwright

    from . import config as _cfg
    import app.ft_apply as fta
    try:
        with _lock, sync_playwright() as p:
            before = _cfg.load_settings().get("FT_HEADLESS")
            _cfg.save_settings({"FT_HEADLESS": "0"})
            try:
                ctx = fta._launch(p, PROFILE_DIR)
            finally:
                _cfg.save_settings({"FT_HEADLESS": before or "1"})
            try:
                first = ctx.pages[0] if ctx.pages else ctx.new_page()
                pages = [(n, u) for key, n, _d, u, _c in SITES if key == only] if only else LOGIN_PAGES
                for k, (_name, url) in enumerate(pages or LOGIN_PAGES):
                    pg = first if k == 0 else ctx.new_page()
                    try:
                        pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                first.bring_to_front()
                waited = 0
                while waited < timeout_s:
                    try:
                        if not ctx.pages:
                            break
                        ctx.pages[0].wait_for_timeout(2000)
                    except Exception:
                        break
                    waited += 2
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
    finally:
        pass
    _cfg.save_settings({"SITE_BLOCKED_DOMAINS": "{}"})
    # les offres mises de côté « se connecter sur … » repartent en file
    with get_session() as s:
        n = 0
        for o in s.exec(select(Offer).where(Offer.statut == "Action requise", Offer.mode_candidature == "site",
                                            Offer.prochaine_action.like("Se connecter sur%"))).all():
            o.statut = "En file"
            s.add(o)
            n += 1
        s.commit()
    return {"ok": True, "message": f"Connexions enregistrées. {n} offres remises en file pour l'agent."}


def queue_explain() -> dict:
    """Pourquoi la file avance lentement : combien d'offres attendent, et pour quelle raison."""
    import time as _t
    from .llm import available as _ai_av, quota_blocked as _qb
    blocked = dict(blocked_domains())
    st = sites.stats()
    kn = set(recipes.load())
    ai_ok = _ai_av() and not _qb() and budget_ok("site", env_int("SITE_AI_MAX_DAY", 60))
    recent = {k for k, v in _tried.items() if _t.time() - v < 3 * 3600}
    cnt = {"pretes": 0, "hellowork": 0, "bloques": 0, "claude": 0, "recentes": 0, "echouent": 0}
    dom_bloques: dict[str, str] = {}
    skip_ai = _ai_skip_today()
    with get_session() as s:
        rows = s.exec(select(Offer.id, Offer.url_candidature, Offer.url, Offer.entreprise).where(
            Offer.statut == "En file", Offer.mode_candidature == "site", Offer.lettre != "")).all()
    w: dict[str, float] = {}
    for oid, uc, u, ent in rows:
        url = uc or u
        d = _domain(url)
        b = next((x for x in blocked if d == x or d.endswith("." + x)), None)
        dest = sites.usual_destination(url, st) or sites.employer_destination(ent, st)
        if b or (dest and dest in blocked):
            cnt["bloques"] += 1
            dom_bloques[b or dest] = blocked.get(b or dest, "")
            continue
        if d not in w:
            w[d] = sites.weight(url)
        if w[d] <= 0 or (dest and sites.hopeless(dest, st)):
            cnt["echouent"] += 1
        elif oid in skip_ai or _AI_NEEDED.get(d) == date.today() or (not ai_ok and sites.likely_needs_ai(url, st, kn)):
            cnt["claude"] += 1
        elif oid in recent:
            cnt["recentes"] += 1
        elif d.endswith("hellowork.com"):
            cnt["hellowork"] += 1
        else:
            cnt["pretes"] += 1
    attente_hw = max(0, int(240 - (_t.time() - _last_hw)))
    lignes = [
        {"n": cnt["pretes"], "texte": "prêtes à partir maintenant (autres sites que HelloWork)"},
        {"n": cnt["hellowork"], "texte": "sur HelloWork : une toutes les 4 minutes (rythme imposé par le site)"
                                       + (f", prochaine dans {attente_hw // 60} min {attente_hw % 60} s" if attente_hw else "")},
        {"n": cnt["claude"], "texte": "attendent l'aide de Claude (épuisée aujourd'hui ou absente) : elles repartent quand elle revient"},
        {"n": cnt["recentes"], "texte": "déjà tentées il y a moins de 3 h : nouvel essai plus tard"},
        {"n": cnt["bloques"], "texte": "sur des sites en pause (captcha ou connexion demandée) : "
                                     + ", ".join(f"{k} jusqu'à {v[11:16]}" for k, v in list(dom_bloques.items())[:4])},
        {"n": cnt["echouent"], "texte": "sur des sites qui échouent presque toujours : retentées une fois par semaine"},
    ]
    return {"total": len(rows), "lignes": [x for x in lignes if x["n"]], "claude_dispo": ai_ok}
