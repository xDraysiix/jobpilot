Unicode true
!include "MUI2.nsh"
!define APP "JobPilot"
!ifndef VERSION
  !define VERSION "41"
!endif
Name "${APP}"
OutFile "JobPilot-Setup.exe"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\JobPilot"
SetCompressor /SOLID lzma
!define MUI_ICON "src\JobPilot\fichiers\jobpilot.ico"
!define MUI_UNICON "src\JobPilot\fichiers\jobpilot.ico"
!define MUI_WELCOMEPAGE_TITLE "Installation de JobPilot"
!define MUI_WELCOMEPAGE_TEXT "JobPilot cherche des offres d'emploi et postule pour toi, tous les jours.$\r$\n$\r$\nL'installation prend quelques minutes (elle télécharge Python et les composants nécessaires). Une fenêtre noire s'ouvre pendant l'installation : c'est normal, ne la ferme pas.$\r$\n$\r$\nÀ la fin, JobPilot s'ouvre et te pose quelques questions."
!define MUI_FINISHPAGE_TITLE "JobPilot est installé"
!define MUI_FINISHPAGE_TEXT "L'icône JobPilot est sur ton bureau. JobPilot démarre aussi tout seul avec Windows."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "French"

VIProductVersion "1.0.${VERSION}.0"
VIAddVersionKey /LANG=${LANG_FRENCH} "ProductName" "JobPilot"
VIAddVersionKey /LANG=${LANG_FRENCH} "FileDescription" "Installation de JobPilot"
VIAddVersionKey /LANG=${LANG_FRENCH} "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=${LANG_FRENCH} "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=${LANG_FRENCH} "LegalCopyright" "JobPilot"

Section "JobPilot"
  SetOutPath "$TEMP\JobPilotSetup"
  File /r "src\JobPilot\*.*"
  DetailPrint "Installation de Python et des composants (quelques minutes)..."
  ExecWait '"$SYSDIR\cmd.exe" /c ""$TEMP\JobPilotSetup\Installer JobPilot.bat""' $0
  CreateDirectory "$INSTDIR"
  WriteUninstaller "$INSTDIR\Desinstaller JobPilot.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayName" "JobPilot"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "Publisher" "JobPilot"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "DisplayIcon" "$INSTDIR\jobpilot.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "UninstallString" '"$INSTDIR\Desinstaller JobPilot.exe"'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot" "NoRepair" 1
  SetOutPath "$TEMP"
  RMDir /r "$TEMP\JobPilotSetup"
SectionEnd

Section "Uninstall"
  nsExec::Exec 'powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $$_.OwningProcess -Force }"'
  Delete "$DESKTOP\JobPilot.lnk"
  Delete "$SMPROGRAMS\JobPilot.lnk"
  Delete "$SMSTARTUP\JobPilot.lnk"
  MessageBox MB_YESNO|MB_ICONQUESTION "Supprimer aussi tes données JobPilot (CV, profil, historique des candidatures) ?$\r$\n$\r$\nRéponds Non pour les garder en cas de réinstallation." IDYES full
    RMDir /r "$INSTDIR\.venv"
    RMDir /r "$INSTDIR\app"
    Delete "$INSTDIR\*.py"
    Delete "$INSTDIR\Desinstaller JobPilot.exe"
    Goto done
  full:
    RMDir /r "$INSTDIR"
  done:
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\JobPilot"
SectionEnd
