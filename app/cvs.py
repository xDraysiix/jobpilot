"""CV adapté au poste : on peut déposer un CV « paie », un CV « comptabilité » et un CV « alternance » en plus
du CV principal ; JobPilot joint automatiquement le plus adapté à l'intitulé de l'offre."""
from __future__ import annotations

import re
from pathlib import Path

from .config import CV_PATH, DATA_DIR

DIR = DATA_DIR / "cv_variantes"
TYPES = {
    "alternance": ("Alternance / apprentissage", re.compile(r"altern|apprenti|contrat pro|professionnalisation", re.I)),
    "paie": ("Paie / RH", re.compile(r"\bpaie\b|payroll|\bpay\b|gestionnaire rh|administration du personnel|\bsirh\b", re.I)),
    "compta": ("Comptabilité / finance", re.compile(r"compta|comptab|fiscal|audit|tr[ée]sor|recouvrement|"
                                                      r"contr[ôo]le de gestion|financ|accounting", re.I)),
}


def path_for(kind: str) -> Path:
    return DIR / f"{kind}.pdf"


def available() -> dict[str, bool]:
    return {k: path_for(k).exists() for k in TYPES}


def save(kind: str, data: bytes) -> None:
    if kind not in TYPES:
        raise ValueError("type de CV inconnu")
    if not data.startswith(b"%PDF"):
        raise ValueError("le fichier n'est pas un PDF")
    DIR.mkdir(parents=True, exist_ok=True)
    path_for(kind).write_bytes(data)


def remove(kind: str) -> None:
    p = path_for(kind)
    if p.exists():
        p.unlink()


def kind_for(title: str) -> str | None:
    for k, (_label, rx) in TYPES.items():  # ordre : alternance > paie > comptabilité
        if rx.search(title or "") and path_for(k).exists():
            return k
    return None


def cv_for(title: str, default: Path | None = None) -> Path:
    """Le CV à joindre pour cette offre (variante adaptée si elle existe, sinon le CV principal)."""
    k = kind_for(title)
    return path_for(k) if k else (default or CV_PATH)
