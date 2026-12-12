"""Connecteur du site public France Travail, testé sur des extraits réels des pages."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.connectors.france_travail_public import (contract_label, offer_from_json, parse_contact,
                                                  parse_search)

SEARCH_HTML = '''<li data-id-offre="217HGBM" class="result"><a id="pagelink" class="media with-fav" role="button" href="/offres/recherche/detail/217HGBM"><div class="media-body"><h2 data-intitule-offre="217HGBM" class="t4 media-heading"><span class="media-heading-title">Comptable général (H/F)</span></h2><p translate="no" class="subtext">
ABIL RESSOURCES
&nbsp;-&nbsp;<span>94 - Vincennes</span></p></div></a></li>
<li data-id-offre="217HGBJ" class="result"><a id="pagelink_0" class="media with-fav" role="button" href="/offres/recherche/detail/217HGBJ"><div class="media-body"><h2 data-intitule-offre="217HGBJ" class="t4 media-heading"><span class="media-heading-title">Comptable clients H/F</span></h2></div></a></li>'''

CONTACT_SITE = json.dumps({"_tapestry": {"content": [["contactZone", "<p class='dropdown-apply-title'>Postuler sur le site du recruteur</p><div class='apply-block dropdown-contact'><ul role='presentation' class='list-unstyled list-apply-icon'><li><span title='Site internet' aria-hidden='true' class='icon-link'></span><div><a onClick='tagDeClick({elem:this})' title='Voir l&#39;offre' target='_blank' class='tel external-link' shape='rect' href='https://api.mytalentplug.com/job/v1/joboffer/redirect?id=6221efae'>ABIL RESSOURCES <span aria-hidden='true' class='icon-external'></span></a></div></li></ul></div>"]], "inits": [["offre/postulerEnLigne:init", "https://candidat.francetravail.fr/candidature/postulerenligne/217HGBM"]]}})
CONTACT_MAIL = json.dumps({"_tapestry": {"content": [["contactZone", "<p>Postuler par e-mail</p><a href='mailto:recrutement@cabinet-dupont.fr'>recrutement@cabinet-dupont.fr</a>"]]}})
CONTACT_FT = json.dumps({"_tapestry": {"content": [["contactZone", "<p>Rappel des critères principaux avant de postuler</p><p>Salaire brut et avantages : Annuel de 33000.0 Euros</p><a href='/connexion'>Se connecter</a>"]], "inits": [["offre/postulerEnLigne:init", "https://candidat.francetravail.fr/candidature/postulerenligne/217HBPP"]]}})

OFFER_JSON = {"referenceOffre": "217HGBM", "intituleOffre": "Comptable général (H/F)", "descriptif": "Enregistrer les écritures comptables.\nRapprochements bancaires.",
              "lieuTravail": {"libelleLieuTravail": "Vincennes", "codeDepartementLieuTravail": "94", "syntheseLieuTravail": "94 - Vincennes"},
              "syntheseContrat": "CDI - Contrat travail", "salaire": "Annuel de 40000.0 Euros à 50000.0 Euros",
              "descriptionEntreprise": "Cabinet de recrutement.", "experienceProfil": {"experience": "5 An(s)"},
              "etablissement": {"libelleEnseigne": "ABIL RESSOURCES"}, "dateDerniereModification": "04 décembre 2026"}


def test_parse_search():
    assert parse_search(SEARCH_HTML) == [("217HGBM", "Comptable général (H/F)"), ("217HGBJ", "Comptable clients H/F")]


def test_parse_contact_modes():
    site = parse_contact(CONTACT_SITE)
    assert site["mode"] == "site" and site["url"].startswith("https://api.mytalentplug.com/")
    mail = parse_contact(CONTACT_MAIL)
    assert mail == {"mode": "email", "email": "recrutement@cabinet-dupont.fr", "url": ""}
    assert parse_contact(CONTACT_FT)["mode"] == "francetravail"


def test_offer_from_json():
    o = offer_from_json("217HGBM", OFFER_JSON, parse_contact(CONTACT_MAIL))
    assert o.titre == "Comptable général (H/F)" and o.entreprise == "ABIL RESSOURCES"
    assert o.departement == "94" and o.contrat == "CDI"
    assert o.contact_email == "recrutement@cabinet-dupont.fr"
    assert "Expérience demandée : 5 An(s)" in o.description
    assert o.date_publication.year == 2026 and o.date_publication.month == 12
    assert o.url.endswith("/offres/recherche/detail/217HGBM")


def test_contract_label():
    assert contract_label("Intérim - Contrat travail") == "Intérim"
    assert contract_label("CDD - 6 Mois") == "CDD"
    assert contract_label("Contrat apprentissage - 24 Mois") == "Alternance"
    assert contract_label("CDI", "Comptable en alternance") == "Alternance"
