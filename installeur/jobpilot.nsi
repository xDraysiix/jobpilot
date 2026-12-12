; Installateur Windows de JobPilot (JobPilot-Setup.exe).
; Reconstitué à partir du JobPilot-Setup.exe v100 et vérifié avec le script d'origine (nsis/jobpilot.nsi de l'ancienne conversation).
; Ne se lance pas à la main : utiliser « python outils/fabriquer.py », qui prépare le dossier SRC puis appelle makensis.
;   makensis /DSRC=<dossier contenant "Installer JobPilot.bat" et fichiers\> /DVERSION=<N> /DOUT=<JobPilot-Setup.exe> jobpilot.nsi

Unicode true
SetCompressor /SOLID lzma

!ifndef SRC
  !error "SRC manquant : lancer outils/fabriquer.py"
!endif
!ifndef VERSION
  !define VERSION 0
!endif
!ifndef OUT
  !define OUT "JobPilot-Setup.exe"
!endif

!include "MUI2.nsh"

Name "JobPilot"
OutFile "${OUT}"
InstallDir "$LOCALAPPDATA\JobPilot"
RequestExecutionLevel user
ShowInstDetails show
BrandingText "JobPilot"

VIProductVersion "${VERSION}.0.0.0"
VIAddVersionKey /LANG=1036 "ProductName" "JobPilot"
VIAddVersionKey /LANG=1036 "FileDescription" "Installation de JobPilot"
VIAddVersionKey /LANG=1036 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=1036 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=1036 "LegalCopyright" "JobPilot"

!define MUI_ICON "${SRC}/fichiers/jobpilot.ico"
!define MUI_UNICON "${SRC}/fichiers/jobpilot.ico"

!define MUI_WELCOMEPAGE_TITLE "Installation de JobPilot"
!define MUI_WELCOMEPAGE_TEXT "JobPilot cherche des offres d'emploi et postule pour toi, tous les jours.$\r$\n$\r$\nL'installation prend quelques minutes (elle télécharge Python et les composants nécessaires). Une fenêtre noire s'ouvre pendant l'installation : c'est normal, ne la ferme pas.$\r$\n$\r$\nÀ la fin, JobPilot s'ouvre et te pose quelques questions."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "JobPilot est installé"
!define MUI_FINISHPAGE_TEXT "L'icône JobPilot est sur ton bureau. JobPilot démarre aussi tout seul avec Windows."
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "French"

Section "JobPilot"
  ; Les fichiers vont dans un dossier temporaire ; c'est « Installer JobPilot.bat » qui installe dans %LOCALAPPDATA%\JobPilot
  ; (en conservant data\ et config\), comme pour une mise à jour.
  SetOutPath "$TEMP\JobPilotSetup"
  File "${SRC}/Installer JobPilot.bat"
  SetOutPath "$TEMP\JobPilotSetup\fichiers"
  File /r /x __pycache__ /x data /x .ruff_cache /x .pytest_cache "${SRC}/fichiers/*"
  CreateDirectory "$TEMP\JobPilotSetup\fichiers\data\lettres"

  DetailPrint "Installation de Python et des composants (quelques minutes)..."
  ExecWait '"$SYSDIR\cmd.exe" /c ""$TEMP\JobPilotSetup\Installer JobPilot.bat""'

  CreateDirectory "$INSTDIR"
  WriteUninstaller "$INSTDIR\Desinstaller JobPilot.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayName" "JobPilot"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "Publisher" "JobPilot"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayIcon" "$INSTDIR\jobpilot.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "UninstallString" '"$INSTDIR\Desinstaller JobPilot.exe"'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "NoRepair" 1
  ; Nettoyage du dossier temporaire (comme dans le script d'origine)
  SetOutPath "$TEMP"
  RMDir /r "$TEMP\JobPilotSetup"
SectionEnd

Section "Uninstall"
  ; Arrête JobPilot s'il tourne
  nsExec::Exec 'powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $$_.OwningProcess -Force }"'
  Pop $0
  Delete "$DESKTOP\JobPilot.lnk"
  Delete "$SMPROGRAMS\JobPilot.lnk"
  Delete "$SMSTARTUP\JobPilot.lnk"

  ; Par défaut (bouton Non) les données sont gardées
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Supprimer aussi tes données JobPilot (CV, profil, historique des candidatures) ?$\r$\n$\r$\nRéponds Non pour les garder en cas de réinstallation." IDYES tout
  RMDir /r "$INSTDIR\.venv"
  RMDir /r "$INSTDIR\app"
  Delete "$INSTDIR\*.py"
  Delete "$INSTDIR\Desinstaller JobPilot.exe"
  Goto fin
  tout:
  RMDir /r "$INSTDIR"
  fin:
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot"
SectionEnd
