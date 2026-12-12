"""Ce que JobPilot est en train de faire (affiché en haut de l'écran d'accueil)."""
from __future__ import annotations

import threading
from datetime import datetime

_lock = threading.Lock()
_now: dict = {"texte": "", "depuis": None}

LABELS = {
    "pipeline.run_all": "Recherche de nouvelles offres",
    "mailer.send_next": "Envoi des candidatures par e-mail",
    "mailer.check_inbox": "Lecture des réponses des recruteurs",
    "site_apply.apply_next": "Candidatures sur les sites des recruteurs",
    "ft_apply.apply_next": "Candidatures sur France Travail",
    "spontaneous.job": "Recherche d'entreprises pour les candidatures spontanées",
    "mailer.send_followups": "Relances des candidatures sans réponse",
    "main._letters_job": "Rédaction des lettres de motivation",
}


def set(texte: str) -> None:  # noqa: A001
    with _lock:
        _now.update(texte=texte, depuis=datetime.now())


def clear(texte: str | None = None) -> None:
    with _lock:
        if texte is None or _now["texte"].startswith(texte):
            _now.update(texte="", depuis=None)


def get() -> dict:
    with _lock:
        return {"texte": _now["texte"], "depuis": _now["depuis"].isoformat() if _now["depuis"] else None}
