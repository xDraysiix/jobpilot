"""« Recettes » apprises : ce que Claude a fait sur un site (quels champs, quelles réponses, quels boutons),
retenu après une candidature réussie, puis refait sans Claude sur les offres suivantes du même site.

On retient les libellés (pas les positions) et seulement des réponses génériques (Oui/Non, choix de liste,
cases) : jamais un nom, un e-mail ou un téléphone, que les règles remplissent déjà à partir du profil.
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
from datetime import datetime

from .config import DATA_DIR

PATH = DATA_DIR / "recettes.json"
_lock = threading.Lock()
_PERSO = re.compile(r"@|\d{6,}|https?://", re.I)


def norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return t[:90]


def _key(f: dict) -> str:
    return norm(f.get("question") or f.get("label") or f.get("placeholder") or f.get("name") or "")


def load() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(data: dict) -> None:
    try:
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(PATH)
    except Exception:
        pass


def from_ai(res: dict, state: dict, domain: str, ident: dict | None = None) -> list[dict]:
    """Traduit une décision de Claude (positions de champs) en étapes réutilisables (libellés)."""
    fields = {f["i"]: f for f in state.get("fields", [])}
    perso = [norm(v) for v in (ident or {}).values() if isinstance(v, str) and len(v) > 2]
    out = []
    for a in res.get("actions", []) or []:
        f = fields.get(a.get("i"))
        act = a.get("action")
        if not f or act not in ("fill", "select", "check", "click"):
            continue
        key = _key(f)
        if not key:
            continue
        val = str(a.get("value", ""))[:200]
        if act == "fill" and (not val or _PERSO.search(val) or any(p and p in norm(val) for p in perso) or len(val) > 120):
            continue  # donnée personnelle ou texte libre : les règles s'en chargent
        if act == "click":
            val = ""
        out.append({"d": domain, "act": act, "key": key, "type": f.get("type", ""), "value": val})
    return out


def learn(steps: list[dict]) -> int:
    """Enregistre les étapes d'une candidature réussie."""
    if not steps:
        return 0
    with _lock:
        data = load()
        for st in steps:
            site = data.setdefault(st["d"], {"fill": {}, "select": {}, "check": [], "click": {}, "appris": ""})
            if st["act"] in ("fill", "select"):
                site[st["act"]][st["key"]] = st["value"]
            elif st["act"] == "check" and st["key"] not in site["check"]:
                site["check"].append(st["key"])
            elif st["act"] == "click":
                site["click"][st["key"]] = site["click"].get(st["key"], 0) + 1
            site["appris"] = datetime.now().isoformat(timespec="seconds")
        _save(data)
    return len(steps)


def known(domain: str) -> bool:
    return domain in load()


def decide(state: dict, domain: str, clicked: set | None = None) -> dict | None:
    """Actions tirées de la recette du site, ou None si le site n'a pas de recette applicable."""
    site = load().get(domain)
    if not site:
        return None
    clicked = clicked if clicked is not None else set()
    actions = []
    for f in state.get("fields", []):
        key = _key(f)
        if not key:
            continue
        if f["tag"] == "select" and key in site["select"] and (f.get("value") or "") != site["select"][key]:
            actions.append({"i": f["i"], "action": "select", "value": site["select"][key]})
        elif f["tag"] in ("input", "textarea") and f.get("type") in ("checkbox", "radio") and not f.get("checked") \
                and key in site["check"]:
            actions.append({"i": f["i"], "action": "check"})
        elif f["tag"] in ("input", "textarea") and f.get("type") not in ("checkbox", "radio", "file", "submit", "button") \
                and not f.get("value") and key in site["fill"]:
            actions.append({"i": f["i"], "action": "fill", "value": site["fill"][key]})
    # d'abord les réponses ; le bouton seulement au tour suivant (les règles complètent alors nom, CV…)
    clicks = [] if actions else sorted(((n, k) for k, n in site["click"].items()), reverse=True)
    for _n, k in clicks:
        f = next((f for f in state.get("fields", []) if _key(f) == k and (f["tag"] not in ("input", "textarea", "select")
                                                                            or f.get("type") in ("submit", "button"))), None)
        if f and (k, state.get("url")) not in clicked:
            clicked.add((k, state.get("url")))
            actions.append({"i": f["i"], "action": "click"})
            break
    if not actions:
        return None
    return {"status": "continue", "raison": "recette apprise sur ce site", "actions": actions}


def summary() -> list[dict]:
    return [{"site": d, "champs": len(s["fill"]) + len(s["select"]) + len(s["check"]), "boutons": len(s["click"]),
             "appris": s.get("appris", "")} for d, s in sorted(load().items())]
