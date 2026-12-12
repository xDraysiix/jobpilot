"""Mises à jour de JobPilot.

Deux sources :
- un fichier « JobPilot-maj-N.zip » déposé sur le Bureau ou dans Téléchargements (détecté tout seul) ;
- une adresse de mise à jour (réglage UPDATE_URL) qui renvoie {"version": N, "url": "...zip", "sha256": "..."}.

L'installation se fait par un clic dans l'application (aucune manipulation de dossiers) : JobPilot décompresse
la mise à jour dans un dossier temporaire et lance son installeur, qui conserve les données et redémarre l'app.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

from .config import env
from .version import VERSION

log = logging.getLogger(__name__)
NAME = re.compile(r"^JobPilot-maj-(\d+)\.zip$", re.I)
INSTALLER = "Installer JobPilot.bat"


def _folders() -> list[Path]:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    out = [home / "Desktop", home / "Downloads", home / "Bureau", home / "Téléchargements"]
    one = os.environ.get("OneDrive")
    if one:
        out += [Path(one) / "Desktop", Path(one) / "Bureau"]
    return [p for p in out if p.is_dir()]


def _valid_zip(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            return any(n.endswith(INSTALLER) for n in names) and all(".." not in n for n in names)
    except Exception:
        return False


def _failed_versions() -> set:
    """Versions dont l'installation a échoué (retour arrière automatique) : on ne les repropose pas."""
    from .config import DATA_DIR
    try:
        m = re.search(r"VERSION\s*=\s*(\d+)", (DATA_DIR / "maj_echouee.txt").read_text(encoding="utf-8"))
        return {int(m.group(1))} if m else set()
    except Exception:
        return set()


def local_update() -> dict | None:
    """La mise à jour la plus récente trouvée sur le Bureau / dans Téléchargements, si elle est plus récente."""
    found = []
    for folder in _folders():
        for f in folder.glob("JobPilot-maj-*.zip"):
            m = NAME.match(f.name)
            if m and int(m.group(1)) > VERSION and int(m.group(1)) not in _failed_versions():
                found.append((int(m.group(1)), f))
    for v, f in sorted(found, reverse=True):
        if _valid_zip(f):
            return {"version": v, "source": "fichier", "chemin": str(f)}
    return None


_CACHE: dict = {}


def remote_update() -> dict | None:
    import time
    url = env("UPDATE_URL", "")
    if not url:
        return None
    if _CACHE.get("url") == url and time.time() - _CACHE.get("t", 0) < 900:  # une vérification toutes les 15 minutes
        return _CACHE.get("res")
    _CACHE.update(url=url, t=time.time(), res=None)
    try:
        import httpx
        import time as _t
        sep = "&" if "?" in url else "?"
        data = httpx.get(f"{url}{sep}t={int(_t.time())}", timeout=15, follow_redirects=True,
                         headers={"Cache-Control": "no-cache"}).json()
        if int(data.get("version", 0)) > VERSION and int(data.get("version", 0)) not in _failed_versions() \
                and data.get("url") and data.get("sha256"):
            _CACHE["res"] = {"version": int(data["version"]), "source": "internet", "url": data["url"], "sha256": data["sha256"],
                             "notes": str(data.get("notes", ""))[:300]}
            return _CACHE["res"]
    except Exception as e:
        log.info("Vérification des mises à jour impossible : %s", e)
    return None


def check() -> dict:
    up = local_update() or remote_update()
    return {"version": VERSION, "disponible": up}


def install(up: dict) -> dict:
    """Décompresse la mise à jour et lance son installeur (qui arrête puis relance JobPilot).
    En cas d'échec du téléchargement (GitHub encore en train de publier), on relit la version et on réessaie."""
    try:
        return _install(up)
    except Exception as e:
        if up.get("source") != "internet":
            raise
        log.info("Mise à jour : premier essai raté (%s), nouvel essai", e)
        import time as _t
        _t.sleep(5)
        _CACHE.clear()
        fresh = remote_update()
        if not fresh:
            raise
        return _install(fresh)


def _install(up: dict) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="jobpilot-maj-"))
    if up["source"] == "internet":
        import httpx
        zpath = tmp / f"JobPilot-maj-{up['version']}.zip"
        with httpx.stream("GET", up["url"], timeout=120, follow_redirects=True) as r:
            r.raise_for_status()
            h = hashlib.sha256()
            with open(zpath, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
                    h.update(chunk)
        if h.hexdigest().lower() != str(up["sha256"]).lower():
            raise RuntimeError("fichier de mise à jour corrompu (empreinte différente)")
    else:
        zpath = Path(up["chemin"])
    if not _valid_zip(zpath):
        raise RuntimeError("ce fichier n'est pas une mise à jour JobPilot")
    with zipfile.ZipFile(zpath) as z:
        z.extractall(tmp / "x")
    bat = next((tmp / "x").rglob(INSTALLER))
    if os.name == "nt":
        # comme un double-clic sur l'installeur : fenêtre à part, indépendante de JobPilot (qu'elle va redémarrer)
        try:
            os.startfile(str(bat), cwd=str(bat.parent))  # type: ignore[attr-defined]
        except Exception:
            flags = 0x00000010 | 0x00000200 | 0x01000000  # NEW_CONSOLE | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB
            try:
                subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(bat.parent), creationflags=flags, close_fds=True)
            except OSError:
                subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(bat.parent), creationflags=0x00000010 | 0x00000200,
                                 close_fds=True)
    else:
        raise RuntimeError("installation automatique possible seulement sous Windows")
    log.info("Installation de la mise à jour %s lancée (%s)", up["version"], bat)
    return {"ok": True, "message": f"Installation de la version {up['version']} : JobPilot redémarre dans une minute."}
