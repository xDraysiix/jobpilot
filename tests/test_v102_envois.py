"""v102 : HelloWork « pas connecté » à tort, pause anti-robot affichée comme une déconnexion,
budget Claude gaspillé sur des sites qui n'aboutissent jamais, état des envois dans le rapport."""
import json
from datetime import datetime, timedelta

import pytest


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    from sqlmodel import create_engine

    import app.config as config
    import app.db as db
    import app.sites as sites
    monkeypatch.setattr(db, "engine", create_engine(f"sqlite:///{tmp_path / 't.db'}"))
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(sites, "STATS_PATH", tmp_path / "sites_stats.json")
    db.init_db()
    return config


def test_verification_hellowork_par_la_page_mes_candidatures():
    from app import site_apply as sa
    # connecté : HelloWork laisse ouvrir « Mes candidatures »
    assert sa._hw_espace_ok("https://www.hellowork.com/fr-fr/candidat/mes-candidatures.html", 0)
    # déconnecté : renvoi vers la page de connexion
    assert not sa._hw_espace_ok("https://www.hellowork.com/fr-fr/candidat/connexion-inscription.html"
                                "?ReturnUrl=%2Ffr-fr%2Fcandidat%2Fmes-candidatures.html#connexion", 0)
    assert not sa._hw_espace_ok("https://www.hellowork.com/fr-fr/candidat/mes-candidatures.html", 1)
    assert sa.HW_ESPACE.endswith("/candidat/mes-candidatures.html")


def test_pause_captcha_n_est_pas_une_deconnexion(cfg):
    from app import site_apply as sa
    sa._block_domain("hellowork.com", 3, why="captcha")
    raison, heure = sa.hw_pause()
    assert raison == "captcha" and len(heure) == 5
    sa._block_domain("meteojob.com", 12)
    assert sa.block_reasons() == {"hellowork.com": "captcha", "meteojob.com": "compte"}
    sa._unblock_domain("hellowork.com")
    assert sa.hw_pause() is None
    assert "hellowork.com" not in sa.block_reasons()


def test_accueil_et_comptes_selon_la_raison(cfg):
    from app import main, site_apply as sa
    sa._block_domain("hellowork.com", 3, why="captcha")
    etat = next(x for x in main.comptes() if x["key"] == "hellowork")["etat"]
    assert "anti-robot" in etat and "reprise automatique" in etat
    sa._block_domain("hellowork.com", 12, why="compte")
    etat = next(x for x in main.comptes() if x["key"] == "hellowork")["etat"]
    assert etat.startswith("à reconnecter")


def test_plus_de_claude_sur_un_site_sans_issue(cfg):
    from app import site_apply as sa, sites
    d = "hw-recruteur.com"
    for _ in range(5):
        sites.record("https://" + d + "/x", "unsupported")
        sites.note("https://" + d + "/x", "ia")
    assert not sa._sans_issue(d)  # un essai par semaine reste permis (au cas où le site a changé)
    assert sa._sans_issue(d)      # ensuite : plus de Claude pendant 7 jours
    data = json.loads(sites.STATS_PATH.read_text(encoding="utf-8"))
    data[d]["essai_ia"] = (datetime.now() - timedelta(days=8)).isoformat(timespec="minutes")
    sites.STATS_PATH.write_text(json.dumps(data), encoding="utf-8")
    assert not sa._sans_issue(d)
    # un site qui a déjà abouti n'est jamais concerné
    sites.record("https://ok.fr/x", "submitted")
    for _ in range(6):
        sites.record("https://ok.fr/x", "unsupported")
        sites.note("https://ok.fr/x", "ia")
    assert not sa._sans_issue("ok.fr")


def test_rapport_commence_par_l_etat_des_envois(cfg):
    from app import db, main, site_apply as sa
    with db.get_session() as s:
        s.add(db.Offer(titre="Comptable", entreprise="A", url="https://a.fr/1", source="t", source_id="1", dedup_key="a1", canal="France Travail",
                       statut="Postulé", date_candidature=datetime.now()))
        s.commit()
    sa._block_domain("hellowork.com", 3, why="captcha")
    txt = main.problemes_txt().body.decode("utf-8")
    assert txt.startswith("=== État des envois ===")
    assert "1 envoyées (France Travail 1)" in txt
    assert "hellowork.com jusqu'à" in txt and "(captcha)" in txt
    assert "File des sites" in txt
    assert "rapport de problèmes" in txt


def test_rapport_v103_canaux_et_claude_par_site(cfg, tmp_path, monkeypatch):
    from app import db, main, site_apply as sa
    monkeypatch.setattr(sa, "_IA_SITES", tmp_path / "claude_sites.json")
    sa.note_ia_site("michaelpage.fr")
    sa.note_ia_site("michaelpage.fr")
    sa.note_ia_site("app.beetween.com")
    assert sa.ia_sites_today() == {"michaelpage.fr": 2, "app.beetween.com": 1}
    with db.get_session() as s:
        s.add(db.Offer(titre="Comptable", entreprise="B", url="https://www.hellowork.com/fr-fr/emplois/1.html",
                       source="t", source_id="2", dedup_key="b2", canal="Site recruteur", statut="Postulé",
                       date_candidature=datetime.now()))
        s.add(db.Offer(titre="Paie", entreprise="C", url="https://c.fr/1", source="t", source_id="3", dedup_key="c3",
                       statut="En file", mode_candidature="email"))
        s.commit()
    txt = main.problemes_txt().body.decode("utf-8")
    assert "Claude aujourd'hui par site : michaelpage.fr 2, app.beetween.com 1" in txt
    assert "Envoyées sur les sites (7 j) : hellowork.com 1" in txt
    assert "HelloWork : dernière candidature envoyée le" in txt
    assert "France Travail :" in txt and "E-mails :" in txt
    assert "Offres en file par canal : email 1 — dont 1 sans lettre" in txt


def test_accueil_propose_de_debloquer_hellowork_soi_meme(cfg):
    from app import main, site_apply as sa
    sa._block_domain("hellowork.com", 3, why="captcha")
    todo = [t for t in main.home()["a_faire"] if t.get("action") == "compte:hellowork"]
    assert todo and "toi-même" in todo[0]["texte"] and todo[0]["bouton"] == "Ouvrir HelloWork"
