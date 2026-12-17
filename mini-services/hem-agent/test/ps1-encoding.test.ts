// Installer Parser-bug regression tests (v0.3.2-beta.2 — install.ps1;
// v0.3.2-beta.3 — templates are English-only per user directive;
// v0.3.2-beta.7 — install.ps1/uninstall.ps1 are GONE: a real NSIS Setup
// exe replaced them, because on a default Windows box a .ps1 never runs on
// double-click — the ExecutionPolicy is Restricted, so "pressing install"
// did nothing (the user report behind the installer). The shipped text
// files are now install-tailscale.ps1 + README-WINDOWS-FA.txt, plus the
// NSIS script installer.nsi — the byte contracts below stay locked:
//   1) UTF-8 BOM (precondition for correct reading by PS 5.1);
//   2) CRLF only;
//   3) no U+2018..U+201D characters (smart quotes — the Parser killer);
//   4) key English strings of the shipped scripts survive intact;
//   5) README (Persian end-user guide, opened in Notepad — not terminal):
//      @VERSION@ placeholder + troubleshooting section;
//   6) if pwsh is available: syntax check with "PowerShell's own Parser"
//      (honest: without pwsh this part is skipped — Windows CI with real
//      Windows PowerShell 5.1 does it; parts 1-5 always run).
//   7) shipped installer scripts must contain NO Persian/Arabic-script
//      characters at all (user directive: terminal = English-only; this
//      also removes every mojibake/RTL rendering risk on Windows consoles).
//   8) NEW (v0.3.2-beta.7): the NSIS installer contract — installer.nsi is
//      pure ASCII, per-user (RequestExecutionLevel user), installs the full
//      staged package, writes a real uninstaller, registers in
//      Add/Remove-Programs, and invokes PowerShell with
//      -ExecutionPolicy Bypass for the offline-Tailscale shortcut (the
//      exact trap that made install.ps1 unrunnable on default Windows).

import { expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";

const PKG = path.join(import.meta.dir, "..", "packaging");
const TPL = path.join(PKG, "templates");
const NSI = path.join(PKG, "installer.nsi");
const BOM = Buffer.from([0xef, 0xbb, 0xbf]);

// The text files that still ship inside the installed folder
const SHIPPED_PS1 = ["install-tailscale.ps1"] as const;

function bytes(p: string): Buffer {
  return fs.readFileSync(p);
}

test("T1 templates exist", () => {
  for (const f of [...SHIPPED_PS1, "README-WINDOWS-FA.txt"]) {
    expect(fs.existsSync(path.join(TPL, f))).toBe(true);
  }
  expect(fs.existsSync(NSI)).toBe(true);
  // v0.3.2-beta.7: the old scripts are gone for good — a real Setup exe
  // replaced them; shipping them again would resurrect the unrunnable flow.
  expect(fs.existsSync(path.join(TPL, "install.ps1"))).toBe(false);
  expect(fs.existsSync(path.join(TPL, "uninstall.ps1"))).toBe(false);
});

test("T2 have UTF-8 BOM (precondition for correct reading by Windows PowerShell 5.1)", () => {
  for (const f of [...SHIPPED_PS1, "README-WINDOWS-FA.txt"]) {
    const b = bytes(path.join(TPL, f));
    expect(b.subarray(0, 3).equals(BOM)).toBe(true);
  }
});

test("T3 CRLF only — no lone LF/CR and the file ends with CRLF", () => {
  for (const f of [...SHIPPED_PS1, "README-WINDOWS-FA.txt"]) {
    const body = bytes(path.join(TPL, f)).subarray(3);
    const stripped = Buffer.from(body); // mutable copy
    // counting by substitution: lone lf = total LF minus CRLF
    let lf = 0;
    let crlf = 0;
    for (let i = 0; i < body.length; i++) {
      if (body[i] === 0x0a) {
        lf++;
        if (i > 0 && body[i - 1] === 0x0d) crlf++;
      }
    }
    expect(stripped.length).toBeGreaterThan(0);
    expect(lf).toBe(crlf); // every LF has a CR before it
    expect(body[body.length - 2]).toBe(0x0d);
    expect(body[body.length - 1]).toBe(0x0a);
  }
});

test("T4 no Unicode quote characters (U+2018..U+201E) — the Parser killer", () => {
  for (const f of [...SHIPPED_PS1, "README-WINDOWS-FA.txt"]) {
    const text = bytes(path.join(TPL, f)).toString("utf8");
    for (const ch of text) {
      const c = ch.codePointAt(0) ?? 0;
      // U+2018..U+201E = ‘ ’ ‚ ‛ “ ” „ — all seven characters were tested with
      // "PowerShell's real Parser" and are recognized as string delimiters
      // (single quotes: 2018/2019/201A/201B; double quotes: 201C/201D/201E —
      // Persian lam (U+0644) read as ANSI becomes exactly „ U+201E, which is what broke
      // line 9 of the corrupted version). U+201F and « » are harmless.
      expect(c < 0x2018 || c > 0x201e).toBe(true);
    }
  }
});

test("T5 key English installer strings intact (no corrupted text)", () => {
  // v0.3.2-beta.5: the OFFLINE Tailscale installer (bundled MSI) — key strings
  const ts = bytes(path.join(TPL, "install-tailscale.ps1")).toString("utf8");
  expect(ts).toContain("OFFLINE Tailscale installer");
  expect(ts).toContain("msiexec.exe");
  expect(ts).toContain("vendor\\tailscale");
  expect(ts).toContain("Get-Service Tailscale");
  expect(ts).toContain("-Interactive");
  expect(ts).toContain("login --login-server");
});

test("T5b installer scripts are English-only — zero Arabic-script characters (user directive v0.3.2-beta.3)", () => {
  // Terminal output must be English-only per the user's directive. This also
  // eliminates the entire mojibake/RTL-rendering risk class on Windows
  // consoles (the root cause of the original Parser bug).
  for (const f of [...SHIPPED_PS1]) {
    // subarray(3) skips the UTF-8 BOM (U+FEFF would false-positive in the
    // Arabic presentation-forms range below).
    const text = bytes(path.join(TPL, f)).subarray(3).toString("utf8");
    const arabic = [...text].filter((ch) => {
      const c = ch.codePointAt(0) ?? 0;
      return (c >= 0x0600 && c <= 0x06ff) || (c >= 0x0750 && c <= 0x077f) || (c >= 0xfb50 && c <= 0xfdff) || (c >= 0xfe70 && c <= 0xfeff);
    });
    expect(arabic).toEqual([]);
    // Pure ASCII is the strongest guarantee for PowerShell 5.1 across all
    // system codepages — lock it in.
    for (const ch of text) {
      expect(ch.codePointAt(0) ?? 0).toBeLessThanOrEqual(0x7f);
    }
  }
});

test("T6 README: @VERSION@ placeholder + troubleshooting section + diagnostic log path + offline Tailscale section", () => {
  const readme = bytes(path.join(TPL, "README-WINDOWS-FA.txt")).toString("utf8");
  expect(readme).toContain("@VERSION@"); // replaced by build-windows.sh
  expect(readme).toContain("۵) عیب‌یابی");
  expect(readme).toContain("$LASTEXITCODE");
  expect(readme).toContain("%USERPROFILE%\\.hem-agent\\logs\\hem-agent.log");
  expect(readme).toContain("EADDRINUSE");
  // v0.3.2-beta.5: the offline Tailscale install section must be discoverable
  expect(readme).toContain("۶) نصب آفلاین Tailscale");
  expect(readme).toContain("install-tailscale.ps1");
  expect(readme).toContain("vendor\\tailscale");
  // v0.3.2-beta.7: the README must document the Setup exe (not install.ps1)
  expect(readme).toContain("HeadscaleEasyManager-Setup-v@VERSION@-win64.exe");
  expect(readme).toContain("uninstall.exe");
});

// ---------------------------------------------------------------------------
// T7 — syntax check with "PowerShell's own Parser" (if pwsh is available).
// The shipped script must report zero errors. Without pwsh, this part is
// reported as "not performed" (environmental skipIf; T1..T6 always run and
// no test is ever removed/weakened).
// ---------------------------------------------------------------------------
const hasPwsh = (() => {
  const r = spawnSync("pwsh", ["-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"], {
    encoding: "utf8",
    timeout: 20_000,
  });
  return r.status === 0;
})();

const psParseScript = `
$bad = 0
foreach ($f in @("install-tailscale.ps1")) {
  $p = Join-Path $env:PS1TPL $f
  $errs = $null; $tok = $null
  $null = [System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$tok, [ref]$errs)
  if ($errs.Count -gt 0) {
    $errs | ForEach-Object { Write-Output ("ERR " + $_.Extent.StartLineNumber + ":" + $_.Extent.StartColumnNumber + " " + $_.Message) }
    $bad = 1
  }
}
if ($bad -eq 0) { Write-Output "PARSE+AST OK" } else { exit 1 }
`;

test.skipIf(!hasPwsh)("T7 real PowerShell Parser: install-tailscale.ps1 zero errors", () => {
  const r = spawnSync("pwsh", ["-NoProfile", "-Command", psParseScript], {
    encoding: "utf8",
    timeout: 60_000,
    env: { ...process.env, PS1TPL: TPL },
  });
  if (!hasPwsh) return;
  expect(r.status).toBe(0);
  expect((r.stdout ?? "")).toContain("PARSE+AST OK");
});

if (!hasPwsh) {
  console.log("[ps1-encoding] honest note: pwsh is not available here — the Parser check (T7) did not run; Windows CI runs it with real Windows PowerShell 5.1.");
}

// ---------------------------------------------------------------------------
// T8 — the NSIS installer contract (v0.3.2-beta.7): installer.nsi is what
// build-installer.sh compiles into the Setup exe on BOTH the Linux build
// host and the Windows CI host, so it is locked here the same way the ps1
// byte contract is: pure ASCII, per-user, full package, real uninstaller,
// ARP registration, and the -ExecutionPolicy Bypass shortcut.
// ---------------------------------------------------------------------------
test("T8 installer.nsi — exists and is pure ASCII (makensis reads it on every build host)", () => {
  const raw = bytes(NSI);
  // No BOM expected (NSIS does not want one); pure ASCII means every byte.
  const nonAscii = [...raw].filter((b) => b > 0x7f).length;
  expect(nonAscii).toBe(0);
});

test("T8b installer.nsi — per-user contract (the reason the installer exists)", () => {
  const nsi = bytes(NSI).toString("utf8");
  // No Administrator, no UAC — the app installs into LOCALAPPDATA. The default
  // dir goes through ${APPNAMENOSS} — assert the define AND its use.
  expect(nsi).toContain("RequestExecutionLevel user");
  expect(nsi).toContain('!define APPNAMENOSS   "HeadscaleEasyManager"');
  expect(nsi).toContain('InstallDir "$LOCALAPPDATA\\Programs\\${APPNAMENOSS}"');
  // The old trap may never come back: PowerShell, if invoked, must always
  // be invoked with an explicit -ExecutionPolicy Bypass.
  expect(nsi).toContain('-NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\\install-tailscale.ps1"');
});

test("T8c installer.nsi — installs the full staged package + a real uninstaller + ARP entry", () => {
  const nsi = bytes(NSI).toString("utf8");
  for (const line of [
    'File "${HEM_SRC_DIR}\\hem-manager.exe"',
    'File "${HEM_SRC_DIR}\\install-tailscale.ps1"',
    'File "${HEM_SRC_DIR}\\README-WINDOWS-FA.txt"',
    'File /r "${HEM_SRC_DIR}\\ui"',
    'File /r "${HEM_SRC_DIR}\\installer"',
    'File /r "${HEM_SRC_DIR}\\vendor"',
  ]) {
    expect(nsi).toContain(line);
  }
  expect(nsi).toContain('WriteUninstaller "$INSTDIR\\uninstall.exe"');
  // The ARP key is built from ${APPNAMENOSS} ("HeadscaleEasyManager") — the
  // Windows CI verifies the fully-expanded registry key at install time.
  expect(nsi).toContain(
    '!define ARPHKEY       "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${APPNAMENOSS}"',
  );
  expect(nsi).toContain('"${ARPHKEY}"');
  expect(nsi).toContain("EstimatedSize");
  // Farsi-first wizard (RTL), English second — both NSIS official language files.
  expect(nsi).toContain('!insertmacro MUI_LANGUAGE "Farsi"');
  expect(nsi).toContain('!insertmacro MUI_LANGUAGE "English"');
  // The wizard cannot be compiled with bare makensis (no defines) — the guard
  // exists so a hand-run that silently misnames the output cannot happen.
  expect(nsi).toContain("!ifndef HEM_SETUP_VERSION");
});

test("T8d build-installer.sh — exists, executable bit set, and mentions its prerequisites", () => {
  const p = path.join(PKG, "build-installer.sh");
  expect(fs.existsSync(p)).toBe(true);
  // The +x bit is committed in git (mode 100755). Windows checkouts cannot
  // represent it on NTFS — there the bit is checked only through git itself
  // (and the script is always invoked via `bash <script>` anyway).
  if (process.platform !== "win32") {
    const mode = fs.statSync(p).mode;
    expect(mode & 0o111).not.toBe(0); // executable
  }
  const text = bytes(p).toString("utf8");
  expect(text).toContain("HEM_SETUP_VERSION");
  expect(text).toContain("HEM_OUTFILE");
  expect(text).toContain("HEM_SRC_DIR");
  expect(text).toContain("makensis");
  expect(text).toContain("cygpath"); // Windows CI host needs native paths
});
