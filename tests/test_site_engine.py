"""Moteur de candidature sur sites : tests sur des pages locales (aucun site réel contacté)."""
import functools
import http.server
import threading
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")

from app import ft_apply, site_apply  # noqa: E402
from app.db import Offer, get_session, init_db  # noqa: E402

FIX = Path(__file__).parent / "fixtures_sites"


@pytest.fixture(scope="module")
def server():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIX))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def chromium(monkeypatch, tmp_path):
    def launch(p, *a):
        return p.chromium.launch_persistent_context(str(tmp_path / "prof"), headless=True)
    monkeypatch.setattr(ft_apply, "_launch", launch)
    monkeypatch.setattr(site_apply, "PROOFS", tmp_path / "preuves")
    monkeypatch.setattr(site_apply.sites, "STATS_PATH", tmp_path / "stats.json")
    from app import bugs
    monkeypatch.setattr(bugs, "PATH", tmp_path / "problemes.json")
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr(site_apply, "CV_PATH", cv)
    from app import profile
    monkeypatch.setattr(profile, "load_profile", lambda: {"identite": {
        "prenom": "Léa", "nom": "Martin", "email": "lea@example.com", "telephone": "06 12 34 56 78", "ville": "69003 Lyon"}})


def _offer(url):
    init_db()
    with get_session() as s:
        o = Offer(source="test", source_id=url, dedup_key="test|" + url, titre="Comptable", entreprise="Test SA",
                  url=url, url_candidature=url, mode_candidature="site", statut="En file", lettre="Madame, Monsieur, ...")
        s.add(o)
        s.commit()
        s.refresh(o)
        return o.id


def _cleanup(oid):
    with get_session() as s:
        o = s.get(Offer, oid)
        if o:
            s.delete(o)
            s.commit()


def test_redirection_relais_puis_envoi(server):
    oid = _offer(server + "/redir.html")
    try:
        r = site_apply.apply_offer(oid)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_formulaire_refuse_par_le_site(server):
    oid = _offer(server + "/form_err.html")
    try:
        r = site_apply.apply_offer(oid)
        assert r["resultat"] == "rejected", r
        assert "téléphone est invalide" in r["message"]
    finally:
        _cleanup(oid)


def test_simulation_donne_un_diagnostic(server):
    oid = _offer(server + "/form_ok.html")
    try:
        r = site_apply.apply_offer(oid, dry_run=True)
        assert r["status"] == "simulation"
        assert any(f["label"] == "Nom" and f["value"] for f in r["diagnostic"]["champs"])
    finally:
        _cleanup(oid)


def test_sans_ia_annonce_choix_cv_etapes_questions(server):
    """Annonce avec newsletter → « Postuler » → « avec mon CV » → 2 étapes avec questions fermées : sans Claude."""
    oid = _offer(server + "/annonce.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_tuile_postuler_avec_mon_cv(server):
    oid = _offer(server + "/tuile.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


@pytest.mark.parametrize("page", ["form_jepostule.html", "form_ok.html", "annonce.html", "tuile.html", "confirm.html"])
def test_simulation_n_envoie_jamais(server, page):
    """En simulation, aucun bouton d'envoi n'est cliqué, quel que soit son libellé."""
    oid = _offer(server + "/" + page)
    try:
        r = site_apply.apply_offer(oid, dry_run=True, sans_ia=True)
        assert r["status"] != "submitted", r
    finally:
        _cleanup(oid)


def test_fenetre_de_confirmation(server):
    """MyTalentPlug : « Envoyer ma candidature » ouvre « Confirmer ? [Annuler] [Envoyer] »."""
    oid = _offer(server + "/confirm.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_confirmation_dans_un_bandeau_d_alerte(server):
    """Une confirmation affichée dans un bandeau « alerte » n'est pas une erreur."""
    oid = _offer(server + "/toast.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_code_de_verification_par_email(server, monkeypatch):
    """hw-recruteur : après « Postuler », le site envoie un code par e-mail ; JobPilot le lit et le saisit."""
    from app import mailer
    monkeypatch.setattr(mailer, "wait_for_code", lambda since, timeout=150, hints=(): "123456")
    oid = _offer(server + "/otp.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_code_en_simulation_n_envoie_pas(server):
    oid = _offer(server + "/otp.html")
    try:
        r = site_apply.apply_offer(oid, dry_run=True, sans_ia=True)
        assert r["status"] != "submitted", r
    finally:
        _cleanup(oid)


def test_michael_page_email_puis_suivant(server):
    """Tuile « Postuler avec mon CV » → e-mail seul + « Suivant » → formulaire → envoi (sans boucler)."""
    oid = _offer(server + "/mpage.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)


def test_recette_apprise_puis_rejouee_sans_ia(server, monkeypatch, tmp_path):
    """1re fois : Claude répond à la question inconnue ; 2e fois : la recette suffit, sans Claude."""
    import json as _json
    from app import llm, recipes
    monkeypatch.setattr(recipes, "PATH", tmp_path / "recettes.json")
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "quota_blocked", lambda: None)
    monkeypatch.setattr(site_apply, "budget_ok", lambda *a: True)
    monkeypatch.setattr(site_apply, "note_call", lambda *a: None)

    def fake_ai(system, user, model=None, max_tokens=0):
        st = _json.loads(user.split("\n", 1)[1])
        acts = []
        for f in st["fields"]:
            lab = (f.get("label") or "").lower()
            if "bulletins" in lab:
                acts.append({"i": f["i"], "action": "fill", "value": "150"})
            elif f.get("type") == "file":
                acts.append({"i": f["i"], "action": "upload_cv"})
            elif "prénom" in lab:
                acts.append({"i": f["i"], "action": "fill", "value": "Léa"})
            elif lab == "nom":
                acts.append({"i": f["i"], "action": "fill", "value": "Martin"})
            elif "mail" in lab:
                acts.append({"i": f["i"], "action": "fill", "value": "lea@example.com"})
            elif "envoyer" in lab:
                acts.append({"i": f["i"], "action": "click"})
        return {"status": "continue", "raison": "ia", "actions": acts}
    monkeypatch.setattr(site_apply, "ask_json", fake_ai)
    oid = _offer(server + "/logiciel.html")
    try:
        assert site_apply.apply_offer(oid)["resultat"] == "submitted"
    finally:
        _cleanup(oid)
    rec = recipes.load()["127.0.0.1"]
    assert rec["fill"] and "lea" not in _json.dumps(rec).lower()
    oid = _offer(server + "/logiciel.html")
    try:
        r = site_apply.apply_offer(oid, sans_ia=True)
        assert r["resultat"] == "submitted", r
    finally:
        _cleanup(oid)
