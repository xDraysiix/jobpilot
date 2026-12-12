"""Accès depuis le téléphone : seulement avec le code du QR code, et seulement le suivi + pause."""
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.db import init_db


@pytest.fixture
def phone(monkeypatch):
    init_db()
    vals = {"MOBILE_ACCESS": "1", "MOBILE_TOKEN": "secret-code-123"}
    real = config.env
    monkeypatch.setattr(main, "env", lambda k, d="": vals.get(k, real(k, d)))
    try:
        return TestClient(main.app, client=("192.168.1.20", 50000))
    except TypeError:
        pytest.skip("version de starlette sans option client")


def test_sans_code_refuse(phone):
    assert phone.get("/api/home").status_code == 403
    assert phone.get("/m?t=mauvais").status_code == 403


def test_avec_code_suivi_ok_mais_reglages_interdits(phone):
    r = phone.get("/m?t=secret-code-123")
    assert r.status_code == 200 and "JobPilot" in r.text
    assert phone.get("/api/home").status_code == 200          # cookie posé par la première visite
    assert phone.get("/api/settings").status_code == 403      # pas d'accès aux réglages
    assert phone.post("/api/update/install").status_code == 403
    assert phone.get("/api/offers/1").status_code == 403


def test_desactive_refuse(monkeypatch):
    vals = {"MOBILE_ACCESS": "0", "MOBILE_TOKEN": "secret-code-123"}
    real = config.env
    monkeypatch.setattr(main, "env", lambda k, d="": vals.get(k, real(k, d)))
    try:
        c = TestClient(main.app, client=("192.168.1.20", 50000))
    except TypeError:
        pytest.skip("version de starlette sans option client")
    assert c.get("/m?t=secret-code-123").status_code == 403


def test_code_par_entete_sans_cookie(phone):
    """Safari iPhone peut refuser le cookie : la page envoie le code dans l'en-tête X-JP-Token."""
    phone.cookies.clear()
    assert phone.get("/api/home").status_code == 403
    assert phone.get("/api/home", headers={"X-JP-Token": "secret-code-123"}).status_code == 200
    man = phone.get("/manifest.webmanifest?t=secret-code-123").json()
    assert man["start_url"] == "/m?t=secret-code-123"
