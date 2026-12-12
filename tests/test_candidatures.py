"""Onglet « Mes candidatures » : où chaque candidature est partie et sa réponse."""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlmodel import select

from app.db import MailLog, Offer, get_session, init_db
from app.main import _ou, app


def test_ou_libelle():
    assert _ou(Offer(source="x", source_id="1", titre="t", canal="France Travail")) == "France Travail"
    assert _ou(Offer(source="x", source_id="2", titre="t", canal="E-mail", contact_email="rh@a.fr")) == "E-mail → rh@a.fr"
    assert _ou(Offer(source="x", source_id="3", titre="t", canal="Site recruteur",
                     url_candidature="https://www.jobs.exemple.com/postuler/1")) == "Site jobs.exemple.com"


def test_vue_envoyees_avec_reponse():
    init_db()
    with get_session() as s:
        o = Offer(source="test", source_id="cand-test-1", titre="Comptable TEST-VUE", dedup_key="test-vue-1", statut="Refusé",
                  canal="E-mail", contact_email="rh@test.fr", date_candidature=datetime.now())
        s.add(o); s.commit(); s.refresh(o)
        s.add(MailLog(sens="recu", offer_id=o.id, categorie="refus", resume="Candidature non retenue"))
        s.commit(); oid = o.id
    try:
        c = TestClient(app)
        d = c.get("/api/offers", params={"vue": "envoyees", "q": "TEST-VUE"}).json()
        it = [x for x in d["items"] if x["id"] == oid][0]
        assert it["ou"] == "E-mail → rh@test.fr"
        assert it["reponse"]["resume"] == "Candidature non retenue"
        assert d["compteurs"]["envoyees"] >= 1
        assert not c.get("/api/offers", params={"vue": "attente", "q": "TEST-VUE"}).json()["items"]
    finally:
        with get_session() as s:
            for m in s.exec(select(MailLog).where(MailLog.offer_id == oid)).all():
                s.delete(m)
            s.delete(s.get(Offer, oid)); s.commit()
