"""Version générique : fonctionnement sans IA, zone et métiers venant du questionnaire."""
from app import mailer, profile
from app.connectors.base import zone_info
from app.main import _required_words


def test_keyword_classify_entretien():
    r = mailer.keyword_classify("Bonjour, nous vous proposons un entretien le 08/12/2026 à 10h30 "
                                "sur Teams : https://teams.microsoft.com/l/meetup-join/abc")
    assert r["categorie"] == "entretien"
    assert "teams.microsoft.com" in r.get("lieu_ou_lien", "")


def test_keyword_classify_refus():
    r = mailer.keyword_classify("Nous sommes au regret de vous informer que votre candidature n'a pas été retenue.")
    assert r["categorie"] == "refus"


def test_parse_cv_text_sans_ia():
    txt = """Léa MARTIN
lea.martin@example.com 06 12 34 56 78 69003 Lyon
EXPÉRIENCES PROFESSIONNELLES
2021 - 2024 Aide-soignante, Clinique du Parc
Soins d'hygiène et de confort
Accompagnement des patients
FORMATION
2020 Diplôme d'État d'aide-soignant
"""
    p = profile.parse_cv_text(txt)
    assert p["identite"]["email"] == "lea.martin@example.com"
    assert p["experiences"]


def test_zone_et_mots_requis():
    z = zone_info({"zone": {"departements": ["69", "01"], "ville_reference": "Lyon"}})
    assert not z["is_idf"] and z["deps"] == ["69", "01"]
    assert zone_info({"zone": {"departements": [str(d) for d in (75, 77, 78, 91, 92, 93, 94, 95)]}})["is_idf"]
    mots = _required_words(["aide-soignante", "assistant comptable"])
    assert "soigna" in mots and "compta" in mots and "assistant" not in mots


def test_telephone_format_du_champ():
    from app.site_apply import _phone
    assert _phone("+33762123456", {}) == "0762123456"                       # format français par défaut
    assert _phone("+33 7 62 12 34 56", {"placeholder": "+33 6 12 34 56 78"}) == "+33762123456"
    assert _phone("+33762123456", {"placeholder": "+33", "near_country": True}) == "0762123456"  # indicatif à côté
    assert _phone("07 62 12 34 56", {"maxlength": 10}) == "0762123456"
