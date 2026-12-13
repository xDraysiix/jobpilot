"""Plusieurs CV, chacun avec son domaine écrit à la main (ex. « comptabilité, fiscalité » ou « logistique »).
JobPilot joint automatiquement le CV dont le domaine colle le mieux à l'intitulé de l'offre,
sinon le CV principal (celui importé dans « Mon profil et mon CV »).

Les CV sont rangés dans data/cv_variantes/ ; la liste (nom affiché + domaine) est dans data/cv_variantes/liste.json.
Les anciens CV adaptés (alternance.pdf, paie.pdf, compta.pdf) sont repris automatiquement avec un domaine pré-rempli."""
from __future__ import annotations

import json
import re
import unicodedata
import uuid
from pathlib import Path

from .config import CV_PATH, DATA_DIR

DIR = DATA_DIR / "cv_variantes"
MAX_CV = 20

# Anciens CV adaptés (versions ≤ 100) : repris avec ces domaines pré-remplis, modifiables ensuite.
ANCIENS = {
    "alternance": ("CV alternance", "alternance, apprentissage, apprenti, contrat pro, professionnalisation"),
    "paie": ("CV paie / RH", "paie, payroll, gestionnaire RH, administration du personnel, SIRH"),
    "compta": ("CV comptabilité", "comptabilité, comptable, fiscalité, audit, trésorerie, recouvrement, "
                                  "contrôle de gestion, finance, accounting"),
}


def _liste_path() -> Path:
    return DIR / "liste.json"


def path_for(cv_id: str) -> Path:
    return DIR / f"{cv_id}.pdf"


def _clean_id(cv_id: str) -> str:
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", cv_id or ""):
        raise ValueError("CV inconnu")
    return cv_id


def _lire() -> list[dict]:
    p = _liste_path()
    items: list[dict] = []
    if p.exists():
        try:
            items = [x for x in json.loads(p.read_text(encoding="utf-8")) if isinstance(x, dict) and x.get("id")]
        except Exception:
            items = []
    connus = {x["id"] for x in items}
    ajout = False
    for k, (nom, domaine) in ANCIENS.items():  # reprise des anciens CV adaptés
        if k not in connus and path_for(k).exists():
            items.append({"id": k, "nom": nom, "domaine": domaine})
            ajout = True
    if ajout:
        _ecrire(items)
    return items


def _ecrire(items: list[dict]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = _liste_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_liste_path())


def listing() -> list[dict]:
    """Les CV enregistrés (seulement ceux dont le fichier existe)."""
    return [dict(x, present=True) for x in _lire() if path_for(x["id"]).exists()]


def add(data: bytes, domaine: str, nom: str = "") -> str:
    if not data.startswith(b"%PDF"):
        raise ValueError("le fichier n'est pas un PDF")
    domaine = (domaine or "").strip()
    if not domaine:
        raise ValueError("écris le domaine de ce CV (ex. comptabilité, logistique)")
    items = [x for x in _lire() if path_for(x["id"]).exists()]
    if len(items) >= MAX_CV:
        raise ValueError(f"maximum {MAX_CV} CV")
    cv_id = uuid.uuid4().hex[:10]
    DIR.mkdir(parents=True, exist_ok=True)
    path_for(cv_id).write_bytes(data)
    items.append({"id": cv_id, "nom": (nom or "").strip()[:80] or f"CV {domaine[:40]}", "domaine": domaine[:300]})
    _ecrire(items)
    return cv_id


def update(cv_id: str, domaine: str | None = None, nom: str | None = None, data: bytes | None = None) -> None:
    cv_id = _clean_id(cv_id)
    items = _lire()
    it = next((x for x in items if x["id"] == cv_id), None)
    if it is None:
        raise ValueError("CV inconnu")
    if domaine is not None:
        if not domaine.strip():
            raise ValueError("le domaine ne peut pas être vide")
        it["domaine"] = domaine.strip()[:300]
    if nom is not None and nom.strip():
        it["nom"] = nom.strip()[:80]
    if data is not None:
        if not data.startswith(b"%PDF"):
            raise ValueError("le fichier n'est pas un PDF")
        path_for(cv_id).write_bytes(data)
    _ecrire(items)


def remove(cv_id: str) -> None:
    cv_id = _clean_id(cv_id)
    p = path_for(cv_id)
    if p.exists():
        p.unlink()
    items = _lire()
    _ecrire([x for x in items if x["id"] != cv_id])


# ---------- choix du CV ----------
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _mots_cles(domaine: str) -> list[str]:
    return [m for m in (_norm(x) for x in re.split(r"[,;/\n]+| et | ou ", domaine or "")) if m]


def _racine(mot: str) -> str:
    """« comptabilité » doit trouver « comptable » : on garde le début des mots longs."""
    return mot[:6] if len(mot) >= 8 else mot


def _score(domaine: str, titre: str) -> int:
    t = " " + _norm(titre) + " "
    score = 0
    for kw in _mots_cles(domaine):
        mots = kw.split()
        ok = f" {kw} " in t or all(
            re.search(r"\b" + re.escape(_racine(m)), t) if len(m) >= 4 else f" {m} " in t for m in mots)
        if ok:  # une expression de plusieurs mots est plus précise qu'un mot seul
            score = max(score, len(mots))
    return score


def choose(title: str) -> dict | None:
    """Le CV enregistré qui colle le mieux à l'intitulé, ou None. En cas d'égalité : le premier de la liste."""
    best, best_score = None, 0
    for it in listing():
        sc = _score(it.get("domaine", ""), title)
        if sc > best_score:
            best, best_score = it, sc
    return best


def cv_for(title: str, default: Path | None = None) -> Path:
    """Le CV à joindre pour cette offre (celui du bon domaine s'il existe, sinon le CV principal)."""
    it = choose(title)
    return path_for(it["id"]) if it else (default or CV_PATH)
