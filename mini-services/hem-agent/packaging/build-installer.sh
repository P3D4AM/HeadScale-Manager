#!/usr/bin/env bash
# ============================================================================
# build-installer.sh — compile the "Headscale Easy Manager" Windows Setup
# ----------------------------------------------------------------------------
# Single source of the NSIS compile for BOTH build hosts:
#   * the Linux build (build-windows.sh — cross-compile with makensis; the
#     released Setup.exe is produced exactly this way), and
#   * the Windows CI job (real Windows makensis; the Setup it produces is
#     then really installed and uninstalled in CI — see ci.yml).
#
# Usage:
#   build-installer.sh <staged-package-dir> <output-setup.exe> <version>
#     <staged-package-dir> — the staged package (hem-manager.exe, ui/,
#                            installer/, vendor/, install-tailscale.ps1,
#                            README-WINDOWS-FA.txt) exactly as build-windows.sh
#                            stages it
#     <version>            — e.g. 0.3.2-beta.7
#
# Prerequisite: makensis (NSIS 3.x) — on PATH (apt/choco) or in the standard
#   Windows NSIS folders; this script finds it in both places.
#   Debian/Ubuntu: apt-get install nsis     Chocolatey: choco install nsis
#
# The .nsi template (installer.nsi, next to this script) is compiled as-is
# via -D command-line defines — no sed substitution, so Windows paths with
# backslashes are never mangled. On Windows hosts (git-bash), paths are
# converted with cygpath because the native makensis.exe does not
# understand /d/a/... POSIX paths.
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$#" -ne 3 ]; then
  echo "build-installer: usage: $0 <staged-package-dir> <output-setup.exe> <version>" >&2
  exit 1
fi
STAGE_DIR="$(cd -- "$1" && pwd)"
OUT_FILE="$2"
VERSION="$3"

# makensis resolves the .nsi's OutFile relative to the SCRIPT's directory,
# not the cwd — a relative OUT_FILE would land in packaging/… and fail with
# "Can't open output file". Absolutize it here (works for both hosts).
OUT_DIR_ABS="$(mkdir -p -- "$(dirname -- "$OUT_FILE")" && cd -- "$(dirname -- "$OUT_FILE")" && pwd)" \
  || { echo "build-installer: output directory cannot be created: $(dirname -- "$OUT_FILE")" >&2; exit 1; }
OUT_FILE="$OUT_DIR_ABS/$(basename -- "$OUT_FILE")"

# Locate makensis. On Debian/Ubuntu (apt-get install nsis) and on choco when
# shims exist, it is on PATH. The official NSIS Windows installer (and choco's
# nsis package — an installer-type package without shims) puts it in
# "C:\Program Files (x86)\NSIS", which git-bash sees as /c/Program Files (x86)/NSIS.
MAKENSIS=""
if command -v makensis >/dev/null 2>&1; then
  MAKENSIS="makensis"
else
  for cand in "/c/Program Files (x86)/NSIS/makensis.exe" "/c/Program Files/NSIS/makensis.exe"; do
    if [ -x "$cand" ]; then MAKENSIS="$cand"; break; fi
  done
fi
if [ -z "$MAKENSIS" ]; then
  echo "build-installer: makensis (NSIS 3.x) not found — Debian: apt-get install nsis; Chocolatey: choco install nsis" >&2
  echo "build-installer: looked on PATH and in the standard Windows NSIS folders (Program Files (x86)/NSIS, Program Files/NSIS)." >&2
  exit 1
fi
[ -f "$SCRIPT_DIR/installer.nsi" ] || { echo "build-installer: installer.nsi not found next to this script" >&2; exit 1; }

# The staged package must be complete — makensis would fail on a missing File
# anyway, but these messages say WHERE to fix it.
for f in hem-manager.exe install-tailscale.ps1 README-WINDOWS-FA.txt \
         ui/index.html installer/install.sh; do
  [ -f "$STAGE_DIR/$f" ] || { echo "build-installer: staged package incomplete: $STAGE_DIR/$f is missing" >&2; exit 1; }
done
ls "$STAGE_DIR"/vendor/tailscale/tailscale-setup-*-amd64.msi >/dev/null 2>&1 \
  || { echo "build-installer: staged package incomplete: no vendor/tailscale/tailscale-setup-*-amd64.msi" >&2; exit 1; }

# Windows version resource must be numeric x.y.z.w:
#   0.3.2-beta.7 -> 0.3.2.7     0.3.2 -> 0.3.2.0
WINVER4="$(printf '%s' "$VERSION" | sed -E \
  -e 's/^([0-9]+)\.([0-9]+)\.([0-9]+)-beta\.([0-9]+)$/\1.\2.\3.\4/' \
  -e 's/^([0-9]+)\.([0-9]+)\.([0-9]+)$/\1.\2.\3.0/')"
case "$WINVER4" in
  [0-9]*.[0-9]*.[0-9]*.[0-9]*) ;;
  *) echo "build-installer: cannot map version '$VERSION' to a numeric x.y.z.w" >&2; exit 1 ;;
esac

# Native Windows makensis.exe needs Windows paths; Linux makensis takes the
# POSIX path directly. cygpath is present on GitHub windows runners (git-bash).
to_native_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}
OUT_NATIVE="$(to_native_path "$OUT_FILE")"
SRC_NATIVE="$(to_native_path "$STAGE_DIR")"

echo "build-installer: makensis — version $VERSION (winver4 $WINVER4), package: $STAGE_DIR"
"$MAKENSIS" \
  -DHEM_SETUP_VERSION="$VERSION" \
  -DHEM_WINVER4="$WINVER4" \
  -DHEM_OUTFILE="$OUT_NATIVE" \
  -DHEM_SRC_DIR="$SRC_NATIVE" \
  "$SCRIPT_DIR/installer.nsi"

[ -f "$OUT_FILE" ] || { echo "build-installer: makensis reported success but $OUT_FILE was not created" >&2; exit 1; }
echo "build-installer: OK — $OUT_FILE ($(du -h "$OUT_FILE" | cut -f1))"
