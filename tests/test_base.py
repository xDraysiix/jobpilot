"""Vérifications de base, bloquantes avant toute publication."""
import hashlib
import json
import re
import zipfile
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent


def test_import_app_main():
    import app.main  # noqa: F401  (la v67 avait planté au démarrage : ce test l'aurait bloquée)


def test_version_est_un_entier():
    from app.version import VERSION
    assert isinstance(VERSION, int) and VERSION > 0


def test_version_json_coherent_avec_le_zip():
    vj = json.loads((RACINE / "updates" / "version.json").read_text(encoding="utf-8"))
    n = int(vj["version"])
    z = RACINE / "updates" / f"JobPilot-maj-{n}.zip"
    assert z.exists(), f"{z.name} manque dans updates/"
    assert vj["url"].endswith(f"/updates/JobPilot-maj-{n}.zip")
    assert hashlib.sha256(z.read_bytes()).hexdigest() == vj["sha256"]
    assert vj.get("notes")


def test_code_pas_plus_ancien_que_la_version_publiee():
    from app.version import VERSION
    vj = json.loads((RACINE / "updates" / "version.json").read_text(encoding="utf-8"))
    assert VERSION >= int(vj["version"])


def test_zip_publie_reconnu_par_le_logiciel():
    from app import updater
    vj = json.loads((RACINE / "updates" / "version.json").read_text(encoding="utf-8"))
    assert updater._valid_zip(RACINE / "updates" / f"JobPilot-maj-{vj['version']}.zip")


def test_installeur_bat_en_fins_de_ligne_windows():
    data = (RACINE / "installeur" / "Installer JobPilot.bat").read_bytes()
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")


def test_aucune_donnee_perso_dans_le_depot():
    for nom in ("cv.pdf", "profile.json", "settings.json", "jobpilot.db"):
        assert not list((RACINE / "app").rglob(nom))
        assert not (RACINE / "donnees_initiales").exists()


def test_adresse_de_mise_a_jour():
    from app.config import DEFAULTS
    assert DEFAULTS["UPDATE_URL"] == "https://raw.githubusercontent.com/xDraysiix/jobpilot/main/updates/version.json"


def test_nsis_installe_au_bon_endroit():
    nsi = (RACINE / "installeur" / "jobpilot.nsi").read_text(encoding="utf-8")
    assert re.search(r'InstallDir "\$LOCALAPPDATA\\JobPilot"', nsi)
    assert "Installer JobPilot.bat" in nsi
