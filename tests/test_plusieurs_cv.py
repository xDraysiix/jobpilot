"""Plusieurs CV, chacun avec son domaine écrit à la main."""
import pytest


@pytest.fixture
def cvs(tmp_path, monkeypatch):
    from app import cvs as m
    monkeypatch.setattr(m, "DIR", tmp_path / "cv_variantes")
    return m


def test_choix_selon_le_domaine(cvs, tmp_path):
    base = tmp_path / "principal.pdf"
    compta = cvs.add(b"%PDF-1.4 a", "comptabilité, fiscalité")
    logi = cvs.add(b"%PDF-1.4 b", "logistique; magasinier", nom="CV logistique")
    paie = cvs.add(b"%PDF-1.4 c", "paie, gestionnaire RH")
    assert cvs.cv_for("Comptable fournisseurs H/F", base) == cvs.path_for(compta)
    assert cvs.cv_for("Assistant(e) LOGISTIQUE", base) == cvs.path_for(logi)
    assert cvs.cv_for("Magasinier cariste", base) == cvs.path_for(logi)
    assert cvs.cv_for("Gestionnaire de paie", base) == cvs.path_for(paie)
    assert cvs.cv_for("Gestionnaire RH", base) == cvs.path_for(paie)
    # « gestionnaire RH » ne doit pas attraper un poste de gestionnaire comptable
    assert cvs.cv_for("Gestionnaire comptable", base) == cvs.path_for(compta)
    assert cvs.cv_for("Développeur Python", base) == base  # rien ne colle : CV principal
    assert [x["nom"] for x in cvs.listing()][1] == "CV logistique"


def test_modifier_retirer_et_erreurs(cvs, tmp_path):
    base = tmp_path / "principal.pdf"
    i = cvs.add(b"%PDF-1.4 a", "logistique")
    cvs.update(i, domaine="audit")
    assert cvs.cv_for("Auditeur junior", base) == cvs.path_for(i)
    assert cvs.cv_for("Logisticien", base) == base
    with pytest.raises(ValueError):
        cvs.add(b"pas un pdf", "audit")
    with pytest.raises(ValueError):
        cvs.add(b"%PDF-1.4", "  ")
    with pytest.raises(ValueError):
        cvs.remove("../../etc")
    cvs.remove(i)
    assert cvs.listing() == [] and not cvs.path_for(i).exists()


def test_reprise_des_anciens_cv(cvs):
    cvs.DIR.mkdir(parents=True)
    (cvs.DIR / "alternance.pdf").write_bytes(b"%PDF-1.4 x")
    (cvs.DIR / "compta.pdf").write_bytes(b"%PDF-1.4 y")
    ids = [x["id"] for x in cvs.listing()]
    assert ids == ["alternance", "compta"]
    assert cvs.cv_for("Alternance DSCG comptable", None).name == "alternance.pdf"  # comme avant : alternance d'abord
    assert cvs.cv_for("Comptable unique", None).name == "compta.pdf"


def test_api(cvs):
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    assert c.get("/api/cvs").json() == []
    r = c.post("/api/cvs", files={"file": ("a.pdf", b"%PDF-1.4 a", "application/pdf")}, data={"domaine": "logistique"})
    assert r.status_code == 200
    i = r.json()["id"]
    assert c.post("/api/cvs", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}, data={"domaine": ""}).status_code == 400
    assert c.get("/api/cvs/essai", params={"titre": "Agent logistique"}).json()["id"] == i
    assert c.get("/api/cvs/essai", params={"titre": "Comptable"}).json()["cv"] == "CV principal"
    assert c.put(f"/api/cvs/{i}", json={"domaine": "transport"}).status_code == 200
    assert c.get("/api/cvs").json()[0]["domaine"] == "transport"
    assert c.get(f"/api/cvs/{i}.pdf").content == b"%PDF-1.4 a"
    assert c.delete(f"/api/cvs/{i}").status_code == 200
    assert c.get("/api/cvs").json() == []
