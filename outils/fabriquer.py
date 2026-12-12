"""Fabrique les paquets de JobPilot à partir du code du dépôt.

    python outils/fabriquer.py                       # vérifie + fabrique dist/JobPilot-maj-N.zip et dist/JobPilot-Setup.exe
    python outils/fabriquer.py --perso C:\\chemin     # en plus : paquet perso (avec CV/profil/réglages) dans dist_perso/
    python outils/fabriquer.py --publier --notes "…" # en plus : copie dans updates/ + JobPilot-Setup.exe + version.json

N = la version écrite dans app/version.py (à augmenter avant chaque nouvelle version).
Rien n'est fabriqué si une vérification échoue (ruff, pytest, import app.main).
--publier ne fait ni commit ni push : relire, puis commit « Vasile Griguta » et push sur main.
Le paquet perso contient des données personnelles : il ne doit JAMAIS aller dans le dépôt ni dans updates/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
DIST = RACINE / "dist"
DIST_PERSO = RACINE / "dist_perso"
UPDATES = RACINE / "updates"
URL_ZIP = "https://raw.githubusercontent.com/xDraysiix/jobpilot/main/updates/JobPilot-maj-{n}.zip"
GARDER = 5  # nombre de zips gardés dans updates/
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache", ".pytest_cache")
DONNEES_PERSO = ("cv.pdf", "profile.json", "settings.json")


def version() -> int:
    m = re.search(r"VERSION\s*=\s*(\d+)", (RACINE / "app" / "version.py").read_text(encoding="utf-8"))
    if not m:
        sys.exit("app/version.py illisible")
    return int(m.group(1))


def lancer(titre: str, cmd: list[str]) -> None:
    print(f"- {titre}...")
    r = subprocess.run(cmd, cwd=RACINE)
    if r.returncode != 0:
        sys.exit(f"ÉCHEC : {titre}. Rien n'a été fabriqué ni publié.")


def verifier() -> None:
    py = sys.executable
    lancer("ruff (erreurs bloquantes)", [py, "-m", "ruff", "check", "--select", "F821,F811,E9", "app", "run.py", "tests", "outils"])
    lancer("tests (pytest)", [py, "-m", "pytest", "-q", "tests"])
    lancer("démarrage (import app.main)", [py, "-c", "import app.main"])


def preparer(dossier: Path) -> Path:
    """Crée <dossier>/JobPilot/ : « Installer JobPilot.bat » + fichiers/ (comme dans les paquets publiés)."""
    racine = dossier / "JobPilot"
    if racine.exists():
        shutil.rmtree(racine)
    f = racine / "fichiers"
    f.mkdir(parents=True)
    shutil.copy2(RACINE / "installeur" / "Installer JobPilot.bat", racine / "Installer JobPilot.bat")
    shutil.copytree(RACINE / "app", f / "app", ignore=IGNORE)
    shutil.copytree(RACINE / "config", f / "config", ignore=IGNORE)
    for nom in ("run.py", "requirements.txt", "jobpilot.ico"):
        shutil.copy2(RACINE / nom, f / nom)
    shutil.copy2(RACINE / "installeur" / "LISEZMOI-paquet.md", f / "README.md")
    (f / "data" / "lettres").mkdir(parents=True)
    return racine


def zipper(racine: Path, sortie: Path) -> str:
    sortie.unlink(missing_ok=True)
    with zipfile.ZipFile(sortie, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted([racine, *racine.rglob("*")]):
            arc = p.relative_to(racine.parent).as_posix()
            z.write(p, arc + "/" if p.is_dir() else arc)
    return hashlib.sha256(sortie.read_bytes()).hexdigest()


def installateur(racine: Path, n: int, sortie: Path) -> bool:
    makensis = shutil.which("makensis")
    if not makensis:
        print("  (makensis introuvable : JobPilot-Setup.exe non fabriqué. Installer NSIS : https://nsis.sourceforge.io)")
        return False
    lancer("installateur (NSIS)", [makensis, "-V2", f"-DSRC={racine}", f"-DVERSION={n}", f"-DOUT={sortie}",
                                  str(RACINE / "installeur" / "jobpilot.nsi")])
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--perso", metavar="DOSSIER", help="dossier contenant cv.pdf / profile.json / settings.json")
    ap.add_argument("--publier", action="store_true", help="copier dans updates/ et mettre à jour version.json")
    ap.add_argument("--notes", default="", help="texte affiché avec « Mise à jour disponible »")
    a = ap.parse_args()

    n = version()
    print(f"JobPilot version {n}")
    verifier()

    DIST.mkdir(exist_ok=True)
    racine = preparer(DIST)
    zpath = DIST / f"JobPilot-maj-{n}.zip"
    sha = zipper(racine, zpath)
    print(f"- paquet de mise à jour : {zpath.name}  sha256 {sha}")
    exe = DIST / "JobPilot-Setup.exe"
    a_exe = installateur(racine, n, exe)

    if a.perso:
        src = Path(a.perso)
        DIST_PERSO.mkdir(exist_ok=True)
        rp = preparer(DIST_PERSO)
        di = rp / "fichiers" / "donnees_initiales"
        di.mkdir()
        for nom in DONNEES_PERSO:
            if (src / nom).exists():
                shutil.copy2(src / nom, di / nom)
                print(f"  + {nom}")
            else:
                print(f"  (absent : {nom})")
        zipper(rp, DIST_PERSO / f"JobPilot-perso-{n}.zip")
        installateur(rp, n, DIST_PERSO / "JobPilot-Setup-perso.exe")
        print("- paquet perso dans dist_perso/ : NE PAS le publier (données personnelles).")

    if a.publier:
        vj = UPDATES / "version.json"
        actuelle = json.loads(vj.read_text(encoding="utf-8")).get("version", 0) if vj.exists() else 0
        if n <= int(actuelle):
            sys.exit(f"ÉCHEC : la version {n} n'est pas plus récente que la version publiée ({actuelle}). "
                     "Augmenter VERSION dans app/version.py.")
        if not a_exe:
            sys.exit("ÉCHEC : JobPilot-Setup.exe n'a pas pu être fabriqué (NSIS manquant). Rien n'a été publié.")
        if not a.notes.strip():
            sys.exit("ÉCHEC : ajouter --notes \"ce qui change\".")
        shutil.copy2(zpath, UPDATES / zpath.name)
        shutil.copy2(exe, RACINE / "JobPilot-Setup.exe")
        vj.write_text(json.dumps({"version": n, "url": URL_ZIP.format(n=n), "sha256": sha, "notes": a.notes.strip()},
                                 ensure_ascii=False, indent=1), encoding="utf-8")
        zips = sorted(UPDATES.glob("JobPilot-maj-*.zip"), key=lambda p: int(re.findall(r"\d+", p.name)[0]))
        for vieux in zips[:-GARDER]:
            vieux.unlink()
            print(f"  - ancien paquet retiré du dépôt : {vieux.name}")
        print("- publié dans le dossier du dépôt. Étapes suivantes : git add -A, commit, push sur main,")
        print("  puis installer depuis l'appli (« Mise à jour disponible ») et vérifier.")


if __name__ == "__main__":
    main()
