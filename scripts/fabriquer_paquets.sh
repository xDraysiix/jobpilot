#!/usr/bin/env bash
# Fabrique les paquets JobPilot (générique + perso), l'installateur Windows et le zip de mise à jour.
#
# NOTE : pendant le développement, ces étapes étaient lancées à la main (commande unique, jamais enregistrée
# dans un fichier). Ce script les reprend à l'identique pour pouvoir les refaire.
#
# Usage :
#   scripts/fabriquer_paquets.sh <VERSION> [SOURCE] [DONNEES_PERSO]
#     VERSION        numéro de version (ex. 101)
#     SOURCE         dossier du code (contient app/, run.py, requirements.txt, tests/) — défaut : ./source
#     DONNEES_PERSO  (facultatif) dossier avec cv.pdf, profile.json, settings.json pour le paquet perso.
#                    Ce dossier n'est JAMAIS mis sur GitHub.
#
# Résultat dans ./build :
#   build/generique/JobPilot/          paquet générique (aucune donnée personnelle)
#   build/JobPilot-installation.zip    = zip de mise à jour (à publier dans updates/JobPilot-maj-<VERSION>.zip)
#   build/JobPilot-Setup.exe           installateur Windows (NSIS)
#   build/perso/JobPilot.zip           paquet perso (seulement si DONNEES_PERSO est donné)
#
# Règle : on ne publie JAMAIS si un test échoue ou si « import app.main » plante.
set -euo pipefail

N="${1:?numéro de version manquant}"
SRC="$(cd "${2:-./source}" && pwd)"
PERSO="${3:-}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/build"

# 1) contrôles bloquants
( cd "$SRC"
  ruff check app run.py --select F821,F811,E9 -q
  python3 -m pytest -q --ignore=tests/test_site_engine.py
  python3 -c "import app.main" )

echo "VERSION = $N" > "$SRC/app/version.py"

# 2) paquet générique : squelette (paquet_generique/) + code
rm -rf "$OUT" && mkdir -p "$OUT/generique"
cp -r "$ROOT/paquet_generique" "$OUT/generique/JobPilot"
rm -f "$OUT/generique/JobPilot/fichiers/data/lettres/.gitkeep"
cp -r "$SRC/app" "$OUT/generique/JobPilot/fichiers/"
cp "$SRC/run.py" "$SRC/requirements.txt" "$OUT/generique/JobPilot/fichiers/"
find "$OUT/generique/JobPilot" -name __pycache__ -prune -exec rm -rf {} +
( cd "$OUT/generique" && zip -qr "$OUT/JobPilot-installation.zip" JobPilot )

# 3) installateur Windows (makensis attend le paquet dans nsis/src/JobPilot)
rm -rf "$ROOT/nsis/src" && mkdir -p "$ROOT/nsis/src"
cp -r "$OUT/generique/JobPilot" "$ROOT/nsis/src/"
( cd "$ROOT/nsis" && makensis -V1 -DVERSION="$N" jobpilot.nsi && mv JobPilot-Setup.exe "$OUT/" )
rm -rf "$ROOT/nsis/src"

# 4) paquet perso (facultatif) : générique + fichiers/donnees_initiales/{cv.pdf,profile.json,settings.json}
if [ -n "$PERSO" ]; then
  mkdir -p "$OUT/perso"
  cp -r "$OUT/generique/JobPilot" "$OUT/perso/JobPilot"
  mkdir -p "$OUT/perso/JobPilot/fichiers/donnees_initiales"
  cp "$PERSO"/cv.pdf "$PERSO"/profile.json "$PERSO"/settings.json "$OUT/perso/JobPilot/fichiers/donnees_initiales/"
  ( cd "$OUT/perso" && zip -qr JobPilot.zip JobPilot )
fi

# 5) fiche de mise à jour à publier (updates/version.json)
python3 - "$N" "$OUT/JobPilot-installation.zip" <<'EOF'
import hashlib, json, sys
n, z = int(sys.argv[1]), sys.argv[2]
print(json.dumps({"version": n,
                  "url": f"https://raw.githubusercontent.com/xDraysiix/jobpilot/main/updates/JobPilot-maj-{n}.zip",
                  "sha256": hashlib.sha256(open(z, "rb").read()).hexdigest(),
                  "notes": "…"}, ensure_ascii=False, indent=1))
EOF
echo "Paquets prêts dans $OUT (rien n'a été publié)."
