"""Appels à Claude avec réponse JSON.

Deux modes :
- claude_code : passe par Claude Code installé sur l'ordinateur (ton abonnement Claude),
  aucune clé API nécessaire ;
- api : clé API Anthropic (facturation à l'usage).
« auto » choisit la clé API si elle est renseignée, sinon Claude Code.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

from .config import DATA_DIR, env

_client = None
SANDBOX = DATA_DIR / "claude_tmp"


class LLMNotConfigured(RuntimeError):
    pass


class QuotaReached(RuntimeError):
    """Limite d'utilisation Claude atteinte : on n'appelle plus Claude jusqu'à la remise à zéro."""


_quota_until = None  # datetime : pas d'appel Claude avant cette heure


def quota_blocked():
    from datetime import datetime
    if _quota_until and datetime.now() < _quota_until:
        return _quota_until
    return None


def _note_quota(msg: str) -> None:
    """Repère « You've hit your limit · resets 6:10am » et bloque les appels jusque-là."""
    global _quota_until
    from datetime import datetime, timedelta
    now = datetime.now()
    until = now + timedelta(hours=1)
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", msg, re.I)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        t = now.replace(hour=h % 24, minute=mi, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        until = t + timedelta(minutes=2)
    _quota_until = until


def _is_quota_msg(msg: str) -> bool:
    low = msg.lower()
    return any(k in low for k in ("hit your", "usage limit", "usage credits", "rate limit", "limit reached", "overloaded"))


def claude_cli() -> str | None:
    """Commande « claude » (Claude Code), même si le PATH n'est pas encore à jour après son installation."""
    found = shutil.which("claude")
    if found:
        return found
    import os
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    for c in (os.path.join(home, ".local", "bin", "claude.exe"), os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd"),
              os.path.join(home, ".claude", "local", "claude.exe")):
        if c and os.path.exists(c):
            return c
    return None


def available() -> bool:
    """Claude est-il utilisable ? (JobPilot fonctionne aussi sans : lettres types, règles, mots-clés)."""
    if env("LLM_BACKEND", "auto") == "none":
        return False
    if env("ANTHROPIC_API_KEY"):
        return True
    return bool(claude_cli())


def backend() -> str:
    if env("LLM_BACKEND", "auto") == "none":
        raise LLMNotConfigured("JobPilot est réglé pour fonctionner sans IA.")
    mode = env("LLM_BACKEND", "auto")
    if mode == "api" or (mode == "auto" and env("ANTHROPIC_API_KEY")):
        if not env("ANTHROPIC_API_KEY"):
            raise LLMNotConfigured("Mode API choisi mais aucune clé Anthropic n'est renseignée (Réglages).")
        return "api"
    if claude_cli():
        return "claude_code"
    raise LLMNotConfigured(
        "Claude n'est pas disponible : installe Claude Code et connecte-toi (commande « claude »), "
        "ou renseigne une clé API Anthropic dans Réglages."
    )


def _cli_model(model: str) -> str:
    for alias in ("haiku", "sonnet", "opus"):
        if alias in model:
            return alias
    return "sonnet"


def ask_text(system: str, user: str, model: str, max_tokens: int = 1500) -> str:
    blocked = quota_blocked()
    if blocked:
        raise QuotaReached(f"limite Claude atteinte, reprise à {blocked:%H:%M}")
    if backend() == "api":
        global _client
        if _client is None:
            import anthropic

            _client = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"))
        resp = _client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
        )
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")

    # Claude Code en mode non interactif ; dossier vide pour qu'il ne lise aucun fichier du projet
    SANDBOX.mkdir(exist_ok=True)
    prompt = f"{system}\n\n---\n\n{user}\n\nRéponds directement, sans utiliser d'outil."
    proc = subprocess.run(
        [claude_cli(), "-p", "--output-format", "json", "--model", _cli_model(model)],
        input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=240, cwd=SANDBOX,
        creationflags=0x08000000 if os.name == "nt" else 0,  # pas de fenêtre noire sous Windows
    )
    if proc.returncode != 0 and not proc.stdout:
        err = proc.stderr.strip()[:300] or "erreur inconnue"
        if _is_quota_msg(err):
            _note_quota(err)
            raise QuotaReached(f"Claude Code : {err}")
        raise RuntimeError(f"Claude Code : {err}")
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        if _is_quota_msg(proc.stdout[:500]):
            _note_quota(proc.stdout[:500])
            raise QuotaReached(f"Claude Code : {proc.stdout[:300]}")
        return proc.stdout
    res_txt = str(out.get("result"))
    if out.get("is_error") or (_is_quota_msg(res_txt[:400]) and "{" not in res_txt):
        if _is_quota_msg(res_txt):
            _note_quota(res_txt)
            raise QuotaReached(f"Claude Code : {res_txt[:300]}")
        raise RuntimeError(f"Claude Code : {res_txt[:300]}")
    return out.get("result", "")


USAGE_FILE = DATA_DIR / "usage_claude.json"


def usage_today() -> dict:
    from datetime import date
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    return data if data.get("jour") == date.today().isoformat() else {"jour": date.today().isoformat()}


def budget_ok(purpose: str, maximum: int) -> bool:
    """Plafond quotidien d'appels à Claude par usage (pour ménager l'abonnement)."""
    return usage_today().get(purpose, 0) < maximum


def note_call(purpose: str) -> None:
    data = usage_today()
    data[purpose] = data.get(purpose, 0) + 1
    try:
        USAGE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def ask_json(system: str, user: str, model: str, max_tokens: int = 1500) -> dict:
    return parse_json(ask_text(system, user, model, max_tokens))


def parse_json(text: str) -> dict:
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"Réponse sans JSON : {text[:200]}")
    return json.loads(text[start : end + 1])


def status() -> dict:
    """État affiché dans Réglages."""
    try:
        b = backend()
    except LLMNotConfigured as e:
        return {"ok": False, "backend": None, "message": str(e), "cli": bool(claude_cli())}
    label = "ton abonnement Claude (Claude Code)" if b == "claude_code" else "la clé API Anthropic"
    return {"ok": True, "backend": b, "message": f"Claude connecté via {label}.", "cli": bool(claude_cli())}


def test() -> dict:
    try:
        res = ask_json("Tu réponds en JSON.", 'Renvoie exactement {"ok": true}', env("SCORING_MODEL"), 50)
        return {"ok": bool(res.get("ok")), "message": status()["message"]}
    except Exception as e:
        return {"ok": False, "message": str(e)[:300]}
