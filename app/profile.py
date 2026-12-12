"""Import du CV et profil structuré."""
from __future__ import annotations

import io
import json
import re

from pypdf import PdfReader

from .config import CV_PATH, PROFILE_PATH, env
from .llm import ask_json

PROFILE_SYSTEM = """Tu extrais un profil professionnel structuré à partir d'un CV.
Réponds UNIQUEMENT avec un objet JSON valide, sans texte autour, au format :
{
  "identite": {"prenom": "", "nom": "", "email": "", "telephone": "", "ville": ""},
  "titre": "",
  "resume": "",
  "experiences": [{"poste": "", "entreprise": "", "debut": "", "fin": "", "missions": [""]}],
  "formations": [{"diplome": "", "etablissement": "", "annee": ""}],
  "competences": [""],
  "logiciels": [""],
  "langues": [{"langue": "", "niveau": ""}],
  "annees_experience_par_domaine": {"comptabilite_generale": 0, "paie": 0, "fiscalite": 0, "cloture": 0}
}
N'invente rien : laisse vide ce qui n'est pas dans le CV."""

# Questions classiques des formulaires — à compléter par l'utilisateur dans le tableau de bord
DEFAULT_ANSWERS = {
    "fourchette_salariale": "",
    "tjm": "",
    "disponibilite": "Immédiate",
    "preavis": "Aucun",
    "mobilite": "Île-de-France ; télétravail complet partout en France",
    "permis_b": "",
    "vehicule": "",
    "teletravail": "Hybride ou télétravail complet",
    "droit_travail_france": "",
    "situation_alternance": "",
    "handicap_rqth": "Je préfère ne pas répondre",
    "comment_connu": "Site d'offres d'emploi",
}


def pdf_to_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages).strip()


LOGICIELS = ["Sage", "Cegid", "EBP", "Pennylane", "Quadra", "Excel", "Word", "PowerPoint", "SAP", "Oracle", "Silae",
             "ADP", "Dynamics", "Odoo", "Tiime", "Inqom", "QuickBooks", "Agiris", "ACD", "Coala", "Isacompta",
             "Salesforce", "Photoshop", "Python", "SQL", "Power BI", "Teams", "Outlook"]
_SECTIONS = {
    "experiences": r"exp[ée]riences?(\s+professionnelles?)?|parcours professionnel|emplois?",
    "formations": r"(dipl[ôo]mes?\s+et\s+)?formations?(\s+et\s+dipl[ôo]mes?)?|dipl[ôo]mes?|[ée]tudes|scolarit[ée]",
    "competences": r"comp[ée]tences|savoir[- ]faire|qualit[ée]s",
    "langues": r"langues?",
    "autres": r"centres? d'int[ée]r[êe]t|loisirs|int[ée]r[êe]ts|informations?|logiciels|outils",
}
_DATE = re.compile(r"((?:0?[1-9]|1[0-2])[/.-](?:19|20)\d{2}|(?:janv|f[ée]vr|mars|avr|mai|juin|juil|ao[ûu]t|sept|oct|nov|d[ée]c)\w*\.?\s+(?:19|20)\d{2}|(?:19|20)\d{2})", re.I)


_DIPLOME = re.compile(r"\b(licence|bts|dut|but|bac(calaur[ée]at)?|master|mba|cap|bep|dcg|dscg|dec|deug|doctorat|bachelor|"
                     r"dipl[ôo]me|titre (pro|professionnel)|certificat|certification|formation|ing[ée]nieur|l[123]|m[12])\b", re.I)
_ECOLE = re.compile(r"\b(universit[ée]|iut|lyc[ée]e|[ée]cole|greta|institut|cnam|campus|cfa|afpa|coll[eè]ge|business school|"
                    r"facult[ée]|acad[ée]mie|centre|iae|esc|kedge|neoma|skema)\b", re.I)


def _formations(items: list[str]) -> list[dict]:
    """Associe chaque diplôme à son école et à son année, quel que soit l'ordre des lignes du CV."""
    rows = []
    for l in items:
        years = re.findall(r"\b(?:19|20)\d{2}\b", l)
        txt = re.sub(r"\b(?:19|20)\d{2}\b|\b(janvier|janv|f[ée]vrier|f[ée]vr|mars|avril|avr|mai|juin|juillet|juil|ao[uû]t|"
                     r"septembre|sept|octobre|oct|novembre|nov|d[ée]cembre|d[ée]c)\.?(?=\s|$|\d)", "", l, flags=re.I)
        txt = re.sub(r"\(\s*\)", "", txt).strip(" -–—|,:")
        if txt.count("(") > txt.count(")"):
            txt += ")"
        kind = "dip" if _DIPLOME.search(txt) and not _ECOLE.search(txt.split(",")[0]) else ("ecole" if _ECOLE.search(txt) else "")
        rows.append({"txt": txt, "year": years[-1] if years else "", "kind": kind})
    out = []
    for k, r in enumerate(rows):
        if r["kind"] != "dip" or not r["txt"]:
            continue
        near = [rows[j] for j in (k + 1, k - 1) if 0 <= j < len(rows) and rows[j]["kind"] == "ecole"]
        ecole = near[0] if near else None
        if ecole and any(o["etablissement"] == ecole["txt"] for o in out) and len(near) > 1:
            ecole = near[1]
        year = r["year"] or (ecole["year"] if ecole else "") or next((rows[j]["year"] for j in (k + 1, k - 1)
                                                                      if 0 <= j < len(rows) and rows[j]["year"]), "")
        out.append({"diplome": r["txt"], "etablissement": ecole["txt"] if ecole else "", "annee": year})
    return out[:5]


_NOT_NAME = re.compile(r"exp[ée]rience|profil|comp[ée]tence|formation|dipl[ôo]me|curriculum|\bcv\b|contact|"
                       r"t[ée]l[ée]phone|adresse|langue|logiciel|objectif|r[ée]sum[ée]|centres? d.int|loisirs|permis|"
                       r"comptab|assistant|gestionnaire|responsable|charg[ée]|manager|ing[ée]nieur|technicien|"
                       r"recherche|poste|cdi|cdd|alternance|stage|disponible|né[e]? le|ans\b|rue|avenue", re.I)


def _guess_name(lines: list[str], email: str = "") -> tuple[str, str]:
    """Prénom et nom en tête de CV (jamais un intitulé de rubrique comme « Expérience professionnelle »)."""
    def ok(l):
        w = l.replace(",", " ").split()
        return 2 <= len(w) <= 4 and not any(c.isdigit() for c in l) and "@" not in l and "/" not in l \
            and not _NOT_NAME.search(l) and all(re.fullmatch(r"[A-Za-zÀ-ÿ'’-]+", x) for x in w)
    local = re.split(r"[._\-+0-9]+", email.split("@")[0].lower()) if email else []
    toks = [t for t in local if len(t) >= 3]
    head = lines[:15]
    cand = next((l for l in head if ok(l) and toks and any(t in l.lower() for t in toks)), "") or \
        next((l for l in head[:8] if ok(l)), "")
    w = cand.replace(",", " ").split()
    if len(w) < 2:
        return "", ""
    caps = [x for x in w if len(x) > 1 and x.isupper()]
    if caps and len(caps) < len(w):  # « Vasile GRIGUTA » ou « GRIGUTA Vasile » : le mot en capitales est le nom
        nom = " ".join(caps)
        prenom = " ".join(x for x in w if x not in caps)
        return prenom.title(), nom.title()
    return w[0].title(), " ".join(w[1:]).title()


def parse_cv_text(text: str) -> dict:
    """Lecture du CV sans IA : coordonnées, expériences, formations, logiciels (à vérifier dans l'assistant)."""
    raw = [l.strip(" •·-–—*\t") for l in text.splitlines()]
    lines = []
    for l in raw:  # recolle les lignes coupées en plein milieu d'une phrase
        if l and lines and lines[-1][-1:] not in ".:;!?" and l[:1].islower():
            lines[-1] += " " + l
        elif l:
            lines.append(l)
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
    phone = re.search(r"(?:\+33\s?|0)[1-9](?:[\s.-]?\d{2}){4}", text)
    cp = re.search(r"\b(\d{5})\s+([A-ZÉÈa-zéèêëàâîïôûç' -]{2,40})", text)
    prenom, nom = _guess_name(lines, email.group(0) if email else "")
    section, buckets = None, {k: [] for k in _SECTIONS}
    for l in lines:
        hdr = next((k for k, rx in _SECTIONS.items() if re.fullmatch(rf"\s*({rx})\s*:?\s*", l, re.I)), None)
        if hdr:
            section = hdr
            continue
        if section:
            buckets[section].append(l)

    def blocks(items):
        out, cur = [], None
        for l in items:
            if _DATE.search(l) and len(l) < 140:
                cur = {"titre": _DATE.sub("", l).strip(" -–—|,:()"), "dates": _DATE.findall(l), "lignes": []}
                out.append(cur)
            elif cur is not None:
                if not cur["titre"]:
                    cur["titre"] = l
                else:
                    cur["lignes"].append(l)
            else:
                cur = {"titre": l, "dates": [], "lignes": []}
                out.append(cur)
        return out

    exps = []
    for b in blocks(buckets["experiences"])[:6]:
        t = re.split(r"\s+[-–—|@]\s+|\s+chez\s+|,\s+", b["titre"], maxsplit=1)
        poste, entreprise = (t[0], t[1]) if len(t) > 1 else (b["titre"], b["lignes"].pop(0) if b["lignes"] else "")
        poste, entreprise = poste.strip(), entreprise.strip()
        poste = poste.capitalize() if poste.isupper() else poste
        entreprise = entreprise.title() if entreprise.isupper() else entreprise
        exps.append({"poste": poste, "entreprise": entreprise,
                     "debut": b["dates"][0] if b["dates"] else "", "fin": b["dates"][1] if len(b["dates"]) > 1 else "",
                     "missions": [m for m in b["lignes"] if len(m) > 12][:6]})
    forms = _formations(buckets["formations"])
    logiciels = [l for l in LOGICIELS if re.search(rf"\b{re.escape(l)}\b", text, re.I)]
    return {
        "identite": {"prenom": prenom, "nom": nom, "email": email.group(0) if email else "",
                     "telephone": phone.group(0) if phone else "",
                     "ville": f"{cp.group(1)} {cp.group(2).strip()}" if cp else ""},
        "titre": exps[0]["poste"] if exps else "",
        "resume": "",
        "experiences": exps,
        "formations": forms,
        "competences": [c for c in buckets["competences"] if len(c) < 80][:15],
        "logiciels": logiciels,
        "langues": [{"langue": l, "niveau": ""} for l in buckets["langues"][:4]],
    }


def import_cv(pdf_bytes: bytes) -> dict:
    from .llm import available
    text = pdf_to_text(pdf_bytes)
    if len(text) < 100:
        raise ValueError("Impossible de lire le texte du CV (PDF scanné ?). Exporte-le depuis Word en PDF.")
    profile = None
    if available():
        try:
            profile = ask_json(PROFILE_SYSTEM, f"CV :\n\n{text}", model=env("PROFILE_MODEL", "claude-sonnet-5-5"),
                               max_tokens=4000)
        except Exception:
            profile = None  # limite atteinte, etc. : lecture sans IA
    if not profile:
        profile = parse_cv_text(text)
    existing = load_profile()
    CV_PATH.write_bytes(pdf_bytes)  # joint aux candidatures
    profile["cv_texte"] = text
    profile["reponses_types"] = existing.get("reponses_types", DEFAULT_ANSWERS.copy())
    save_profile(profile)
    return profile


def load_profile() -> dict:
    if PROFILE_PATH.exists():
        return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    return {"reponses_types": DEFAULT_ANSWERS.copy()}


def save_profile(profile: dict) -> None:
    PROFILE_PATH.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")


def profile_summary(profile: dict) -> str:
    """Version compacte du profil envoyée au scoring (sans le texte brut du CV)."""
    compact = {k: v for k, v in profile.items() if k not in ("cv_texte", "reponses_types")}
    if not compact:
        compact = {"cv_texte": profile.get("cv_texte", "")[:6000]}
    return json.dumps(compact, ensure_ascii=False)
