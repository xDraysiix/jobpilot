"""Suivre et piloter JobPilot depuis son téléphone, où qu'on soit, avec un bot Telegram.

Mise en route : créer un bot avec @BotFather (Telegram), coller son « token » dans Réglages, puis envoyer
/start au bot depuis son téléphone : JobPilot reconnaît ce téléphone et ne répond qu'à lui.
Commandes : /etat, /aujourdhui, /entretiens, /pause, /reprendre, /aide.
"""
from __future__ import annotations

import logging

import httpx

from .config import env, save_settings

log = logging.getLogger(__name__)
AIDE = ("Commandes JobPilot :\n/etat — ce que fait JobPilot et les chiffres du jour\n/aujourdhui — les dernières candidatures\n"
        "/entretiens — les entretiens proposés\n/pause — arrêter les candidatures\n/reprendre — relancer")


def _api(method: str, **data):
    token = env("TELEGRAM_BOT_TOKEN")
    r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=20)
    return r.json()


def _send(chat: str, text: str) -> None:
    _api("sendMessage", chat_id=chat, text=text[:4000], disable_web_page_preview="true")


def _etat() -> str:
    from .main import home
    h = home()
    lignes = [{"travail": "🟢 JobPilot travaille", "attente": "🔵 JobPilot est actif", "pause": "🟠 JobPilot est en pause"}
              .get(h["etat"], "JobPilot"), h["texte"], "",
              f"Aujourd'hui : {h['aujourdhui']} candidature(s)" +
              (" (" + ", ".join(f"{v} {k}" for k, v in h["canaux"].items()) + ")" if h["canaux"] else ""),
              f"7 derniers jours : {sum(x['n'] for x in h['par_jour'])}",
              f"Au total : {h['total']} · réponses : {h['reponses']}",
              f"En attente : {h['en_file']} · à faire à la main : {h['a_la_main']}"]
    if h["a_faire"]:
        lignes += ["", "À faire de ton côté :"] + [f"• {t['texte']}" for t in h["a_faire"]]
    return "\n".join(lignes)


def _aujourdhui() -> str:
    from .main import home
    fil = [e for e in home()["fil"] if e["type"] == "envoi"][:15]
    if not fil:
        return "Aucune candidature envoyée pour l'instant aujourd'hui."
    return "Dernières candidatures :\n" + "\n".join(f"• {e['date'][11:16]} {e['detail']}" for e in fil)


def _entretiens() -> str:
    from .main import entretiens
    rows = entretiens()[:8]
    if not rows:
        return "Aucun entretien pour le moment."
    return "Entretiens :\n" + "\n".join(
        f"• {r.get('quand') or 'date à confirmer'} — {r.get('entreprise') or ''} {r.get('poste') or ''}"
        + (f"\n  {r['lien']}" if r.get("lien") else "") for r in rows)


def poll() -> None:
    """Tâche planifiée (toutes les minutes) : lit les messages reçus par le bot et y répond."""
    if not env("TELEGRAM_BOT_TOKEN"):
        return
    try:
        res = _api("getUpdates", offset=int(env("TELEGRAM_OFFSET", "0") or 0), timeout=0)
    except Exception as e:
        log.info("Telegram injoignable : %s", e)
        return
    if not res.get("ok"):
        log.info("Telegram : %s", res.get("description"))
        return
    last = None
    for up in res.get("result", []):
        last = up["update_id"]
        msg = up.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip().split("@")[0].lower()
        if not chat:
            continue
        owner = env("TELEGRAM_CHAT_ID")
        if not owner and text == "/start":
            save_settings({"TELEGRAM_CHAT_ID": chat})  # premier téléphone qui envoie /start : c'est le propriétaire
            _send(chat, "✅ Téléphone relié à JobPilot.\n\n" + AIDE)
            continue
        if chat != owner:
            _send(chat, "Ce bot est privé.")
            continue
        try:
            if text in ("/start", "/aide", "/help"):
                rep = AIDE
            elif text in ("/etat", "/état", "/status"):
                rep = _etat()
            elif text in ("/aujourdhui", "/today"):
                rep = _aujourdhui()
            elif text == "/entretiens":
                rep = _entretiens()
            elif text == "/pause":
                save_settings({"PAUSED": "1"})
                rep = "⏸ JobPilot est en pause : plus aucune candidature ne part. /reprendre pour relancer."
            elif text in ("/reprendre", "/play", "/resume"):
                save_settings({"PAUSED": "0"})
                rep = "▶ JobPilot reprend les candidatures."
            else:
                rep = AIDE
        except Exception as e:  # une commande ne doit jamais faire planter la tâche
            log.exception("Telegram : %s", e)
            rep = "Erreur en préparant la réponse, réessaie dans une minute."
        _send(chat, rep)
    if last is not None:
        save_settings({"TELEGRAM_OFFSET": str(last + 1)})


def test_token(token: str) -> dict:
    try:
        r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15).json()
    except Exception as e:
        return {"ok": False, "message": f"Telegram injoignable : {e}"}
    if not r.get("ok"):
        return {"ok": False, "message": "Ce token n'est pas valide (vérifie le message de @BotFather)."}
    return {"ok": True, "nom": r["result"].get("username"),
            "message": f"Bot @{r['result'].get('username')} prêt : ouvre-le dans Telegram et envoie /start."}
