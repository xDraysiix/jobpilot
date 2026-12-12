import zipfile

from app import updater


def _zip(path, ok=True):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("JobPilot/Installer JobPilot.bat" if ok else "JobPilot/autre.txt", "echo")


def test_detecte_maj_plus_recente(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "_folders", lambda: [tmp_path])
    monkeypatch.setattr(updater, "VERSION", 40)
    _zip(tmp_path / "JobPilot-maj-39.zip")
    assert updater.local_update() is None
    _zip(tmp_path / "JobPilot-maj-42.zip")
    _zip(tmp_path / "JobPilot-maj-43.zip", ok=False)  # pas une vraie mise à jour : ignorée
    up = updater.local_update()
    assert up["version"] == 42
    (tmp_path / "JobPilot-maj-43.zip").unlink()
    assert updater.local_update()["version"] == 42


def test_version_qui_a_echoue_n_est_plus_proposee(tmp_path, monkeypatch):
    from app import config
    monkeypatch.setattr(updater, "_folders", lambda: [tmp_path])
    monkeypatch.setattr(updater, "VERSION", 40)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _zip(tmp_path / "JobPilot-maj-41.zip")
    assert updater.local_update()["version"] == 41
    (tmp_path / "maj_echouee.txt").write_text("VERSION = 41\n", encoding="utf-8")
    assert updater.local_update() is None
