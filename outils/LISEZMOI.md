# Fabriquer et publier une version de JobPilot

Tout ce qu'il faut est dans ce dépôt :

| Quoi | Où |
|---|---|
| Code de l'application | `app/`, `run.py`, `config/criteria.yaml`, `requirements.txt`, `jobpilot.ico` |
| Tests (bloquants) | `tests/` |
| Installeur des mises à jour | `installeur/Installer JobPilot.bat` (garde data\ et config\, retour arrière si la nouvelle version ne démarre pas) |
| Installateur Windows | `installeur/jobpilot.nsi` → `JobPilot-Setup.exe` |
| Fabrication des paquets | `outils/fabriquer.py` |
| Mises à jour publiées | `updates/version.json` + `updates/JobPilot-maj-N.zip` (5 derniers) |

Le code de la version 100 a été repris tel quel du paquet publié `updates/JobPilot-maj-100.zip`.
`installeur/jobpilot.nsi` a été reconstitué à partir de `JobPilot-Setup.exe` v100 puis comparé au script d'origine
de l'ancienne conversation (mêmes pages, textes, raccourcis, registre et désinstallation) : il produit un installateur
qui contient exactement les mêmes fichiers. Les tests d'origine (`tests/`, avec les pages modèles `tests/fixtures_sites/`)
viennent aussi de l'ancienne conversation ; les noms personnels y ont été remplacés par des valeurs fictives.
`outils/fabriquer.py` remplace l'ancienne commande de fabrication lancée à la main (même résultat, plus de vérifications).

## Publier une nouvelle version

1. Modifier le code, puis augmenter `VERSION` dans `app/version.py` (ex. 100 → 101).
2. Prérequis : Python 3.12 avec `pip install -r requirements.txt ruff`, puis `python -m playwright install chromium`
   (pour les tests du moteur de candidature sur les pages modèles), et NSIS (`makensis`).
   Les 88 tests prennent environ 5 minutes.
3. `python outils/fabriquer.py --publier --notes "Ce qui change, en une phrase simple."`
   - lance ruff (F821, F811, E9), pytest et `import app.main` : **si un seul échoue, rien n'est fabriqué ni publié** ;
   - fabrique `dist/JobPilot-maj-N.zip` et `dist/JobPilot-Setup.exe` ;
   - les copie dans `updates/` et à la racine, écrit `updates/version.json` (version, url, sha256, notes),
     et retire les zips plus vieux que les 5 derniers.
4. Commit au nom « Vasile Griguta » <xDraysiix@users.noreply.github.com>, push sur `main`.
5. Dans l'appli : « Mise à jour disponible » → Installer, puis vérifier que tout redémarre.

## Paquet perso (avec CV, profil, réglages)

`python outils/fabriquer.py --perso <dossier>` : `<dossier>` contient `cv.pdf`, `profile.json`, `settings.json`.
Le résultat va dans `dist_perso/` (ignoré par git). Ces fichiers sont copiés dans `fichiers/donnees_initiales/`
et utilisés seulement s'ils n'existent pas encore sur le PC. **Ne jamais publier ce paquet** : il contient des données
personnelles (et parfois des mots de passe dans `settings.json`).

Le paquet « générique » (celui publié dans `updates/` et `JobPilot-Setup.exe`) ne contient aucune donnée personnelle :
c'est celui à donner aux amis.
