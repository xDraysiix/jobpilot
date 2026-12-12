"""Contrôle de santé de nuit : vérifie que chaque source d'offres répond encore et que les principaux sites de
candidature fonctionnent toujours (simulation, jamais d'envoi). Une anomalie est notée dans « Problèmes » dès le
matin, au lieu de découvrir des jours plus tard qu'un site a changé (ex. HelloWork en décembre 2026).
"""
from __future__ import annotations

import itertools
import json
import logging
from datetime import datetime, timedelta

from sqlmodel import select

from .config import DATA_DIR, load_criteria
from .db import Offer, get_session

log = logging.getLogger(__name__)
PATH = DATA_DIR / "sante.json"


def _mini_criteria() -> dict:
    c = load_criteria()
    first = next((t for l in (c.get("titres") or {}).values() for t in (l or [])), "comptable")
    c = dict(c)
    c["titres"] = {"N1": [first]}
    return c


def check_sources() -> list[dict]:
    from .connectors import all_connectors
    out = []
    crit = _mini_criteria()
    for conn in [c for c in all_connectors() if c.enabled()]:
        if hasattr(conn, "known_ids"):
            conn.known_ids = set()
        if hasattr(conn, "title_filter"):
            conn.title_filter = None
        try:
            got = list(itertools.islice(conn.search(crit, 14), 1))
            ok, msg = bool(got), (f"OK ({got[0].titre[:60]})" if got else "aucune offre lue")
            if not got and getattr(conn, "last_status", 0):
                msg += f" (réponse du site : {conn.last_status}" + (", vérification anti-robot" if getattr(conn, "blocked", False) else "") + ")"
            if hasattr(conn, "close"):
                conn.close()
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"{type(e).__name__} : {e}"[:200]
        out.append({"source": conn.name, "ok": ok, "message": msg})
    return out


def check_sites(max_sites: int = 5) -> list[dict]:
    """Simulation (sans envoi, sans Claude) sur les sites qui ont abouti récemment."""
    from . import site_apply, sites
    st = sites.stats()
    since = (datetime.now() - timedelta(days=14)).isoformat(timespec="minutes")
    top = sorted((d for d, e in st.items() if e.get("ok") and (e.get("last_ok") or "") >= since),
                 key=lambda d: -st[d]["ok"])[:max_sites * 2]
    out = []
    with get_session() as s:
        queued = s.exec(select(Offer).where(Offer.statut == "En file", Offer.mode_candidature == "site",
                                            Offer.lettre != "").order_by(Offer.date_publication.desc()).limit(3000)).all()
    for d in top:
        if len(out) >= max_sites:
            break
        o = next((q for q in queued if sites.domain(q.url_candidature or q.url) == d), None)
        if not o:
            continue
        try:
            r = site_apply.apply_offer(o.id, dry_run=True, sans_ia=True)
            res = r.get("resultat") or r.get("status")
            # le contrôle se fait sans Claude (pour ne pas consommer de crédits) : un site qui a besoin de son aide
            # n'est pas « en panne »
            besoin_ia = "sans IA" in str(r.get("message", "")) or sites.needs_ai(d)
            ok = r.get("status") == "simulation" or res in ("expired", "need_login", "captcha") or besoin_ia
            out.append({"site": d, "ok": ok, "message": f"{res} — {str(r.get('message', ''))[:150]}", "offre": o.id})
        except Exception as e:  # noqa: BLE001
            out.append({"site": d, "ok": False, "message": f"{type(e).__name__} : {e}"[:200], "offre": o.id})
    return out


def nightly() -> dict:
    from . import bugs
    started = datetime.now()
    sources, sites_res = check_sources(), []
    try:
        sites_res = check_sites()
    except Exception as e:  # noqa: BLE001
        log.exception("Contrôle des sites")
        sites_res = [{"site": "-", "ok": False, "message": str(e)[:200]}]
    for x in sources:
        if not x["ok"]:
            bugs.record("sante", f"Source « {x['source']} » : {x['message']} — le site a peut-être changé",
                        site=x["source"])
    for x in sites_res:
        if not x["ok"]:
            bugs.record("sante", f"Simulation de candidature : {x['message']} — le site a peut-être changé",
                        site=x["site"], offer_id=x.get("offre"))
    report = {"date": started.isoformat(timespec="seconds"), "sources": sources, "sites": sites_res,
              "ok": all(x["ok"] for x in sources + sites_res)}
    try:
        PATH.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    log.info("Contrôle de nuit : %s", "tout fonctionne" if report["ok"] else "anomalies notées dans Problèmes")
    return report


def last() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
