// Portable parser tests for jobstream.ts — pure functions, no server needed
// (added in the beta.8 firewall-audit task; runs in CI on both jobs).
import { describe, expect, test } from "bun:test";
import { detectFinalState, parseStepLine } from "../src/jobstream";

describe("parseStepLine", () => {
  test("start/ok/failed lines parse with stage numbers and risk", () => {
    expect(parseStepLine("[~] گام 1/17 — خوش‌آمد و معرفی")).toMatchObject({
      stage: 1, total: 17, status: "running", risk: "safe",
    });
    expect(
      parseStepLine("[✓] گام 4/17 — بررسی منابع شبکه (IP عمومی و CGNAT) — IP عمومی: 203.0.113.9"),
    ).toMatchObject({ stage: 4, status: "ok" });
    expect(parseStepLine("[✗] گام 8/17 — عنوان — دلیل شکست")).toMatchObject({
      stage: 8, status: "failed",
    });
    expect(parseStepLine("جمع‌بندی: 17 گام موفق")).toBeNull();
  });

  test("beta.8: ⏳ pending_action — install continues, a manual action remains", () => {
    const line = parseStepLine(
      "[⏳] گام 13/17 — تنظیم فایروال (اول SSH) — فایروال خارجی native مدیریت سیستم را در دست دارد؛ برای امنیت، ابزار به قواعد آن دست نمی‌زند",
    );
    expect(line).toMatchObject({
      stage: 13,
      total: 17,
      title: "تنظیم فایروال (اول SSH)",
      status: "pending_action",
      risk: "risky",
    });
    expect(line!.detail).toContain("فایروال خارجی");
  });

  test("beta.8: pending_action is never confused with needs_action (stop) or ok", () => {
    expect(parseStepLine("[!] گام 8/17 — عنوان — دلیل")!.status).toBe("needs_action");
    expect(parseStepLine("[✓] گام 3/17 — عنوان — نتیجه")!.status).toBe("ok");
    expect(parseStepLine("[⏳] گام 13/17 — عنوان — نتیجه")!.status).toBe("pending_action");
  });
});

describe("detectFinalState", () => {
  test("all five install final states + generalized pending_verification", () => {
    expect(detectFinalState("✅ نصب انجام شد و صحت آن تأیید شد.")).toBe("verified");
    expect(detectFinalState("✅ نصب کاملاً موفق است.")).toBe("full_success");
    expect(
      detectFinalState("⚠ نصب انجام شد؛ تأیید بیرونی (DNS/گواهی/پورت فایروال) هنوز کامل نیست."),
    ).toBe("pending_verification");
    expect(detectFinalState("⚠ نصب انجام شد اما سرویس آماده نیست.")).toBe("service_not_ready");
    expect(detectFinalState("✗ بخشی از عملیات شکست خورده است.")).toBe("partial_failure");
    // سازگاری به عقب: تیتر قدیمی pending_verification هم هنوز پارس می‌شود
    expect(detectFinalState("⚠ DNS یا گواهی TLS هنوز آماده نیست.")).toBe("pending_verification");
    expect(detectFinalState("…بدون نشانگر وضعیت…")).toBeNull();
  });
});
