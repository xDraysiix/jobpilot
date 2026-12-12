@echo off
chcp 65001 >nul
title Installation de JobPilot
cd /d "%~dp0"
set "SRC=%~dp0fichiers"
set "DEST=%LOCALAPPDATA%\JobPilot"

echo.
echo   Installation de JobPilot...
echo.

rem --- 0. Arreter une version deja lancee ---
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }" >nul 2>nul

rem --- 1. Python 3.12 ---
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
if not exist "%PY%" (
  echo   - Installation de Python, quelques minutes...
  winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements >nul 2>nul
)
if not exist "%PY%" (
  rem Pas de winget, anciens Windows 10 : installeur officiel de python.org, pour cet utilisateur seulement
  echo   - Telechargement de Python depuis python.org...
  powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe' -OutFile \"$env:TEMP\python-jobpilot.exe\"" >nul 2>nul
  if exist "%TEMP%\python-jobpilot.exe" (
    "%TEMP%\python-jobpilot.exe" /quiet InstallAllUsers=0 PrependPath=0 Include_launcher=0 Include_test=0 Shortcuts=0
    del "%TEMP%\python-jobpilot.exe" >nul 2>nul
  )
)
if not exist "%PY%" (
  echo.
  echo   Python n'a pas pu etre installe automatiquement.
  echo   Installe Python 3.12 depuis https://www.python.org/downloads/ puis relance ce fichier.
  pause
  exit /b
)

rem --- Sauvegarde de la version actuelle, pour revenir en arriere si la nouvelle ne demarre pas ---
set "BAK=%DEST%\_version_precedente"
if exist "%DEST%\app\main.py" (
  if exist "%BAK%" rmdir /s /q "%BAK%"
  robocopy "%DEST%\app" "%BAK%\app" /E /NFL /NDL /NJH /NJS /NP /XD __pycache__ >nul
  copy /y "%DEST%\run.py" "%BAK%\run.py" >nul
)

rem --- 2. Copie des fichiers (tes donnees et tes criteres sont conserves) ---
echo   - Copie des fichiers...
if not exist "%DEST%" mkdir "%DEST%"
robocopy "%SRC%" "%DEST%" /E /NFL /NDL /NJH /NJS /NP /XD data config >nul
if not exist "%DEST%\config" robocopy "%SRC%\config" "%DEST%\config" /E /NFL /NDL /NJH /NJS /NP >nul
if not exist "%DEST%\data" mkdir "%DEST%\data"

rem Recupere les donnees d'une ancienne installation sur le bureau, s'il y en a
if not exist "%DEST%\data\settings.json" (
  for %%D in ("%USERPROFILE%\Desktop\jobpilot\jobpilot" "%USERPROFILE%\Desktop\jobpilot" "%USERPROFILE%\Downloads\jobpilot\jobpilot" "%USERPROFILE%\Documents\jobpilot") do (
    if exist "%%~D\data\jobpilot.db" robocopy "%%~D\data" "%DEST%\data" /E /NFL /NDL /NJH /NJS /NP /XD fenetre claude_tmp >nul
  )
)
rem Donnees de depart (CV, profil, adresse e-mail) si elles n'existent pas encore
for %%F in (cv.pdf profile.json settings.json) do (
  if exist "%SRC%\donnees_initiales\%%F" if not exist "%DEST%\data\%%F" copy /y "%SRC%\donnees_initiales\%%F" "%DEST%\data\%%F" >nul
)
attrib +h "%DEST%" >nul 2>nul

rem --- 3. Composants ---
if not exist "%DEST%\.venv\Scripts\pythonw.exe" (
  if exist "%DEST%\.venv" rmdir /s /q "%DEST%\.venv"
  echo   - Preparation de l'environnement...
  "%PY%" -m venv "%DEST%\.venv"
)
fc /b "%DEST%\requirements.txt" "%DEST%\.venv\installed.txt" >nul 2>nul
if errorlevel 1 (
  echo   - Installation des composants, quelques minutes...
  "%DEST%\.venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r "%DEST%\requirements.txt"
  if errorlevel 1 (
    echo.
    echo   L'installation des composants a echoue. Envoie une capture de cette fenetre a la personne qui t'a donne JobPilot.
    pause
    exit /b
  )
  copy /y "%DEST%\requirements.txt" "%DEST%\.venv\installed.txt" >nul
)

rem --- 4. Icones : bureau, menu Demarrer, demarrage de Windows ---
echo   - Creation des icones...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$w=New-Object -ComObject WScript.Shell; $d='%DEST%'; $exe=Join-Path $d '.venv\Scripts\pythonw.exe'; $ico=Join-Path $d 'jobpilot.ico';" ^
  "function L($p,$a){ $s=$w.CreateShortcut($p); $s.TargetPath=$exe; $s.Arguments=$a; $s.WorkingDirectory=$d; $s.IconLocation=$ico; $s.Description='JobPilot - candidatures automatiques'; $s.Save() }" ^
  "L ([Environment]::GetFolderPath('Desktop')+'\JobPilot.lnk') ('\"'+$d+'\run.py\"');" ^
  "L ([Environment]::GetFolderPath('Programs')+'\JobPilot.lnk') ('\"'+$d+'\run.py\"');" ^
  "L ([Environment]::GetFolderPath('Startup')+'\JobPilot.lnk') ('\"'+$d+'\run.py\" --background')"

rem --- 5. Lancement ---
echo.
echo   JobPilot est installe. L'icone est sur ton bureau.
echo   Tu peux supprimer le dossier telecharge, il ne sert plus.
start "" "%DEST%\.venv\Scripts\pythonw.exe" "%DEST%\run.py"
echo   - Verification du demarrage...
powershell -NoProfile -Command "for($i=0;$i -lt 45;$i++){ try{ Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:8765/api/state' | Out-Null; exit 0 }catch{ Start-Sleep 2 } }; exit 1" >nul 2>nul
if errorlevel 1 if exist "%BAK%\app\main.py" (
  echo.
  echo   La nouvelle version ne demarre pas : retour automatique a la version precedente...
  if not exist "%DEST%\data" mkdir "%DEST%\data"
  copy /y "%DEST%\app\version.py" "%DEST%\data\maj_echouee.txt" >nul
  powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }" >nul 2>nul
  rmdir /s /q "%DEST%\app"
  robocopy "%BAK%\app" "%DEST%\app" /E /NFL /NDL /NJH /NJS /NP >nul
  copy /y "%BAK%\run.py" "%DEST%\run.py" >nul
  start "" "%DEST%\.venv\Scripts\pythonw.exe" "%DEST%\run.py"
  echo   JobPilot a ete remis dans sa version precedente. Tes donnees n'ont pas ete touchees.
  timeout /t 8 >nul
  exit /b
)
timeout /t 4 >nul
