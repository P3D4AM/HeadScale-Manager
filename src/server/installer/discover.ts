import { withOp } from "@/server/headscale/ops";
import { sys, shellQuote } from "@/server/ssh/command-builder";
import type { LoadedProfile } from "@/server/profile";

/**
 * کشف محیط سرور (مرحله ۶.۲ مأموریت) — همهٔ داده‌ها از فرمان‌های واقعی روی VPS.
 * هیچ فرضی وجود ندارد؛ ناسازگاری → blocker با علت صریح و توقف پیش از هر تغییری.
 */

export interface PortUsage {
  port: number;
  proto: "tcp" | "udp";
  process: string | null;
}

export interface DiscoverResult {
  ok: boolean;
  blockers: string[];
  warnings: string[];
  info: {
    osPretty: string | null;
    osVersion: string | null;
    arch: string | null;
    isUbuntu: boolean;
    isDebianFamily: boolean;
    memTotalMb: number | null;
    memAvailableMb: number | null;
    diskTotalGb: number | null;
    diskAvailGb: number | null;
    systemd: boolean;
    sudoWorks: "yes" | "no" | "password-needed" | "unknown";
    isRoot: boolean;
    ports: PortUsage[];
    ufw: { installed: boolean; active: boolean | null; raw: string };
    internet: string | null; // http code
    headscaleInstalled: boolean;
    headscaleVersion: string | null;
    configExists: boolean;
    caddyInstalled: boolean;
    caddyConfigExists: boolean;
    publicIp: string | null;
  };
}

export async function discover(p: LoadedProfile): Promise<DiscoverResult> {
  return withOp(p, async (run) => {
    const [osr, archRes, mem, disk, ps1, sudoTest, rootId, portsRaw, ufwRaw, inet, whichHs, hsVer, cfgLs, caddyV, caddyCfg, pubIp] =
      await Promise.all([
        run(sys.osRelease()),
        run(sys.unameArch()),
        run(sys.memInfo()),
        run(sys.diskInfo()),
        run(`ps -p 1 -o comm=`),
        run(p.sudoMode === "password" ? `sudo -S -p '' -v` : `sudo -n -v`, { stdin: undefined }),
        run(`id -u`),
        run(sys.listeningPorts()),
        run(sys.ufwStatus()),
        run(sys.internetCheck()),
        run(sys.whichHeadscale()),
        run(`headscale version 2>/dev/null | head -1 || true`),
        run(`ls -la /etc/headscale/ 2>&1 || true`),
        run(sys.caddyVersion()),
        run(`ls -la /etc/caddy/Caddyfile 2>&1 || true`),
        run(`curl -4 -fsS -m 8 https://api.ipify.org 2>/dev/null || echo NA`),
      ]);

    const osMap = new Map<string, string>();
    for (const line of osr.stdout.split("\n")) {
      const m = line.match(/^([A-Z_]+)=(.*)$/);
      if (m) osMap.set(m[1], m[2].replace(/^"|"$/g, ""));
    }
    const osPretty = osMap.get("PRETTY_NAME") ?? null;
    const osId = (osMap.get("ID") ?? "").toLowerCase();
    const osVersion = osMap.get("VERSION_ID") ?? null;
    const isUbuntu = osId === "ubuntu";
    const isDebianFamily = ["ubuntu", "debian"].includes(osId);

    const arch = archRes.stdout.trim() || null;

    const memTotalMb = numAfter(mem.stdout, "MemTotal:") != null ? Math.round(numAfter(mem.stdout, "MemTotal:")! / 1024) : null;
    const memAvailableMb = numAfter(mem.stdout, "MemAvailable:") != null ? Math.round(numAfter(mem.stdout, "MemAvailable:")! / 1024) : null;
    // df --output=size,avail: سطر آخر (بدون هدر)
    const dfLast = disk.stdout.trim().split("\n").filter(Boolean).pop() ?? "";
    const diskParts = dfLast.trim().split(/\s+/);
    const diskTotalGb = diskParts.length >= 2 && /^\d+$/.test(diskParts[0]) ? Number(diskParts[0]) / 1024 ** 3 : null;
    const diskAvailGb = diskParts.length >= 2 && /^\d+$/.test(diskParts[1]) ? Number(diskParts[1]) / 1024 ** 3 : null;

    const systemd = ps1.stdout.trim() === "systemd";
    const isRoot = rootId.stdout.trim() === "0";
    let sudoWorks: DiscoverResult["info"]["sudoWorks"] = "unknown";
    if (p.sudoMode === "none") sudoWorks = isRoot ? "yes" : "no";
    else if (p.sudoMode === "passwordless") sudoWorks = sudoTest.code === 0 ? "yes" : "no";
    else sudoWorks = sudoTest.code === 0 ? "yes" : "no";

    const ports: PortUsage[] = [];
    for (const line of portsRaw.stdout.split("\n")) {
      const m = line.match(/(?:(\S+)\s+)?\S+\s+\S+\s+(?:\S+):(\d+)\s+.*?(?:users:\(\("([^"]+)")?/);
      if (!m) continue;
      const proto = line.startsWith("udp") ? "udp" : "tcp";
      const port = Number(m[2]);
      const process = m[3] ?? null;
      if (Number.isFinite(port) && port > 0) ports.push({ port, proto, process });
    }

    const ufwInstalled = !/not found|command not found|unknown command/i.test(ufwRaw.stdout + ufwRaw.stderr);
    const ufwActive = /Status:\s*active/i.test(ufwRaw.stdout) ? true : /Status:\s*inactive/i.test(ufwRaw.stdout) ? false : null;

    const internet = inet.stdout.trim().match(/^\d{3}$/)?.[0] ?? null;
    const headscaleInstalled = whichHs.stdout.trim() !== "" || /ii\s+headscale/.test(hsVer.stdout);
    const headscaleVersion = hsVer.stdout.trim() || null;
    const configExists = !/No such file/i.test(cfgLs.stdout + cfgLs.stderr) && /config\.yaml/.test(cfgLs.stdout);
    const caddyInstalled = caddyV.stdout.trim() !== "" && !/not found/i.test(caddyV.stdout);
    const caddyConfigExists = !/No such file/i.test(caddyCfg.stdout + caddyCfg.stderr);
    const publicIp = pubIp.stdout.trim() === "NA" ? null : pubIp.stdout.trim() || null;

    // ---- blockers/warnings
    const blockers: string[] = [];
    const warnings: string[] = [];

    if (!isDebianFamily) {
      blockers.push(`سیستم‌عامل پشتیبانی‌نشده: ${osPretty ?? "نامشخص"} — فقط Ubuntu/Debian پشتیبانی می‌شود.`);
    } else if (isUbuntu) {
      const v = Number((osVersion ?? "0").split(".")[0]);
      if (v < 22) blockers.push(`نسخهٔ Ubuntu باید ۲۲.۰۴ یا بالاتر باشد (فعلی: ${osVersion ?? "نامشخص"}).`);
    } else {
      // Debian — نسخهٔ ۱۲ (bookworm) و ۱۳ (trixie) پشتیبانی رسمی.
      const v = Number((osVersion ?? "0").split(".")[0]);
      if (v > 0 && v < 12) {
        blockers.push(`نسخهٔ Debian باید ۱۲ (bookworm) یا بالاتر باشد (فعلی: ${osVersion ?? "نامشخص"}) — Debian 11 با Python 3.9 عرضه می‌شود و از حداقل Python 3.10 نمی‌گذرد.`);
      } else if (v === 0) {
        warnings.push("نسخهٔ Debian قابل تشخیص نبود — پشتیبانی رسمی برای Debian 12/13 است؛ ادامه آزمایش‌نشده تلقی می‌شود.");
      }
    }
    if (arch !== "x86_64" && arch !== "aarch64") blockers.push(`معماری پشتیبانی‌نشده: ${arch ?? "نامشخص"} (فقط amd64/arm64).`);
    if (memTotalMb != null && memTotalMb < 900) blockers.push(`RAM کمتر از ۱GB است (${memTotalMb}MB).`);
    if (diskAvailGb != null && diskAvailGb < 10) blockers.push(`فضای آزاد کمتر از ۱۰GB است (${diskAvailGb.toFixed(1)}GB).`);
    if (!systemd) blockers.push("systemd در این سرور فعال نیست — سرویس قابل راه‌اندازی با systemd نیست.");
    if (sudoWorks !== "yes") blockers.push(`دسترسی مدیریتی کاربر در دسترس نیست (sudo: ${sudoWorks}).`);
    if (internet !== "200") blockers.push(`دسترسی به منبع دانلود رسمی برقرار نیست (کد: ${internet ?? "FAIL"}).`);
    for (const needed of [
      { port: 80, proto: "tcp" as const },
      { port: 443, proto: "tcp" as const },
    ]) {
      const busy = ports.find((x) => x.port === needed.port && x.proto === needed.proto);
      if (busy) blockers.push(`پورت ${needed.port}/${needed.proto} اشغال است (${busy.process ?? "فرایند نامشخص"}) — برای سرویس کنترل آزاد لازم است.`);
    }
    if (headscaleInstalled) warnings.push(`headscale از قبل نصب است (${headscaleVersion ?? ""}) — نصب مجدد نسخهٔ انتخابی را جایگزین می‌کند.`);
    if (configExists) warnings.push("/etc/headscale/config.yaml موجود است — پیش از جایگزینی نسخهٔ فعلی با پسوند .bak حفظ می‌شود.");
    if (ufwInstalled && ufwActive) warnings.push("فایروال UFW فعال است — قواعد لازم در مرحلهٔ فایروال اضافه می‌شود.");
    if (!ufwInstalled && p.sudoMode !== "none") warnings.push("UFW نصب نیست — قواعد فایروال قابل اعمال نیست (بدون خطر برای نصب).");

    return {
      ok: blockers.length === 0,
      blockers,
      warnings,
      info: {
        osPretty,
        osVersion,
        arch,
        isUbuntu,
        isDebianFamily,
        memTotalMb,
        memAvailableMb,
        diskTotalGb: diskTotalGb != null ? Number(diskTotalGb.toFixed(1)) : null,
        diskAvailGb: diskAvailGb != null ? Number(diskAvailGb.toFixed(1)) : null,
        systemd,
        sudoWorks,
        isRoot,
        ports,
        ufw: { installed: ufwInstalled, active: ufwActive, raw: ufwRaw.stdout.slice(0, 600) },
        internet,
        headscaleInstalled,
        headscaleVersion,
        configExists,
        caddyInstalled,
        caddyConfigExists,
        publicIp,
      },
    };
  });
}

function numAfter(text: string, key: string): number | null {
  const m = text.match(new RegExp(key + "\\s+(\\d+)"));
  return m ? Number(m[1]) : null;
}

export { shellQuote };
