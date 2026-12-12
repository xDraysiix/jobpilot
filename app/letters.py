"""Génération des lettres de motivation (texte + PDF) et du message d'accompagnement."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from .config import LETTERS_DIR, env
from .llm import ask_json

LETTER_SYSTEM = """Tu rédiges des candidatures en français pour un candidat (métier : voir le profil et l'offre).

RÈGLES ABSOLUES
- N'invente rien : uniquement des faits présents dans le profil ci-dessous (postes, entreprises,
  missions, logiciels, diplômes). Si l'offre demande une compétence absente du profil, n'en parle pas.
- Écris comme le candidat qui rédige lui-même sa lettre : phrases simples et concrètes, vocabulaire
  du métier visé par l'offre, aucune envolée.
- INTERDIT : tirets longs (— ou –) : utilise des virgules, des points ou « - » ; formules typiques
  des IA (« je me permets », « fort de », « passionné », « dynamique », « rigoureux et motivé »,
  « véritable atout », « relever de nouveaux défis », « en adéquation parfaite », « valeur ajoutée »,
  « n'hésitez pas ») ; listes à puces ; emojis ; points d'exclamation.
- Varie la structure d'une lettre à l'autre : ordre des arguments, longueur des paragraphes
  (2 à 4 paragraphes), première phrase différente à chaque fois (ne commence pas toujours par
  « Votre offre »). Cite un détail précis de l'annonce ou de l'entreprise quand il existe.
- Lettre : 170 à 260 mots, qui parle du poste, relie 2 ou 3 exigences de l'annonce à des faits
  réels du parcours, puis indique la disponibilité immédiate et propose un entretien. Ne recopie pas
  l'en-tête ni la formule d'appel : commence directement par le texte et termine par une formule de
  politesse simple.
- E-mail d'accompagnement : 50 à 90 mots, naturel, mentionne le CV et la lettre en pièces jointes.
- Objet : « Candidature - <intitulé exact> - <Prénom Nom> » (ou « Candidature spontanée - ... »).
{style}

PROFIL DU CANDIDAT
{profil}

Réponds UNIQUEMENT avec un objet JSON valide :
{{"objet": "...", "email": "...", "lettre": "...", "court": "..."}}
« court » = la même candidature condensée pour un champ de formulaire limité : 700 à 1 300 caractères
(espaces compris), commençant par « Madame, Monsieur, » et finissant par la formule de politesse et le nom."""


def _profile_for_letter(profile: dict) -> str:
    compact = {k: v for k, v in profile.items() if k not in ("cv_texte", "reponses_types")}
    if not compact.get("experiences"):
        compact["cv_texte"] = profile.get("cv_texte", "")[:6000]
    compact["disponibilite"] = profile.get("reponses_types", {}).get("disponibilite", "Immédiate")
    return json.dumps(compact, ensure_ascii=False)


def _style_block(profile: dict) -> str:
    sample = (profile.get("exemple_ecriture") or "").strip()
    if not sample:
        return ""
    return ("- Imite le style d'écriture du candidat (longueur des phrases, tournures, niveau de langue) "
            "d'après cet exemple écrit par lui, sans en recopier le contenu :\n<<<\n" + sample[:3000] + "\n>>>")


def _clean(text: str) -> str:
    """Retire les marques typographiques qui trahissent un texte généré."""
    text = text.replace(" — ", ", ").replace(" – ", " - ").replace("—", "-").replace("–", "-")
    return text.replace("\u202f", " ").strip()


def generate(offer, profile: dict) -> dict:
    payload = {
        "intitule": offer.titre,
        "entreprise": offer.entreprise or "(non communiquée)",
        "lieu": offer.lieu,
        "contrat": offer.contrat,
        "points_forts_identifies": json.loads(offer.points_forts or "[]"),
        "description": (offer.description or "")[:5000],
    }
    res = ask_json(
        LETTER_SYSTEM.format(profil=_profile_for_letter(profile), style=_style_block(profile)),
        "OFFRE :\n" + json.dumps(payload, ensure_ascii=False),
        model=env("LETTER_MODEL"),
        max_tokens=1500,
    )
    res["court"] = _clean(res.get("court") or "")[:1450]
    for k in ("objet", "email", "lettre"):
        res[k] = _clean(res.get(k) or "")
        if not res.get(k):
            raise ValueError(f"Lettre incomplète (champ {k} manquant)")
    problems = check(res["lettre"], offer)
    if problems:
        raise ValueError("Contrôle qualité : " + " ; ".join(problems))
    return res


def check(lettre: str, offer) -> list[str]:
    """Contrôles automatiques avant envoi."""
    problems = []
    words = len(lettre.split())
    if words < 110 or words > 380:
        problems.append(f"longueur anormale ({words} mots)")
    if re.search(r"\[[^\]]{2,40}\]|<[^>]{2,40}>|XXX", lettre):
        problems.append("champ à compléter laissé dans le texte")
    bad = [w for w in ("je me permets", "fort de", "passionné", "véritable atout", "relever de nouveaux défis",
                       "valeur ajoutée", "n'hésitez pas") if w in lettre.lower()]
    if bad:
        problems.append("formules à éviter : " + ", ".join(bad))
    return problems


# ---------- PDF ----------
def build_pdf(offer, profile: dict, lettre: str, objet: str) -> Path:
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    ident = profile.get("identite", {}) or {}
    nom = f"{ident.get('prenom', '')} {ident.get('nom', '')}".strip()
    path = LETTERS_DIR / f"lettre_{offer.id}.pdf"
    base = ParagraphStyle("b", fontName="Helvetica", fontSize=11, leading=15.5)
    just = ParagraphStyle("j", parent=base, alignment=TA_JUSTIFY, spaceAfter=9)
    bold = ParagraphStyle("bo", parent=base, fontName="Helvetica-Bold")
    right = ParagraphStyle("r", parent=base, alignment=2)
    esc = lambda t: (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    story = [Paragraph(esc(nom), bold)]
    for line in (ident.get("ville"), ident.get("telephone"), ident.get("email")):
        if line:
            story.append(Paragraph(esc(line), base))
    story += [Spacer(1, 0.8 * cm)]
    if offer.entreprise:
        story.append(Paragraph(esc(offer.entreprise), right))
    if offer.lieu:
        story.append(Paragraph(esc(offer.lieu), right))
    mois = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
            "septembre", "octobre", "novembre", "décembre"]
    d = datetime.now()
    story += [Spacer(1, 0.4 * cm), Paragraph(f"Le {d.day} {mois[d.month - 1]} {d.year}", right),
              Spacer(1, 0.8 * cm), Paragraph(f"<b>Objet :</b> {esc(objet.replace('Candidature - ', 'Candidature au poste de ').split(' - ')[0])}", base),
              Spacer(1, 0.6 * cm), Paragraph("Madame, Monsieur,", just)]
    for para in [p.strip() for p in lettre.split("\n") if p.strip()]:
        story.append(Paragraph(esc(para), just))
    story += [Spacer(1, 0.5 * cm), Paragraph(esc(nom), right)]
    def _meta(canvas, doc):
        canvas.setCreator(nom)
        canvas.setProducer("")
        canvas.setAuthor(nom)
        canvas.setTitle(f"Lettre de motivation {nom}".strip())

    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=2.3 * cm, rightMargin=2.3 * cm,
                      topMargin=2 * cm, bottomMargin=2 * cm).build(story, onFirstPage=_meta, onLaterPages=_meta)
    return path


# ---------- Lettre sans Claude (à partir des seuls faits du profil / CV) ----------
_OPENINGS = [
    "Je vous adresse ma candidature au poste {de}{poste}{chez}.",
    "Votre annonce pour le poste {de}{poste}{chez} a retenu toute mon attention.",
    "Je souhaite rejoindre {ent_or} au poste {de}{poste}.",
    "Le poste {de}{poste}{chez} correspond à l'expérience que j'ai construite jusqu'ici.",
]
_CLOSE = [
    "Je suis disponible {dispo} et je serais heureux d'échanger avec vous lors d'un entretien.",
    "Disponible {dispo}, je reste à votre disposition pour un entretien quand cela vous convient.",
    "Je peux commencer {dispo}. Un entretien me permettrait de vous en dire plus sur mon parcours.",
]
_STOP = set("de la le les des du un une et en au aux pour par sur avec dans à a l d h f".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-zàâçéèêëîïôûùüÿœ]{3,}", (text or "").lower()) if w not in _STOP}


def _short_company(name: str) -> str:
    return re.split(r"\s+[\(\-–]\s*|\s*\(", name or "")[0].strip()


def _lc(text: str) -> str:
    text = (text or "").strip().rstrip(".")
    return text[:1].lower() + text[1:] if text[:2] != text[:2].upper() else text


def template(offer, profile: dict) -> dict:
    """Candidature correcte et sincère, sans appel à Claude, construite uniquement à partir du profil."""
    import random
    ident = profile.get("identite") or {}
    rep = profile.get("reponses_types") or {}
    nom = f"{ident.get('prenom', '')} {ident.get('nom', '')}".strip() or "Le candidat"
    rnd = random.Random(f"{offer.id}-{offer.titre}")
    poste = re.sub(r"\s*[\(\[]?\b[HF]\s*/\s*[HF]\b[\)\]]?", "", (offer.titre or "ce poste"), flags=re.I)
    poste = re.sub(r"\s+", " ", poste).strip(" -.,") or "ce poste"
    if poste.isupper():
        poste = poste.capitalize()
    poste_l = poste[0].lower() + poste[1:]
    de = "d'" if poste_l[:1].lower() in "aeéèêiîoôuyh" else "de "
    ent = (offer.entreprise or "").strip()
    chez = f" chez {ent}" if ent else ""
    blob = _words(f"{offer.titre or ''} {getattr(offer, 'description', '') or ''}")

    exps = [e for e in (profile.get("experiences") or []) if isinstance(e, dict) and e.get("poste")][:3]
    paras = [rnd.choice(_OPENINGS).format(de=de, poste=poste_l, chez=chez, ent_or=ent or "votre équipe")]
    if exps:
        e0 = exps[0]
        p = f"J'ai occupé le poste de {_lc(e0['poste'])}"
        if e0.get("entreprise"):
            p += f" chez {_short_company(e0['entreprise'])}"
        paras[0] += " " + p + "."
        # missions les plus proches de l'offre, toutes expériences confondues
        # missions les plus proches de l'offre, sans répéter ce qui a déjà été dit
        missions = [(len(_words(m) & blob), i, m.strip(" .")) for i, e in enumerate(exps) for m in (e.get("missions") or []) if m]
        missions.sort(key=lambda x: (-x[0], x[1]))
        best, said = [], set()
        for _, _, m in missions:
            w = _words(m)
            if w and len(w & said) / len(w) > 0.34:
                continue
            best.append(m)
            said |= w
            if len(best) == 3:
                break
        if best:
            intro = "J'y ai notamment pris en charge" if len(exps) == 1 else "Dans mes différents postes, j'ai notamment pris en charge"
            paras.append(intro + " : " + " ; ".join(_lc(m) for m in best) + ".")
        others = [e for e in exps[1:] if e.get("entreprise")]
        if others:
            paras.append("Auparavant, j'ai été " + " puis ".join(
                f"{_lc(e['poste'])} chez {_short_company(e['entreprise'])}" for e in reversed(others)) + ".")
    elif profile.get("resume"):
        paras.append(profile["resume"].strip())

    forms = [f for f in (profile.get("formations") or []) if isinstance(f, dict) and f.get("diplome")][:2]
    logi = [l for l in (profile.get("logiciels") or []) if isinstance(l, str)][:6]
    bits = []
    if forms:
        bits.append("côté formation : " + " et ".join(
            f"{f['diplome']}" + (f" ({f['annee']})" if f.get("annee") else "") for f in forms))
    if logi:
        bits.append("outils maîtrisés : " + (", ".join(logi[:-1]) + " et " + logi[-1] if len(logi) > 1 else logi[0]))
    if bits:
        txt = " ; ".join(bits)
        paras.append(txt[0].upper() + txt[1:] + ".")
    contrat = f"{getattr(offer, 'contrat', '') or ''} {offer.titre or ''}".lower()
    if "alternance" in contrat or "apprenti" in contrat:
        paras.append("Je souhaite poursuivre ma formation en alternance, en travaillant sur des dossiers concrets au sein de votre équipe.")
    elif "freelance" in contrat or "mission" in contrat:
        paras.append("Je peux intervenir en mission, à distance ou sur site, et m'adapter rapidement à vos outils.")
    dispo = (rep.get("disponibilite") or "immédiatement").strip()
    dispo = "immédiatement" if dispo.lower() in ("immédiate", "immediate", "immédiatement", "") else dispo
    paras.append(rnd.choice(_CLOSE).format(dispo=dispo) + "\n\nBien cordialement,\n" + nom)

    lettre = _clean("\n\n".join(paras))
    court = _clean("Madame, Monsieur,\n\n" + "\n\n".join(paras))
    if len(court) > 1450:
        court = _clean("Madame, Monsieur,\n\n" + "\n\n".join(paras[:2] + [paras[-1]]))[:1450]
    spont = getattr(offer, "source", "") == "spontanee"
    objet = f"{'Candidature spontanée' if spont else 'Candidature'} - {poste} - {nom}"
    email = _clean(f"Bonjour,\n\nJe vous adresse ma candidature pour le poste {de}{poste_l}{chez}. "
                   f"Vous trouverez en pièces jointes mon CV et ma lettre de motivation. Je suis disponible "
                   f"{dispo} et joignable au {ident.get('telephone', '')} pour en parler.\n\nBien cordialement,\n{nom}")
    return {"objet": objet, "email": email, "lettre": lettre, "court": court}
