"""Point d'entrée de JobPilot.

- Lancé normalement : démarre le serveur (s'il ne tourne pas déjà) et ouvre la fenêtre de l'application.
- Lancé avec --background (démarrage de Windows) : démarre le serveur sans ouvrir de fenêtre.
Tout ce qui s'affiche est aussi écrit dans data/jobpilot.log.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG = ROOT / "data" / "jobpilot.log"
LOG.parent.mkdir(exist_ok=True)


class Tee:
    def __init__(self, *streams):
        self.streams = [s for s in streams if s]

    def write(self, data):
        for s in self.streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass

    def flush(self):
        for s in self.streams:
            try:
                s.flush()
            except Exception:
                pass

    def isatty(self):
        return False


class RotatingLog:
    """Fichier journal qui ne dépasse pas ~5 Mo, même si JobPilot tourne des semaines sans redémarrer
    (l'ancien journal est gardé dans jobpilot.old.log)."""
    MAX = 5_000_000

    def __init__(self, path):
        self.path = path
        self.f = open(path, "a", encoding="utf-8")
        self.size = path.stat().st_size if path.exists() else 0

    def write(self, data):
        self.f.write(data)
        self.size += len(data.encode("utf-8", "replace"))
        if self.size > self.MAX:
            try:
                self.f.close()
                self.path.replace(self.path.with_suffix(".old.log"))
            except OSError:
                pass
            self.f = open(self.path, "a", encoding="utf-8")
            self.size = 0

    def flush(self):
        self.f.flush()


def _setup_log():
    if LOG.exists() and LOG.stat().st_size > 5_000_000:
        LOG.replace(LOG.with_suffix(".old.log"))
    f = RotatingLog(LOG)
    f.write(f"\n===== Démarrage {time.strftime('%Y-%m-%d %H:%M:%S')} — Python {sys.version.split()[0]} =====\n")
    sys.stdout = Tee(sys.__stdout__, f)
    sys.stderr = Tee(sys.__stderr__, f)


def _port() -> int:
    sys.path.insert(0, str(ROOT))
    from app.config import env

    return int(env("PORT", "8765"))


def is_running(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1)
        return True
    except Exception:
        return False


def _browser_for_app_window() -> str | None:
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return shutil.which("msedge") or shutil.which("google-chrome") or shutil.which("chromium")


def open_window(port: int) -> None:
    """Ouvre JobPilot dans sa propre fenêtre (sans barre d'adresse), comme une application."""
    url = f"http://localhost:{port}"
    exe = _browser_for_app_window()
    if exe:
        profile = ROOT / "data" / "fenetre"
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        try:
            subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1400,900",
                              "--no-first-run", "--no-default-browser-check"], creationflags=flags)
            return
        except Exception:
            pass
    webbrowser.open(url)


def open_when_ready(port: int) -> None:
    for _ in range(80):
        if is_running(port):
            open_window(port)
            return
        time.sleep(0.5)
    print("Le serveur n'a pas démarré : voir les messages ci-dessus.")


def keep_awake() -> None:
    """Empêche Windows de passer en veille tant que JobPilot tourne (l'écran, lui, peut s'éteindre)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception:
        traceback.print_exc()
    # certains PC (veille moderne) ignorent la demande ci-dessus : on coupe la mise en veille sur secteur
    for args in (["/change", "standby-timeout-ac", "0"], ["/change", "hibernate-timeout-ac", "0"]):
        try:
            subprocess.run(["powercfg", *args], capture_output=True, timeout=20, creationflags=0x08000000)
        except Exception:
            traceback.print_exc()


def main() -> None:
    background = "--background" in sys.argv
    port = _port()
    if "--restart" in sys.argv:  # relance demandée par JobPilot lui-même : on attend que l'ancien soit arrêté
        for _ in range(40):
            if not is_running(port):
                break
            time.sleep(0.5)
    if is_running(port):  # déjà lancé (par exemple au démarrage de Windows) : on ouvre juste la fenêtre
        if not background:
            open_window(port)
        return
    _setup_log()
    os.chdir(ROOT)
    import uvicorn

    if not background:
        threading.Thread(target=open_when_ready, args=(port,), daemon=True).start()
    keep_awake()
    from app.config import env
    # « Suivre sur mon téléphone » : écoute aussi le réseau Wi-Fi local (accès protégé par le code du QR code)
    host = "0.0.0.0" if env("MOBILE_ACCESS", "0") == "1" else "127.0.0.1"
    os.environ["JOBPILOT_HOST"] = host
    uvicorn.run("app.main:app", host=host, port=port, log_level="warning", log_config=None)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        pass
    except BaseException:
        traceback.print_exc()
        if sys.__stdout__ is not None:  # fenêtre console visible : laisser lire l'erreur
            try:
                input("\nJobPilot s'est arrêté. Appuie sur Entrée pour fermer...")
            except Exception:
                pass
