"""Liste des problèmes rencontrés (candidature impossible, plantage d'une tâche, source d'offres en panne…).

Chaque problème est regroupé par « signature » (même type + même site + même message) avec un compteur, pour
pouvoir corriger les bugs ensuite : la liste s'affiche dans Paramètres → Problèmes et s'exporte en un fichier texte.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime

from .config import DATA_DIR

PATH = DATA_DIR / "problemes.json"
MAX = 400
_lock = threading.Lock()

TYPES = {
    "candidature_site": "Candidature sur un site impossible",
    "candidature_ft": "Candidature France Travail impossible",
    "envoi_email": "Envoi d'e-mail impossible",
    "lecture_emails": "Lecture des réponses impossible",
    "collecte": "Recherche d'offres en panne",
    "tache": "Plantage d'une tâche automatique",
    "lettre": "Lettre de motivation impossible",
    "sante": "Contrôle de nuit : anomalie",
}


def _load() -> list[dict]:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[-MAX:], ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(PATH)
    except Exception:
        pass


def record(kind: str, message: str, site: str = "", offer_id: int | None = None, url: str = "", details: str = "") -> None:
    """Ajoute (ou incrémente) un problème. Ne lève jamais d'exception."""
    try:
        message = (message or "").strip()[:400]
        sig_msg = re.sub(r"\d+", "#", message.lower())[:120]
        sig = f"{kind}|{site}|{sig_msg}"
        now = datetime.now().isoformat(timespec="seconds")
        with _lock:
            items = _load()
            for it in items:
                if it.get("sig") == sig and not it.get("resolu"):
                    it["nb"] = it.get("nb", 1) + 1
                    it["dernier"] = now
                    if offer_id:
                        it["offres"] = (it.get("offres", []) + [offer_id])[-10:]
                    if url:
                        it["url"] = url[:300]
                    if details:
                        it["details"] = details[:1500]
                    items.remove(it)
                    items.append(it)
                    break
            else:
                items.append({"sig": sig, "type": kind, "titre": TYPES.get(kind, kind), "site": site, "message": message,
                              "nb": 1, "premier": now, "dernier": now, "offres": [offer_id] if offer_id else [],
                              "url": url[:300], "details": details[:1500]})
            _save(items)
    except Exception:
        pass


def listing() -> list[dict]:
    items = _load()
    items.sort(key=lambda x: x.get("dernier", ""), reverse=True)
    return items


def clear() -> None:
    with _lock:
        _save([])


_CORRIGES = [  # anomalies corrigées dans les versions 82 à 98 : retirées une fois de la liste
    r"database is locked", r"autoflush", r"lettre-motivation", r"aucune offre lue",
    r"meteojob", r"year 0 is out of range", r"formulaire non reconnu \(JobPilot fonctionne sans IA\)",
]


def purge_fixed_once() -> int:
    from .config import env, save_settings
    if env("PB_PURGE_V99", "") == "1":
        return 0
    with _lock:
        items = _load()
        keep = [it for it in items if not any(re.search(p, (it.get("message", "") + " " + it.get("details", "")), re.I)
                                                for p in _CORRIGES)]
        _save(keep)
    save_settings({"PB_PURGE_V99": "1"})
    return len(items) - len(keep)


def report() -> str:
    """Texte à transmettre pour corriger les bugs."""
    from .version import VERSION
    lines = [f"JobPilot v{VERSION} — rapport de problèmes du {datetime.now():%d/%m/%Y %H:%M}", ""]
    for it in listing():
        lines.append(f"[{it.get('nb', 1)}×] {it.get('titre')} — {it.get('site') or '-'}")
        lines.append(f"    message : {it.get('message')}")
        lines.append(f"    du {it.get('premier')} au {it.get('dernier')}" + (f" — offres {it.get('offres')}" if it.get("offres") else ""))
        if it.get("url"):
            lines.append(f"    page : {it['url']}")
        if it.get("details"):
            lines.append("    détails : " + it["details"].replace("\n", "\n              "))
        lines.append("")
    if len(lines) == 2:
        lines.append("Aucun problème enregistré.")
    return "\n".join(lines)
