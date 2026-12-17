"""Modules par site de candidature.

Chaque site connu a une petite fiche (`SiteModule`) : comment trouver le vrai formulaire (réécriture d'URL,
lien relais à suivre), les mots qui confirment l'envoi, et s'il demande un compte. Le moteur commun
(`site_apply.apply_offer`) s'en sert à chaque étape ; les sites inconnus passent par le moteur générique.

Résultats normalisés d'une tentative : voir RESULTS.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlparse

from ..config import DATA_DIR

RESULTS = {
    "submitted": "candidature envoyée",
    "need_login": "le site demande de se connecter",
    "captcha": "vérification anti-robot",
    "expired": "offre expirée",
    "unsupported": "site non pris en charge automatiquement",
    "rejected": "le site refuse le formulaire",
    "error": "erreur passagère",
    "quota": "quota du jour atteint",
}


def domain(url: str) -> str:
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


@dataclass
class SiteModule:
    key: str
    domains: tuple[str, ...]
    success: tuple[str, ...] = ()                 # mots propres au site qui confirment l'envoi
    rewrite: tuple[tuple[str, str], ...] = ()     # (regex, remplacement) sur l'URL : aller droit au formulaire
    relay_selectors: tuple[str, ...] = ()         # liens à suivre vers l'offre d'origine (sites relais)
    needs_account: bool = False                   # postuler exige toujours un compte sur ce site
    note: str = ""

    def matches(self, url: str) -> bool:
        d = domain(url)
        return any(d == x or d.endswith("." + x) for x in self.domains)

    def direct_url(self, url: str) -> str:
        for rx, rep in self.rewrite:
            new = re.sub(rx, rep, url)
            if new != url:
                return new
        return url


MODULES: list[SiteModule] = [
    SiteModule("francetravail", ("candidat.francetravail.fr", "francetravail.fr"),
               relay_selectors=('a[href*="idLienPartenaire"]', 'a:has-text("Postuler sur le site")',
                                'a:has-text("Voir l\'offre sur le site")', 'a:has-text("site du partenaire")'),
               note="offre partenaire relayée par France Travail : on suit le lien vers le site d'origine"),
    SiteModule("hellowork", ("hellowork.com",), success=("candidature a bien été envoyée", "votre candidature est envoyée")),
    SiteModule("hwrecruteur", ("hw-recruteur.com",)),
    SiteModule("meteojob", ("meteojob.com",), success=("candidature a bien été", "candidature envoyée")),
    SiteModule("mytalentplug", ("mytalentplug.com",),
               success=("candidature a bien été", "candidature a été envoyée", "merci pour votre candidature",
                        "envoyée avec succès", "votre candidature a été transmise")),
    SiteModule("michaelpage", ("michaelpage.fr",), rewrite=((r"/job-detail/", "/job-apply/"),)),
    SiteModule("pagepersonnel", ("pagepersonnel.fr",), rewrite=((r"/job-detail/", "/job-apply/"),)),
    SiteModule("directemploi", ("directemploi.com",)),
    SiteModule("relais", ("aplitrak.com", "xtramile.io", "jometer.com", "jobposting.pro", "jobijoba.com",
                          "jobrapido.com", "talent.com", "optioncarriere.com", "adzuna.fr"),
               relay_selectors=('a:has-text("Postuler")', 'a:has-text("Voir l\'offre")', 'a:has-text("Candidater")'),
               note="site relais : il renvoie vers le site du recruteur"),
    SiteModule("beetween", ("beetween.com",)),
    SiteModule("taleez", ("taleez.com",), success=("candidature a bien été envoyée",)),
    SiteModule("flatchr", ("flatchr.io",)),
    SiteModule("werecruit", ("werecruit.io",)),
    SiteModule("welcomekit", ("welcomekit.co", "welcometothejungle.com")),
    SiteModule("join", ("join.com",)),
    SiteModule("softy", ("softy.pro",)),
    SiteModule("workday", ("myworkdayjobs.com", "myworkdaysite.com"), needs_account=True, note="Workday impose un compte par entreprise"),
    SiteModule("talentsoft", ("talent-soft.com",), needs_account=True, note="Talentsoft impose un compte par entreprise"),
    SiteModule("successfactors", ("successfactors.com", "successfactors.eu"), needs_account=True),
    SiteModule("taleo", ("taleo.net",), needs_account=True),
    SiteModule("linkedin", ("linkedin.com",), needs_account=True, note="LinkedIn : candidature manuelle"),
]


def module_for(url: str) -> SiteModule | None:
    return next((m for m in MODULES if m.matches(url)), None)


# ------------------------------------------------------------------ statistiques par site
STATS_PATH = DATA_DIR / "sites_stats.json"


def _load() -> dict:
    try:
        return json.loads(STATS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def record(url: str, result: str, seconds: float = 0) -> None:
    """Mémorise le résultat d'une tentative pour ce site (sert à choisir les offres qui ont des chances d'aboutir)."""
    d = domain(url)
    if not d:
        return
    data = _load()
    e = data.setdefault(d, {"ok": 0, "ko": 0, "last": "", "last_ok": "", "results": {}})
    if seconds:
        e["secondes"] = e.get("secondes", 0) + round(seconds)
        e["chronos"] = e.get("chronos", 0) + 1
    e["results"][result] = e["results"].get(result, 0) + 1
    if result == "submitted":
        e["ok"] += 1
        e["last_ok"] = datetime.now().isoformat(timespec="minutes")
    elif result not in ("quota",):
        e["ko"] += 1
    e["last"] = datetime.now().isoformat(timespec="minutes")
    try:
        STATS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def note(url: str, key: str, via: str = "") -> None:
    """Compteurs annexes : « ia » (Claude a été nécessaire sur ce site) ; « vers » (où mène une offre relayée)."""
    d = domain(url)
    if not d:
        return
    data = _load()
    e = data.setdefault(d, {"ok": 0, "ko": 0, "last": "", "last_ok": "", "results": {}})
    if key == "vers" and via and via != d:
        e.setdefault("vers", {})
        e["vers"][via] = e["vers"].get(via, 0) + 1
    elif key != "vers":
        e[key] = e.get(key, 0) + 1
    try:
        STATS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def mark(d: str, key: str, value) -> None:
    """Enregistre une valeur libre pour ce site (ex. date du dernier essai avec Claude)."""
    if not d:
        return
    data = _load()
    e = data.setdefault(d, {"ok": 0, "ko": 0, "last": "", "last_ok": "", "results": {}})
    e[key] = value
    try:
        STATS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def needs_ai(d: str, data: dict | None = None, known: set | None = None) -> bool:
    """Ce site a surtout eu besoin de Claude (et n'a pas encore de recette apprise)."""
    from .. import recipes
    data = data if data is not None else _load()
    known = known if known is not None else set(recipes.load())
    e = data.get(d)
    if not e or d in known:
        return False
    besoin = e.get("ia", 0) + e.get("results", {}).get("quota", 0)
    return besoin > 0 and besoin >= e.get("ok", 0)


def likely_needs_ai(url: str, data: dict | None = None, known: set | None = None) -> bool:
    """Prévision avant d'ouvrir le navigateur : ce site (ou celui vers lequel il renvoie d'habitude) a besoin de Claude."""
    from .. import recipes
    data = data if data is not None else _load()
    known = known if known is not None else set(recipes.load())
    d = domain(url)
    if needs_ai(d, data, known):
        return True
    vers = (data.get(d) or {}).get("vers") or {}
    if vers:
        top = max(vers, key=vers.get)
        if vers[top] >= 2 and needs_ai(top, data, known):
            return True
    return False


def _ent_key(entreprise: str) -> str:
    import re as _re
    return "ent:" + _re.sub(r"[^a-z0-9]+", " ", (entreprise or "").lower()).strip()[:60]


def note_employer(entreprise: str, dest: str) -> None:
    """Retient vers quel site renvoie la candidature de cet employeur (ex. offres publiques → choisirleservicepublic)."""
    k = _ent_key(entreprise)
    if k == "ent:" or not dest:
        return
    data = _load()
    e = data.setdefault(k, {"ok": 0, "ko": 0, "last": "", "last_ok": "", "results": {}})
    e["dest"] = dest
    try:
        STATS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def employer_destination(entreprise: str, data: dict | None = None) -> str:
    data = data if data is not None else _load()
    return (data.get(_ent_key(entreprise)) or {}).get("dest", "")


def usual_destination(url: str, data: dict | None = None) -> str:
    """Site vers lequel cette source renvoie le plus souvent (s'il y renvoie dans la majorité des cas)."""
    data = data if data is not None else _load()
    d = domain(url)
    e = data.get(d) or {}
    vers = e.get("vers") or {}
    if not vers:
        return ""
    top = max(vers, key=vers.get)
    tries = max(sum(vers.values()), e.get("ok", 0) + e.get("ko", 0))
    return top if vers[top] / max(tries, 1) >= 0.6 else ""


def hopeless(d: str, data: dict | None = None) -> bool:
    """Site où l'on n'arrive jamais à rien (captchas répétés, aucun envoi réussi)."""
    data = data if data is not None else _load()
    e = data.get(d) or {}
    r = e.get("results", {})
    return not e.get("ok") and (r.get("captcha", 0) >= 3 or e.get("ko", 0) >= 8)


def stats() -> dict:
    return _load()


def weight(url: str) -> float:
    """Priorité d'un site : 1 = inconnu ; plus haut s'il marche ; très bas s'il échoue toujours (retenté plus tard)."""
    m = module_for(url)
    if m and m.needs_account:
        return 0.05
    e = _load().get(domain(url))
    if not e:
        return 1.0
    ok, ko = e.get("ok", 0), e.get("ko", 0)
    res = e.get("results", {})
    if not ok and res.get("need_login", 0) >= 2:
        return 0.0  # compte obligatoire sur ce site : inutile de réessayer (offres laissées « à faire à la main »)
    if ok:
        return 1.0 + ok / (ok + ko)
    if ko >= 5:
        # aucun succès en 5 essais : on ne le retente qu'une fois par semaine
        last = e.get("last", "")
        recent = last and last > (datetime.now() - timedelta(days=7)).isoformat(timespec="minutes")
        return 0.0 if recent else 0.2
    return 1.0 - ko * 0.12
