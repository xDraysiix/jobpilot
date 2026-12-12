"""Tests sans réseau : connecteur simulé + scoring simulé."""
import importlib
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    from sqlmodel import create_engine

    import app.db as db
    import app.pipeline as pipeline
    import app.profile as profile

    monkeypatch.setattr(db, "engine", create_engine(f"sqlite:///{tmp_path / 'test.db'}"))
    monkeypatch.setattr(profile, "PROFILE_PATH", tmp_path / "profile.json")
    # Critères de test fixes : le config/criteria.yaml du dépôt est vide (rempli au premier lancement)
    from app.config import load_criteria
    criteres = dict(load_criteria(), titres={"N1": ["comptable"], "N2": ["gestionnaire de paie"]},
                    mots_intitule_requis=["comptab", "paie"])
    monkeypatch.setattr(pipeline, "load_criteria", lambda: criteres)
    db.init_db()
    return db, pipeline


class FakeConnector:
    name = "fake"

    def enabled(self):
        return True

    def search(self, criteria, days):
        from app.connectors.base import RawOffer
        yield RawOffer("fake", "1", "Comptable général H/F", "ACME BTP", "91 - EVRY", "91", "CDI", url="http://x/1",
                       description="Tenue comptable, TVA, clôture.", date_publication=datetime.now())
        yield RawOffer("fake", "2", "Comptable Général (H/F)", "Acme BTP", "91 - Évry", "91", "CDI")  # doublon
        yield RawOffer("fake", "3", "Commercial terrain", "Vendeurs SA", "75 - PARIS", "75", "CDI")
        yield RawOffer("fake", "4", "Gestionnaire de paie", "Paie & Co", "92 - NANTERRE", "92", "CDD",
                       description="Poste en télétravail complet")


def test_collect_dedup_prefilter(app_env):
    db, pipeline = app_env
    run = pipeline.collect(days=1, connectors=[FakeConnector()])
    assert run.trouvees == 4
    assert run.nouvelles == 3  # doublon retiré
    with db.get_session() as s:
        offers = {o.source_id: o for o in s.exec(db.select(db.Offer)).all()}
    assert offers["3"].statut == "Ignorée"
    assert offers["1"].statut == "Trouvée"


def test_scoring_and_status(app_env):
    db, pipeline = app_env
    pipeline.collect(days=1, connectors=[FakeConnector()])

    def scorer(o):
        if "paie" in o.titre.lower():
            return {"score": 60, "niveau": "N2", "contrat": "CDD", "justification": "ok", "bloquant": False}
        return {"score": 82, "niveau": "N1", "contrat": "CDI", "justification": "très bon", "bloquant": False,
                "points_forts": ["paie TESE"], "red_flags": []}

    scored, queued = pipeline.score_pending(scorer=scorer)
    assert scored == 2 and queued == 1
    with db.get_session() as s:
        by_id = {o.source_id: o for o in s.exec(db.select(db.Offer)).all()}
    assert by_id["1"].statut == "En file"
    assert by_id["4"].statut == "À valider"  # 60 >= 65-10


def test_full_remote_detection():
    from app.connectors.base import is_full_remote
    assert is_full_remote("Poste en 100% télétravail")
    assert is_full_remote("télétravail complet possible")
    assert not is_full_remote("2 jours de télétravail par semaine")


def test_parse_json():
    from app.llm import parse_json
    assert parse_json('Voici :\n```json\n{"score": 70}\n```') == {"score": 70}


def test_batch_scoring(app_env, monkeypatch):
    db, pipeline = app_env
    import app.profile as profile
    import app.scoring as scoring
    profile.save_profile({"cv_texte": "x" * 300, "reponses_types": {}})
    pipeline.collect(days=1, connectors=[FakeConnector()])
    calls = []

    def fake_ask_json(system, user, model, max_tokens):
        calls.append(user)
        n = user.count('"n":')
        return {"resultats": [{"n": i, "score": 90, "niveau": "N1", "contrat": "CDI", "justification": "ok",
                               "bloquant": False} for i in range(n)]}

    monkeypatch.setattr(scoring, "ask_json", fake_ask_json)
    import app.config as config
    monkeypatch.setattr(config, "load_settings", lambda: {"SKIP_SCORING": "0"})
    scored, queued = pipeline.score_pending()
    assert scored == 2 and queued == 2 and len(calls) == 1  # un seul appel pour tout le lot


def test_skip_scoring(app_env, monkeypatch):
    db, pipeline = app_env
    import app.config as config
    monkeypatch.setattr(config, "load_settings", lambda: {"SKIP_SCORING": "1"})
    pipeline.collect(days=1, connectors=[FakeConnector()])
    scored, queued = pipeline.score_pending()
    assert queued == 2  # les 2 offres comptables, la commerciale reste ignorée
    with db.get_session() as s:
        st = sorted(o.statut for o in s.exec(db.select(db.Offer)).all())
    assert st == ["En file", "En file", "Ignorée"]
