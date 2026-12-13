"""Corrections de l'audit : rattachement des réponses, e-mails non distribués, sources HelloWork/Meteojob."""
from datetime import datetime, timedelta
from email.message import EmailMessage

from app import mailer
from app.connectors import hellowork, meteojob
from app.db import Offer


def _msg(frm, subject, body):
    m = EmailMessage()
    m["From"], m["Subject"] = frm, subject
    m.set_content(body)
    return m


def _o(i, ent, email="", days=0):
    return Offer(id=i, source="x", source_id=str(i), dedup_key=str(i), titre="Comptable", entreprise=ent,
                 contact_email=email, date_candidature=datetime.now() - timedelta(days=days))


def test_nom_courant_merci_ne_rattache_pas():
    offers = [_o(1, "Merci", "eshop@merci.paris"), _o(2, "Green Energy Service")]
    m = _msg("HelloWork <noreply@hellowork.com>", "Merci pour votre candidature",
             "Green Energy Service accuse réception de votre candidature.")
    assert mailer.match_offer(m, offers).id == 2


def test_alerte_ignoree():
    offers = [_o(1, "Lynx RH")]
    m = _msg("Meteojob <alerte@meteojob.com>", "Plus de 20 nouvelles offres correspondent à vos critères",
             "Lynx RH recrute un comptable")
    assert mailer.match_offer(m, offers) is None


def test_bounce_rattache_et_classe():
    offers = [_o(1, "Superga", "contact@supergabeauty.com"), _o(2, "Autre", "rh@autre.fr")]
    m = _msg("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification (Failure)",
             "Your message wasn't delivered to contact@supergabeauty.com because the address couldn't be found.")
    assert mailer.is_bounce(m)
    assert mailer.match_offer(m, offers).id == 1
    assert mailer.CATEGORY_STATUS["non_distribue"] == "Échec envoi"


def test_accuse_reception_conditionnel_pas_entretien():
    r = mailer.keyword_classify("Merci pour votre candidature, nous l'avons bien reçue. Si votre profil est retenu, "
                                "nous vous proposerons un entretien.")
    assert r["categorie"] == "accuse_reception"
    r = mailer.keyword_classify("En cas de suite favorable, nous reviendrons vers vous. Merci pour votre candidature.")
    assert r["categorie"] == "accuse_reception"


def test_hellowork_ld_json_encode():
    html = ('<script type="application/ld&#x2B;json">{"@type":"BreadcrumbList"}</script>'
            '<script type="application/ld&#x2B;json">{"@context":"https://schema.org","@type":"JobPosting",'
            '"title":"Comptable H/F","description":"<p>Saisie</p>","hiringOrganization":{"name":"Inter"},'
            '"jobLocation":{"address":{"postalCode":"91310","addressLocality":"Longpont"}},'
            '"employmentType":"FULL_TIME","datePosted":"2026-12-10T10:00:00"}</script>')
    o = hellowork.parse_offer("83152469", html)
    assert o and o.entreprise == "Inter" and o.departement == "91" and o.source == "hellowork"


def test_meteojob_parse():
    html = ('<a href="/jobs/58635770">x</a><a href="/jobs/58635770">y</a><a href="/jobs/1">z</a>'
            '<script id="cc-microdata-jobposting" type="application/ld+json" data-id="58635770">{"@type":"JobPosting","title":"Comptable H/F",'
            '"description":"Poste &#224; Paris","hiringOrganization":{"name":"Crit"},"jobLocationType":"TELECOMMUTE",'
            '"jobLocation":{"address":{"postalCode":"75000","addressLocality":"Paris"}},"employmentType":"FULL_TIME",'
            '"datePosted":"2026-12-11T19:18:27.386Z"}</script>')
    assert meteojob.parse_search(html) == ["58635770", "1"]
    o = meteojob.parse_offer("58635770", html)
    assert o.entreprise == "Crit" and o.url.endswith("/jobs/58635770") and not o.teletravail
    assert "à Paris" in o.description


def test_liste_des_problemes(tmp_path, monkeypatch):
    from app import bugs
    monkeypatch.setattr(bugs, "PATH", tmp_path / "pb.json")
    bugs.record("candidature_site", "rejected — champ 12 invalide", site="exemple.fr", offer_id=1)
    bugs.record("candidature_site", "rejected — champ 13 invalide", site="exemple.fr", offer_id=2)
    bugs.record("tache", "KeyError : 'x'", site="mailer.check_inbox")
    items = bugs.listing()
    assert len(items) == 2 and next(i for i in items if i["type"] == "candidature_site")["nb"] == 2
    assert "exemple.fr" in bugs.report()


def test_salaire_facultatif_vide_obligatoire_bas():
    from app.site_apply import _value_for
    info = {"identite": {}, "profil": {}, "salaire_offre": "40 000 - 50 000 € / an"}
    assert _value_for("prétentions salariales", {"type": "text"}, info) is None
    assert _value_for("prétentions salariales", {"type": "text", "required": True}, info) == "À négocier"
    assert _value_for("salaire souhaité", {"type": "number", "required": True}, info) == "40000"


def test_nom_pas_une_rubrique():
    from app.profile import _guess_name
    assert _guess_name(["EXPÉRIENCE PROFESSIONNELLE", "Jean DUPONT", "Comptable"], "jean.dupont@x.fr") == ("Jean", "Dupont")
    assert _guess_name(["Expérience professionnelle", "MARTIN Léa"], "") == ("Léa", "Martin")


def test_regle_entreprise_deja_contactee():
    from app.dedup import is_agency, masked
    assert masked("Enseigne non disponible") and masked("") and not masked("Intermarché")
    assert is_agency("Michael Page") and is_agency("WINSEARCH - PARIS AEC") and is_agency("Randstad professional")
    assert not is_agency("Intermarché") and not is_agency("SMABTP")


def test_meteojob_titres_liste():
    html = ('<a _ngcontent-x class="cc-job-offer-list-item__link" href="/jobs/58635770">Comptable H/F</a>'
            '<a href="/jobs/2">Chef de rang &amp; serveur</a>')
    assert meteojob.parse_titles(html) == {"58635770": "Comptable H/F", "2": "Chef de rang & serveur"}


def test_meteojob_dates():
    t = '{"content":[{"score":4.3,"temperature":4.3,"id":"58635770","lastModification":"2026-12-11T19:18:27.388Z","publicationDate":"2026-12-11T19:18:27.386Z"}]}'
    assert meteojob.parse_dates(t)["58635770"].day == 11


def test_prevision_besoin_claude(tmp_path, monkeypatch):
    from app import recipes, sites
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "s.json")
    monkeypatch.setattr(recipes, "PATH", tmp_path / "r.json")
    for _ in range(2):
        sites.note("https://relais.fr/o/1", "vers", "ats-difficile.com")
        sites.record("https://ats-difficile.com/x", "quota")
    assert sites.likely_needs_ai("https://relais.fr/o/2")
    assert not sites.likely_needs_ai("https://inconnu.fr/o")
    recipes.learn([{"d": "ats-difficile.com", "act": "click", "key": "envoyer", "type": "", "value": ""}])
    assert not sites.likely_needs_ai("https://relais.fr/o/2")


def test_controle_de_nuit(tmp_path, monkeypatch):
    from app import bugs, health, sites
    import app.connectors as conns
    from app.connectors.base import RawOffer
    monkeypatch.setattr(bugs, "PATH", tmp_path / "pb.json")
    monkeypatch.setattr(health, "PATH", tmp_path / "sante.json")
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "st.json")
    monkeypatch.setattr(health, "load_criteria", lambda: {"titres": {"N1": ["comptable"]}, "zone": {}})

    class Bon:
        name = "bon"
        def enabled(self): return True
        def search(self, c, d):
            yield RawOffer(source="bon", source_id="1", titre="Comptable", entreprise="X", lieu="", departement="",
                           contrat="", salaire="", url="", description="", date_publication=None, teletravail=False,
                           contact_email="", extra={})

    class Casse(Bon):
        name = "casse"
        def search(self, c, d):
            return iter(())
    monkeypatch.setattr(conns, "all_connectors", lambda: [Bon(), Casse()])
    r = health.nightly()
    assert not r["ok"] and [x["ok"] for x in r["sources"]] == [True, False]
    assert any("casse" in i["message"] for i in bugs.listing())
    assert health.last()["date"]


def test_entretien_ics_et_cv_adapte(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import cvs
    from app.db import MailLog, get_session, init_db
    from app.main import _parse_quand, app
    assert _parse_quand("12/12/2026 10:30").hour == 10 and _parse_quand("rien") is None
    init_db()
    with get_session() as s:
        m = MailLog(sens="recu", categorie="entretien", entretien_le="15/12/2026 14:00", resume="Entretien Teams",
                    lien="https://teams.microsoft.com/x")
        s.add(m); s.commit(); s.refresh(m); mid = m.id
    try:
        r = TestClient(app).get(f"/api/entretiens/{mid}.ics")
        assert r.status_code == 200 and "DTSTART;TZID=Europe/Paris:20261215T140000" in r.text
    finally:
        with get_session() as s:
            s.delete(s.get(MailLog, mid)); s.commit()
    monkeypatch.setattr(cvs, "DIR", tmp_path)
    base = tmp_path / "base.pdf"
    assert cvs.cv_for("Gestionnaire de paie H/F", base) == base
    (tmp_path / "paie.pdf").write_bytes(b"%PDF-1.4 x")  # ancien CV adapté (v100) : repris tout seul
    assert cvs.cv_for("Gestionnaire de paie H/F", base).name == "paie.pdf"
    assert cvs.cv_for("Comptable général", base) == base


def test_choix_de_l_offre_la_plus_recente(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from app import mailer, recipes, site_apply, sites
    from app.db import Offer, get_session, init_db
    init_db()
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "st.json")
    monkeypatch.setattr(recipes, "PATH", tmp_path / "r.json")
    monkeypatch.setattr(mailer, "in_send_window", lambda *a, **k: True)
    monkeypatch.setattr(site_apply, "sent_today", lambda: 0)
    monkeypatch.setattr(site_apply, "blocked_domains", lambda: {})
    monkeypatch.setattr(site_apply, "skipped_domains", lambda: [])
    picked = []
    monkeypatch.setattr(site_apply, "apply_offer", lambda oid, **k: picked.append(oid) or {"ok": True, "status": "submitted"})
    site_apply._tried.clear(); site_apply._last_dom.clear()
    ids = []
    with get_session() as s:
        for i, days in enumerate((20, 0)):  # 0 = publiée aujourd'hui
            o = Offer(source="t", source_id=f"fresh{i}", dedup_key=f"fresh{i}", titre="Comptable", entreprise=f"Ent{i}",
                      url=f"https://site{i}.example/o", url_candidature=f"https://site{i}.example/o", mode_candidature="site",
                      statut="En file", lettre="x", score=90 if i == 0 else 10,
                      date_publication=datetime.now() - timedelta(days=days))
            s.add(o); s.commit(); s.refresh(o); ids.append(o.id)
    try:
        site_apply._apply_one()
        assert picked and picked[0] == ids[1]  # la plus récente d'abord, même avec un score plus bas
    finally:
        with get_session() as s:
            for i in ids:
                s.delete(s.get(Offer, i))
            s.commit()


def test_sauvegarde_et_restauration(tmp_path, monkeypatch):
    import sqlite3
    from app import db
    base = tmp_path / "jobpilot.db"
    c = sqlite3.connect(base); c.execute("create table t(x)"); c.execute("insert into t values (1)"); c.commit(); c.close()
    monkeypatch.setattr(db, "DB_PATH", base)
    monkeypatch.setattr(db, "BACKUP_DIR", tmp_path / "sauvegardes")
    monkeypatch.setattr(db, "RESTORE_PENDING", tmp_path / "restauration_en_attente.db")
    nom = db.backup_now()
    assert db.backups()[0]["nom"] == nom
    c = sqlite3.connect(base); c.execute("insert into t values (2)"); c.commit(); c.close()
    import shutil
    shutil.copyfile(tmp_path / "sauvegardes" / nom, db.RESTORE_PENDING)
    assert db.apply_pending_restore()
    c = sqlite3.connect(base); n = c.execute("select count(*) from t").fetchone()[0]; c.close()
    assert n == 1 and any(p.name.startswith("avant-restauration") for p in (tmp_path / "sauvegardes").iterdir())


def test_mot_exclu_entre_parentheses():
    from app.scoring import prefilter
    c = {"mots_exclus": ["expertise"]}
    assert not prefilter("GESTIONNAIRE PAIE ITINÉRANT (EXPERTISE PAIE/DSN) (H/F)", "", c)[0]
    assert prefilter("Comptable (H/F)", "", c)[0]


def test_destination_habituelle_et_site_sans_espoir(tmp_path, monkeypatch):
    from app import sites
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "s.json")
    for _ in range(3):
        sites.note("https://relais.fr/o", "vers", "collective.work")
        sites.record("https://collective.work/x", "captcha")
    assert sites.usual_destination("https://relais.fr/o") == "collective.work"
    assert sites.hopeless("collective.work")
    # HelloWork renvoie parfois ailleurs, mais surtout pas : pas de destination « habituelle »
    for _ in range(10):
        sites.record("https://www.hellowork.com/o", "submitted")
    sites.note("https://www.hellowork.com/o", "vers", "collective.work")
    assert sites.usual_destination("https://www.hellowork.com/o") == ""


def test_destination_par_employeur(tmp_path, monkeypatch):
    from app import sites
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "s.json")
    sites.note_employer("Ministère de l'Économie", "choisirleservicepublic.gouv.fr")
    assert sites.employer_destination("MINISTÈRE DE L'ÉCONOMIE") == "choisirleservicepublic.gouv.fr"
    assert sites.employer_destination("Autre") == ""


def test_statuts_espace_france_travail():
    from datetime import datetime
    from pathlib import Path
    from playwright.sync_api import sync_playwright
    from app import ft_apply
    from app.db import MailLog, Offer, get_session, init_db
    from sqlmodel import select
    html = (Path(__file__).parent / "fixtures_sites" / "ft_candidatures.html").read_text(encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_content(html)
        items = pg.eval_on_selector_all("li.candidature", ft_apply._FT_LIST_JS)
        b.close()
    assert items[0]["titre"] == "Gestionnaire de paie (H/F)" and items[1]["etat"] == "CANDIDATURE NON RETENUE"
    assert ft_apply.parse_ft_date(items[1]["description"]) == datetime(2026, 12, 7, 3, 10)
    init_db()
    with get_session() as s:
        o = Offer(source="france_travail", source_id="FTSYNC1", dedup_key="ftsync1", titre="Comptable unique (H/F)",
                  entreprise="BATI SARL", statut="Postulé", canal="France Travail", date_candidature=datetime(2026, 12, 7, 3, 9))
        s.add(o); s.commit(); s.refresh(o); oid = o.id
    try:
        r = ft_apply.apply_ft_states(items)
        assert r["nouvelles"] == 1
        assert ft_apply.apply_ft_states(items)["nouvelles"] == 0  # pas de doublon
        with get_session() as s:
            assert s.get(Offer, oid).statut == "Refusé"
    finally:
        with get_session() as s:
            for m in s.exec(select(MailLog).where(MailLog.offer_id == oid)).all():
                s.delete(m)
            s.delete(s.get(Offer, oid)); s.commit()


def test_parmi_les_recentes_la_plus_recente_d_abord(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from app import mailer, recipes, site_apply, sites
    from app.db import Offer, get_session, init_db
    init_db()
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "st.json")
    monkeypatch.setattr(recipes, "PATH", tmp_path / "r.json")
    monkeypatch.setattr(mailer, "in_send_window", lambda *a, **k: True)
    monkeypatch.setattr(site_apply, "sent_today", lambda: 0)
    monkeypatch.setattr(site_apply, "blocked_domains", lambda: {})
    monkeypatch.setattr(site_apply, "skipped_domains", lambda: [])
    for i in range(3):  # le site 0 a déjà abouti souvent : avant, il passait devant
        sites.record("https://a0.example/x", "submitted")
    picked = []
    monkeypatch.setattr(site_apply, "apply_offer", lambda oid, **k: picked.append(oid) or {"ok": True})
    site_apply._tried.clear(); site_apply._last_dom.clear()
    ids = []
    with get_session() as s:
        for i, hours in enumerate((26, 3)):
            o = Offer(source="t", source_id=f"rec{i}", dedup_key=f"rec{i}", titre="Comptable", entreprise=f"Rec{i}",
                      url=f"https://a{i}.example/o", url_candidature=f"https://a{i}.example/o", mode_candidature="site",
                      statut="En file", lettre="x", score=50, date_publication=datetime.now() - timedelta(hours=hours))
            s.add(o); s.commit(); s.refresh(o); ids.append(o.id)
    try:
        site_apply._apply_one()
        assert picked[0] == ids[1]
    finally:
        with get_session() as s:
            for i in ids:
                s.delete(s.get(Offer, i))
            s.commit()
