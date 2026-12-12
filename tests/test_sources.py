import json

from app.connectors.apec import offer_from
from app.connectors.hellowork import parse_offer, parse_search

SEARCH = '''<a data-analytics-values-param="{&quot;event&quot;:&quot;generic_product&quot;,&quot;product_data&quot;:[{&quot;product_id&quot;:&quot;86223867&quot;,&quot;product_response_type&quot;:&quot;ATS&quot;}]}"
   data-turbo="false"
   href="/fr-fr/emplois/86223867.html"
   title="Comptable Polyvalent H/F - GYRARD Groupe" class="x">'''

OFFER = '<script type="application/ld+json">' + json.dumps({
    "@context": "https://schema.org", "@type": "JobPosting", "title": "Comptable Général H/F",
    "description": "<p>Tenue de la comptabilité<br />Intérim de 6 mois</p>",
    "hiringOrganization": {"name": "A-LUXE"}, "employmentType": "FULL_TIME", "datePosted": "2026-12-04T10:00:00",
    "jobLocation": {"address": {"addressLocality": "Lognes", "postalCode": "77185"}},
    "baseSalary": {"value": {"minValue": 35000, "maxValue": 40000, "unitText": "YEAR"}}}) + '</script>'


def test_hellowork_parse():
    assert parse_search(SEARCH) == [("86223867", "Comptable Polyvalent H/F", "ATS")]
    o = parse_offer("86039797", OFFER)
    assert o.entreprise == "A-LUXE" and o.departement == "77" and o.contrat == "Intérim"
    assert o.extra["mode_candidature"] == "site" and "35000" in o.salaire
    assert "Tenue de la comptabilité" in o.description


def test_apec_offer():
    it = {"numeroOffre": "179867821W", "intitule": "Responsable comptable F/H", "nomCommercial": "ACME",
          "lieuTexte": "Paris 10 - 75", "typeContrat": 101888, "datePublication": "2026-12-06T12:58:50.000+0000"}
    o = offer_from(it, {"texteHtml": "<p>Écrire à rh@acme.fr</p>"})
    assert o.contrat == "CDI" and o.departement == "75" and o.contact_email == "rh@acme.fr"
    assert o.extra["mode_candidature"] == "email"


def test_rule_decide_form_and_announce():
    from app.site_apply import rule_decide
    info = {"identite": {"prenom": "Léa", "nom": "Martin", "email": "v@x.fr", "telephone": "06 41",
                         "ville": "75001 Paris"}, "lettre": "Madame, Monsieur", "salaire_offre": ""}
    form = {"text": "", "fields": [
        {"i": 0, "tag": "input", "type": "text", "label": "Prénom *", "required": True, "value": ""},
        {"i": 1, "tag": "input", "type": "text", "label": "Nom *", "required": True, "value": ""},
        {"i": 2, "tag": "input", "type": "email", "label": "Adresse e-mail", "required": True, "value": ""},
        {"i": 3, "tag": "input", "type": "file", "label": "CV", "required": True, "value": ""},
        {"i": 4, "tag": "textarea", "type": "textarea", "label": "Votre message", "required": False, "value": ""},
        {"i": 5, "tag": "input", "type": "checkbox", "label": "J'accepte la politique de confidentialité", "required": True, "checked": False},
        {"i": 6, "tag": "input", "type": "checkbox", "label": "Recevoir la newsletter", "required": False, "checked": False},
        {"i": 7, "tag": "button", "type": "submit", "label": "Envoyer ma candidature"}]}
    res = rule_decide(form, info)
    acts = {(a["i"], a["action"]) for a in res["actions"]}
    assert {(0, "fill"), (1, "fill"), (2, "fill"), (3, "upload_cv"), (4, "fill"), (5, "check"), (7, "click")} <= acts
    assert (6, "check") not in acts
    annonce = {"text": "", "fields": [{"i": 0, "tag": "a", "type": "", "label": "Postuler", "href": "https://x"}]}
    assert rule_decide(annonce, info)["actions"][0]["action"] == "click"
    compte = {"text": "", "fields": [{"i": 0, "tag": "input", "type": "checkbox", "required": True,
                                      "label": "J'accepte de créer un compte Hellowork", "checked": False}]}
    assert rule_decide(compte, info)["status"] == "need_account"
    inconnu = {"text": "", "fields": [{"i": 0, "tag": "input", "type": "text", "label": "Numéro de permis", "required": True, "value": ""},
                                      {"i": 1, "tag": "button", "type": "submit", "label": "Envoyer"}]}
    assert rule_decide(inconnu, info) is None
