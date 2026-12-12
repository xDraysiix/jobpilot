"""Phase 2 : lettres, envoi, quotas, lecture des réponses — sans réseau."""
import email
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def env2(tmp_path, monkeypatch):
    from sqlmodel import create_engine

    import app.config as config
    import app.db as db
    import app.letters as letters
    import app.mailer as mailer
    import app.pipeline as pipeline
    import app.profile as profile

    monkeypatch.setattr(db, "engine", create_engine(f"sqlite:///{tmp_path / 't.db'}"))
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(profile, "PROFILE_PATH", tmp_path / "profile.json")
    monkeypatch.setattr(letters, "LETTERS_DIR", tmp_path)
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(mailer, "CV_PATH", cv)
    profile.save_profile({"identite": {"prenom": "Léa", "nom": "Test", "email": "v@test.fr"}, "cv_texte": "x" * 200,
                          "reponses_types": {}})
    config.save_settings({"EMAIL_ADDRESS": "v@gmail.com", "EMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
                          "SEND_WEEKDAYS_ONLY": "0", "SEND_HOURS": "00:00-23:59"})
    db.init_db()
    sent = []

    def fake_send(to, subject, body, attachments=(), in_reply_to=""):
        sent.append({"to": to, "subject": subject, "att": [Path(a).name for a in attachments], "irt": in_reply_to})
        return f"<msg{len(sent)}@gmail.com>"

    monkeypatch.setattr(mailer, "send_mail", fake_send)
    return db, pipeline, mailer, sent


LETTRE = ("J'ai découvert avec intérêt votre offre de comptable général. " * 6 + "\n\n"
          + "Chez ACME Compta, j'ai tenu l'ensemble de la comptabilité et réalisé la paie. " * 5 + "\n\n"
          + "Disponible immédiatement, je serais heureux d'échanger avec vous. Veuillez agréer mes salutations distinguées.")


def add_offer(db, **kw):
    base = dict(source="t", source_id=str(kw.get("id", 1)), dedup_key=f"k{datetime.now().timestamp()}{kw}",
                titre="Comptable général", entreprise="ACME", lieu="91 - EVRY", statut="En file", score=80)
    base.update(kw)
    with db.get_session() as s:
        o = db.Offer(**base)
        s.add(o)
        s.commit()
        s.refresh(o)
        return o.id


def gen(o):
    return {"objet": f"Candidature – {o.titre} – Léa Test", "email": "Bonjour, veuillez trouver ci-joint CV et lettre.",
            "lettre": LETTRE}


def test_settings_override_env():
    from app.config import env
    assert env("SMTP_HOST") == "smtp.gmail.com"  # défaut


def test_letters_and_auto_send(env2):
    db, pipeline, mailer, sent = env2
    a = add_offer(db, contact_email="rh@acme.fr", entreprise="ACME")
    b = add_offer(db, contact_email="", entreprise="Beta", score=90)
    assert pipeline.generate_letters(generator=gen) == 2
    with db.get_session() as s:
        oa, ob = s.get(db.Offer, a), s.get(db.Offer, b)
        assert Path(oa.lettre_pdf).exists() and oa.lettre_pdf.endswith(".pdf")
        assert ob.prochaine_action.startswith("Postuler sur le site")
    r = mailer.send_next()
    assert r["ok"], r
    assert sent[0]["to"] == "rh@acme.fr"
    assert sent[0]["att"][0].startswith("CV_") and sent[0]["att"][1].startswith("Lettre_motivation_")
    with db.get_session() as s:
        oa = s.get(db.Offer, a)
        assert oa.statut == "Postulé" and oa.message_id == "<msg1@gmail.com>"
    # l'offre sans e-mail n'est jamais envoyée automatiquement
    assert mailer.send_next()["message"] == "rien à envoyer"


def test_quota_and_ramp(env2):
    db, pipeline, mailer, sent = env2
    assert mailer.daily_quota() == 30
    with db.get_session() as s:
        s.add(db.MailLog(sens="envoye", type="candidature", date=datetime.now() - timedelta(days=15)))
        s.commit()
    assert mailer.daily_quota() == 70  # 2 semaines → 30 + 2×20
    with db.get_session() as s:
        for _ in range(70):
            s.add(db.MailLog(sens="envoye", type="candidature"))
        s.commit()
    ok, why = mailer.can_send()
    assert not ok and "quota" in why


def test_window(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    import app.config as config
    import app.mailer as mailer
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "s.json")
    config.save_settings({"SEND_HOURS": "08:30-18:30", "SEND_WEEKDAYS_ONLY": "1"})
    tz = ZoneInfo("Europe/Paris")
    assert mailer.in_send_window(datetime(2026, 12, 2, 10, 0, tzinfo=tz))       # mercredi 10h
    assert not mailer.in_send_window(datetime(2026, 12, 2, 20, 0, tzinfo=tz))   # 20h
    assert not mailer.in_send_window(datetime(2026, 12, 5, 10, 0, tzinfo=tz))   # samedi


def test_one_company_per_30_days(env2):
    db, pipeline, mailer, sent = env2
    add_offer(db, contact_email="rh@acme.fr", entreprise="ACME", statut="Postulé", date_candidature=datetime.now() - timedelta(days=3))
    b = add_offer(db, contact_email="rh@acme.fr", entreprise="ACME", titre="Comptable paie", lettre_pdf=__file__, lettre="x")
    r = mailer.send_application(b, force_window=True)
    assert not r["ok"] and "récemment" in r["message"]
    assert not sent


class FakeIMAP:
    def __init__(self, msgs):
        self.msgs = msgs

    def select(self, *a, **k):
        return "OK", [b"1"]

    def search(self, *a):
        return "OK", [" ".join(str(i + 1) for i in range(len(self.msgs))).encode()]

    def fetch(self, num, what):
        return "OK", [(b"1", self.msgs[int(num) - 1].as_bytes())]

    def logout(self):
        pass


def mk(frm, subject, body, irt=""):
    m = email.message.EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = frm, subject, f"<r{abs(hash(subject))}@x>"
    if irt:
        m["In-Reply-To"] = irt
    m.set_content(body)
    return m


def test_inbox_classification(env2, monkeypatch):
    db, pipeline, mailer, sent = env2
    a = add_offer(db, contact_email="rh@acme.fr", statut="Postulé", message_id="<msg1@gmail.com>", date_candidature=datetime.now())
    b = add_offer(db, contact_email="jobs@beta-compta.fr", entreprise="Beta", statut="Postulé", date_candidature=datetime.now())
    msgs = [mk("RH <rh@acme.fr>", "Re: Candidature", "Nous souhaitons vous rencontrer jeudi 10h.", "<msg1@gmail.com>"),
            mk("Marie <marie@beta-compta.fr>", "Votre candidature", "Nous ne donnerons pas suite."),
            mk("Newsletter <news@shop.com>", "Promo", "Soldes !")]
    monkeypatch.setattr(mailer, "_imap", lambda: FakeIMAP(msgs))
    calls = []

    def classifier(text):
        calls.append(text)
        if "rencontrer" in text:
            return {"categorie": "entretien", "resume": "Entretien jeudi 10h", "date_entretien": "", "action": "Confirmer"}
        return {"categorie": "refus", "resume": "Refus", "date_entretien": "", "action": ""}

    assert mailer.check_inbox(classifier=classifier) == 2
    assert len(calls) == 2  # la newsletter n'est jamais envoyée à Claude
    with db.get_session() as s:
        assert s.get(db.Offer, a).statut == "Entretien planifié"
        assert s.get(db.Offer, b).statut == "Refusé"
    assert mailer.check_inbox(classifier=classifier) == 0  # déjà traités


def test_followup(env2):
    db, pipeline, mailer, sent = env2
    a = add_offer(db, contact_email="rh@acme.fr", statut="Postulé", canal="E-mail", message_id="<m@x>",
                  email_objet="Candidature – Comptable", date_candidature=datetime.now() - timedelta(days=11))
    assert mailer.send_followups() == 1
    assert sent[0]["irt"] == "<m@x>" and sent[0]["subject"].startswith("Re: ")
    with db.get_session() as s:
        assert s.get(db.Offer, a).statut == "Relancé"
    assert mailer.send_followups() == 0


def test_migration_from_phase1(tmp_path, monkeypatch):
    from sqlmodel import create_engine

    import app.db as db
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE offer (id INTEGER PRIMARY KEY, source VARCHAR, source_id VARCHAR, dedup_key VARCHAR, titre VARCHAR, statut VARCHAR)")
    con.execute("INSERT INTO offer (source, source_id, dedup_key, titre, statut) VALUES ('t','1','k','Comptable','En file')")
    con.commit()
    con.close()
    monkeypatch.setattr(db, "engine", create_engine(f"sqlite:///{path}"))
    db.init_db()
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(offer)")}
    assert {"contact_email", "lettre", "message_id", "relance_le"} <= cols


def test_find_email():
    from app.connectors.base import find_email
    assert find_email("Envoyez CV à recrutement@cabinet-x.fr.") == "recrutement@cabinet-x.fr"
    assert find_email("contact: noreply@site.fr") == ""


def test_letter_quality_check():
    from app.letters import check

    class O: pass
    assert check(LETTRE, O()) == []
    assert check("Trop court.", O())
    assert any("compléter" in p for p in check(LETTRE + " [Nom du recruteur]", O()))


def test_short_letter_limits():
    from app import ft_apply
    ft_apply._name = lambda: "Léa Martin"
    O = lambda court, lettre: type("O", (), {"lettre_courte": court, "lettre": lettre})()
    assert ft_apply.short_letter(O("Court texte.", "")) == "Court texte."
    long1 = ft_apply.short_letter(O("", "Une phrase complète. " * 200))
    assert 600 < len(long1) <= 1450 and long1.endswith("Léa Martin")
    paras = ft_apply.short_letter(O("", ("Paragraphe de lettre assez long. " * 8 + "\n") * 10))
    assert len(paras) <= 1450


def test_spontaneous_enrich(env2):
    db, pipeline, mailer, sent = env2
    from app import spontaneous
    spontaneous.init()
    with db.get_session() as s:
        s.add(spontaneous.Company(siren="1", nom="CABINET DUPONT", ville="CRETEIL", departement="94", naf="69.20Z"))
        s.add(spontaneous.Company(siren="2", nom="SANS MAIL", ville="EVRY", departement="91", naf="69.20Z"))
        s.commit()
    finder = lambda c: ({"site": "https://dupont.fr", "email": "recrutement@dupont.fr", "page_source": "https://dupont.fr/contact"}
                        if c.siren == "1" else {"site": "https://x.fr", "email": ""})
    assert spontaneous.enrich(n=10, finder=finder) == 1
    with db.get_session() as s:
        o = s.exec(db.select(db.Offer).where(db.Offer.source == "spontanee")).one()
        assert o.contact_email == "recrutement@dupont.fr" and o.statut == "En file"
    assert spontaneous.enrich(n=10, finder=finder) == 0  # rien de nouveau
    assert not spontaneous.valid_email("noreply@x.fr", "") and spontaneous.valid_email("rh@cab.fr", "")


def test_ft_circuit_breaker(env2, monkeypatch):
    db, pipeline, mailer, sent = env2
    from app import ft_apply
    import app.config as config
    config.save_settings({"FT_IDENTIFIANT": "1", "FT_PASSWORD": "x", "FT_HOURS": "00:00-23:59"})
    add_offer(db, source="france_travail", mode_candidature="francetravail", lettre="L", entreprise="A1", source_id="217ABCD")
    monkeypatch.setattr(ft_apply, "telegram", lambda m: True)

    def boom(oid, dry_run=False):
        raise ft_apply.NeedsHuman("captcha")
    monkeypatch.setattr(ft_apply, "apply_offer", boom)
    assert ft_apply.apply_next()["message"] == "captcha"
    assert ft_apply.paused_until() is not None
    assert "pause" in ft_apply.apply_next()["message"]
    assert ft_apply.daily_quota() == 60


def test_quota_parsing_and_template_fallback():
    from datetime import datetime
    from types import SimpleNamespace as N
    from app import llm, letters
    llm._note_quota("You've hit your 5-hour limit · resets 6:10am (Europe/Paris)")
    t = llm.quota_blocked()
    assert t and t.hour == 6 and t.minute == 12
    llm._quota_until = None
    prof = {"identite": {"prenom": "Jean", "nom": "Dupont", "telephone": "06"}, "logiciels": ["Sage", "Cegid"],
            "experiences": [{"poste": "Assistant comptable", "entreprise": "ACME (Paris)",
                             "missions": ["Saisie des factures fournisseurs et clients", "Rapprochements bancaires mensuels",
                                          "Préparation des déclarations de TVA et des éléments de clôture"]},
                            {"poste": "Aide comptable", "entreprise": "Beta SARL",
                             "missions": ["Lettrage des comptes", "Relances clients"]}],
            "formations": [{"diplome": "BTS Comptabilité Gestion", "annee": "2024"}]}
    o = N(id=1, titre="Assistant comptable H/F", entreprise="ACME", source="france_travail")
    r = letters.template(o, prof)
    assert "assistant comptable" in r["lettre"] and "Rapprochements" not in r["lettre"] and len(r["lettre"]) > 300
    assert "poste d'assistant comptable" in r["lettre"] + r["email"]
    assert 600 < len(r["court"]) <= 1450 and "H/F" not in r["objet"]


def test_partner_offer_never_via_france_travail(env2, monkeypatch):
    db, pipeline, mailer, sent = env2
    from app import ft_apply
    import app.config as config
    config.save_settings({"FT_IDENTIFIANT": "1", "FT_PASSWORD": "x", "FT_HOURS": "00:00-23:59"})
    add_offer(db, source="france_travail", mode_candidature="francetravail", lettre="L", entreprise="P", source_id="9537221")
    monkeypatch.setattr(ft_apply, "apply_offer", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ne doit pas postuler")))
    assert ft_apply.apply_next()["message"] == "rien à envoyer"
