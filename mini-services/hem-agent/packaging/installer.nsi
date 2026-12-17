; ============================================================================
; installer.nsi -- "Headscale Easy Manager" Windows Setup (NSIS)
; ----------------------------------------------------------------------------
; Compiled by packaging/build-installer.sh -- on the Linux build machine
; (makensis cross-compile, the release artifact) AND on the Windows CI job
; (real Windows makensis, where the built Setup is really installed and
; uninstalled again in CI). Never compiled with bare makensis without the
; -D defines below (a guard refuses that loudly).
;
; Why this installer exists (v0.3.2-beta.7, user report): the previous
; package shipped install.ps1 -- but on a default Windows setup, double-
; clicking a .ps1 does not run it (policy Restricted: it opens in Notepad;
; "Run with PowerShell" is blocked), so "pressing install" did nothing.
; The Setup .exe replaces the zip + install.ps1 entirely: one download,
; double-click, wizard, done.
;
; Contract (mirrors the old install.ps1, plus a real uninstaller):
;   * per-user install -- NO Administrator, NO UAC prompt
;     (RequestExecutionLevel user; install dir under LOCALAPPDATA);
;   * install dir: %LOCALAPPDATA%\Programs\HeadscaleEasyManager
;     (an upgrade remembers the previously chosen dir via HKCU);
;   * shortcuts: Desktop + Start Menu point at hem-manager.exe with
;     WorkingDirectory = install dir (NSIS CreateShortcut uses $OUTDIR);
;   * extra Start-Menu shortcut "Install Tailscale (offline)" invokes
;     powershell.exe with -ExecutionPolicy Bypass EXPLICITLY, so it works
;     even under the default Restricted policy (the exact trap that made
;     install.ps1 unrunnable);
;   * full Add/Remove-Programs entry (HKCU): version, publisher, size;
;   * uninstaller: stops the app, removes shortcuts, app folder and registry
;     keys -- but NEVER the user data (%USERPROFILE%\.hem-agent: profiles,
;     credentials and logs stay; removing the app changes nothing on the
;     server, same contract as the old uninstall.ps1);
;   * silent mode (/S) for install and uninstall -- used by the Windows CI.
;
; Language policy (repo contract since v0.3.2-beta.3): this script is pure
; ASCII/English (it is compiled by makensis, never read by PowerShell --
; but ASCII also makes it immune to every build-host codepage). The wizard
; UI itself is Farsi-first (RTL) via NSIS's official Farsi language file,
; with English as the second language.
; ============================================================================

!ifndef HEM_SETUP_VERSION
  !error "installer.nsi: compile via packaging/build-installer.sh -- HEM_SETUP_VERSION is not defined"
!endif
!ifndef HEM_OUTFILE
  !error "installer.nsi: compile via packaging/build-installer.sh -- HEM_OUTFILE is not defined"
!endif
!ifndef HEM_SRC_DIR
  !error "installer.nsi: compile via packaging/build-installer.sh -- HEM_SRC_DIR is not defined"
!endif

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

;--- Product identity --------------------------------------------------------
!define APPNAME       "Headscale Easy Manager"
!define APPNAMENOSS   "HeadscaleEasyManager"          ; no spaces: registry paths, default dir
!define APPVERSION    "${HEM_SETUP_VERSION}"
!define SETUPTITLE    "${APPNAME} Setup"
!define ARPHKEY       "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APPNAMENOSS}"

Name "${APPNAME}"
OutFile "${HEM_OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\${APPNAMENOSS}"
InstallDirRegKey HKCU "Software\${APPNAMENOSS}" "InstallDir"
RequestExecutionLevel user
Unicode true
SetCompressor /SOLID lzma
Caption "${SETUPTITLE}"
BrandingText "${SETUPTITLE}"
ShowInstDetails show
ShowUninstDetails show

;--- Windows version resource (file properties / SmartScreen display) -------
; HEM_WINVER4 must be numeric x.y.z.w -- build-installer.sh maps e.g.
; 0.3.2-beta.7 -> 0.3.2.7 (stable releases map to x.y.z.0).
!ifndef HEM_WINVER4
  !define HEM_WINVER4 "0.0.0.0"
!endif
VIProductVersion "${HEM_WINVER4}"
VIAddVersionKey "ProductName" "${SETUPTITLE}"
VIAddVersionKey "FileDescription" "${SETUPTITLE}"
VIAddVersionKey "FileVersion" "${APPVERSION}"
VIAddVersionKey "ProductVersion" "${APPVERSION}"
VIAddVersionKey "LegalCopyright" "Headscale Easy Manager project"
VIAddVersionKey "Comments" "Per-user install; no Administrator required."

;--- MUI wizard ---------------------------------------------------------------
; Farsi first = default/fallback language (RTL layout comes with it);
; English second. Every wizard label/button is translated by the NSIS
; language files themselves -- no custom non-ASCII strings in this script.
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\hem-manager.exe"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "Farsi"
!insertmacro MUI_LANGUAGE "English"

;==============================================================================
; Install
;==============================================================================
Section "${APPNAME}" SecMain
  SectionIn RO

  ; Stop a running instance from a previous install first -- otherwise the
  ; in-use hem-manager.exe cannot be overwritten (upgrade path).
  DetailPrint "Stopping a running instance (if any)..."
  nsExec::ExecToLog "taskkill /F /IM hem-manager.exe"

  ; The staged package built by build-windows.sh / the CI stage step:
  ; hem-manager.exe + ui/ + installer/ + vendor/tailscale + the two text files.
  SetOutPath "$INSTDIR"
  File "${HEM_SRC_DIR}\hem-manager.exe"
  File "${HEM_SRC_DIR}\install-tailscale.ps1"
  File "${HEM_SRC_DIR}\README-WINDOWS-FA.txt"
  File /r "${HEM_SRC_DIR}\ui"
  File /r "${HEM_SRC_DIR}\installer"
  File /r "${HEM_SRC_DIR}\vendor"

  WriteUninstaller "$INSTDIR\uninstall.exe"

  ;--- Shortcuts (per user). CreateShortcut sets the .lnk "Start in" to the
  ;    current $OUTDIR -- that is why SetOutPath $INSTDIR comes first.
  SetShellVarContext current
  CreateDirectory "$SMPROGRAMS\${APPNAME}"
  CreateShortcut "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk" "$INSTDIR\hem-manager.exe"
  CreateShortcut "$DESKTOP\${APPNAME}.lnk" "$INSTDIR\hem-manager.exe"
  ; Offline Tailscale install (bundled official MSI): PowerShell is invoked
  ; with -ExecutionPolicy Bypass EXPLICITLY, so this shortcut works even
  ; under the default Restricted policy that made install.ps1 unrunnable.
  ; (The script itself re-launches elevated once for the Tailscale service.)
  CreateShortcut "$SMPROGRAMS\${APPNAME}\Install Tailscale (offline).lnk" \
    "powershell.exe" '-NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\install-tailscale.ps1"'

  ;--- Add / Remove Programs entry (HKCU -- this is a per-user app) -----------
  WriteRegStr HKCU "${ARPHKEY}" "DisplayName" "${APPNAME}"
  WriteRegStr HKCU "${ARPHKEY}" "DisplayVersion" "${APPVERSION}"
  WriteRegStr HKCU "${ARPHKEY}" "Publisher" "${APPNAME} project"
  WriteRegStr HKCU "${ARPHKEY}" "DisplayIcon" "$INSTDIR\hem-manager.exe"
  WriteRegStr HKCU "${ARPHKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${ARPHKEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${ARPHKEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegStr HKCU "${ARPHKEY}" "URLInfoAbout" "https://github.com/P3D4AM/HeadScale-Manager"
  WriteRegDWORD HKCU "${ARPHKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${ARPHKEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKCU "${ARPHKEY}" "EstimatedSize" $0
  ; Remember the chosen dir for upgrades (InstallDirRegKey above reads it).
  WriteRegStr HKCU "Software\${APPNAMENOSS}" "InstallDir" "$INSTDIR"
SectionEnd

;==============================================================================
; Uninstall
;==============================================================================
Section "-Uninstall"
  SetShellVarContext current

  DetailPrint "Stopping the app..."
  nsExec::ExecToLog "taskkill /F /IM hem-manager.exe"

  ; Shortcuts
  Delete "$DESKTOP\${APPNAME}.lnk"
  RMDir /r "$SMPROGRAMS\${APPNAME}"

  ; Registry
  DeleteRegKey HKCU "${ARPHKEY}"
  DeleteRegKey HKCU "Software\${APPNAMENOSS}"

  ; App folder -- guarded: $INSTDIR is only wiped when it really contains our
  ; app. A custom dir that no longer contains hem-manager.exe is NOT
  ; deleted recursively (the uninstaller just removes itself there).
  ${If} ${FileExists} "$INSTDIR\hem-manager.exe"
    RMDir /r "$INSTDIR"
  ${Else}
    Delete "$INSTDIR\uninstall.exe"
    RMDir "$INSTDIR"
  ${EndIf}

  ; User data is deliberately KEPT (same contract as the old uninstall.ps1):
  ; %USERPROFILE%\.hem-agent holds profiles, credentials and logs; removing
  ; the Windows app changes nothing on your server or on saved profiles.
  ; To remove everything, delete that folder manually afterwards.
SectionEnd
