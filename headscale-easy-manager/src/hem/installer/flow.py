"""جریان نصب ۱۷گامی Headscale Easy Manager — قلب Installer.

هر گام با StepRunner اجرا و پس از موفقیت در state.json ثبت می‌شود تا
نصب قابل ادامه (resume) و idempotent باشد.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from hem import __version__
from hem import constants as C
from hem.core import hemlog
from hem.core.exec import is_root
from hem.core.prompts import NonInteractiveError, PromptError, confirm, select
from hem.core.runner import NeedsActionError, PendingActionError, Step, StepRunner
from hem.headscale import installer as hs_installer
from hem.headscale.config import render, validate_config, write_config
from hem.i18n import fmt
from hem.installer.answers import InstallAnswers, gather_interactive, load_from_file
from hem.network import dnscheck
from hem.network import ips as net_ips
from hem.proxy import caddy
from hem.system import firewall, packages, preflight, services

logger = hemlog.get("flow")

# گام‌های ۱۷گانه به‌ترتیب مأموریت — جمع‌آوری و اعتبارسنجی پاسخ‌ها «قبل از» نمایش
# برنامه و تأیید (گام plan همیشه پاسخ‌های واقعی در اختیار دارد).
STEP_ORDER = [
    "welcome", "preflight", "prereq", "resources", "detect_services",
    "gather", "validate", "plan", "packages", "headscale", "configure",
    "dns_https", "firewall", "start", "health", "report", "next_steps",
]

STEP_TITLES = {
    "welcome": "خوش‌آمد و معرفی",
    "preflight": "بررسی پیش‌نیازهای سرور",
    "prereq": "بررسی دسترسی‌ها و پیش‌نیاز نرم‌افزاری",
    "resources": "بررسی منابع شبکه (IP عمومی و CGNAT)",
    "detect_services": "شناسایی سرویس‌های موجود",
    "plan": "نمایش برنامه تغییرات و تأیید",
    "gather": "جمع‌آوری پاسخ‌های نصب",
    "validate": "اعتبارسنجی DNS دامنه",
    "packages": "نصب بسته‌های پایه",
    "headscale": "دانلود و نصب headscale",
    "configure": "تولید و اعتبارسنجی پیکربندی",
    "dns_https": "تنظیم پروکسی Caddy و HTTPS",
    "firewall": "تنظیم فایروال (اول SSH)",
    "start": "فعال‌سازی سرویس",
    "health": "بررسی سلامت و ساخت اولین کاربر",
    "report": "گزارش نصب",
    "next_steps": "گام‌های بعدی شما",
}

# گام‌های قابل پرش در حالت resume (بدون عارضه جانبی مهم) — جمع‌آوری/اعتبارسنجی
# و خودِ تأیید برنامه عارضه‌ای ندارند؛ در resume با ثبت ok پرش می‌خورند.
RESUME_SKIP = {"welcome", "preflight", "prereq", "resources", "gather", "validate", "plan"}

# وضعیت‌های نهایی نصب (اصلاح ۴.۴) — برچسب‌های فارسی قراردادی؛ هم در جمع‌بندی
# کنسول و هم در گزارش md (گام report) استفاده می‌شوند.
#   full_success        → نصب کاملاً موفق (سلامت داخلی + بیرونی هر دو تأیید)
#   verified            → همهٔ چک‌های الزامیِ این پیکربندی پاس شد (بدون HTTPS بیرونی)
#   pending_verification→ DNS یا گواهی TLS هنوز آماده نیست (بیرونی تأییدنشده)
#   service_not_ready   → سرویس فعال نیست یا سلامت محلی پاس نشد
#   partial_failure     → بخشی از گام‌ها شکست خورد
FINAL_STATES = ("verified", "service_not_ready", "pending_verification", "partial_failure", "full_success")

# پنجرهٔ تلاش مجدد چک بیرونی HTTPS (اصلاح تسک ۲۶) — صدور گواهی Let's Encrypt
# روی نصبِ تازه معمولاً چند ده ثانیه پس از راه‌اندازی Caddy طول می‌کشد؛ چکِ
# تک‌تیریِ بلافاصله بعد از استارت، نصبِ کاملاً سالم را به‌اشتباه
# «تأییدنشده» (کد ۴) گزارش می‌کرد. معیار موفقیت همان پاسخ ۲۰۰ است — فقط
# پنجرهٔ منصفانه‌ای برای برقرارشدنش داده می‌شود؛ خطا نادیده گرفته نمی‌شود.
HTTPS_RETRY_ATTEMPTS = 6   # جمعاً ~۲ دقیقه پنجره (هر تلاش + فاصلهٔ ۱۵ ثانیه‌ای)
HTTPS_RETRY_DELAY = 15.0
LOCAL_RETRY_ATTEMPTS = 3   # سرویس همین حالا start شده؛ چند تلاش کوتاه
LOCAL_RETRY_DELAY = 5.0

# تست‌ها این را با no-op جایگزین می‌کنند تا پنجرهٔ تلاش مجدد تست را کند نکند.
_sleep = time.sleep


def _probe_http(url: str, attempts: int, delay: float) -> tuple[bool, str]:
    """GET با تلاش مجدد — (پاسخ‌گرفته، آخرین خطا) را برمی‌گرداند.

    فقط لایهٔ شبکه/HTTP را می‌سنجد و نتیجه را جعل نمی‌کند: اگر پس از همهٔ
    تلاش‌ها هم پاسخ ۲۰۰ نیامد، همان شکست واقعی برگردانده می‌شود تا وضعیت
    «تأییدنشده» صادقانه بماند.
    """
    import urllib.request

    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                if resp.status == 200:
                    return True, ""
                last_error = f"HTTP {resp.status}"
        except OSError as exc:
            last_error = str(exc) or exc.__class__.__name__
        if attempt < attempts:
            print(
                "  "
                + fmt(
                    "http_retry_wait",
                    err=last_error,
                    n=attempt + 1,
                    total=attempts,
                    delay=int(delay),
                )
            )
            _sleep(delay)
    return False, last_error


class InstallCancelled(RuntimeError):
    """کاربر نصب را لغو کرد."""


class PlanConsentError(RuntimeError):
    """در حالت غیرتعاملی، تأیید اجرای برنامه فقط با --yes صریح ممکن است.

    وجود فایل پیکربندی رضایت ضمنی نیست؛ کد خروج قراردادی EXIT_NO_CONFIRM است.
    """

    def __init__(self, message: str | None = None):
        super().__init__(message or fmt("need_explicit_yes"))


@dataclass
class StateManager:
    """مدیریت /etc/hem/state.json — ثبت پیشرفت و کارهای انجام‌شده توسط ابزار."""

    path: Path = field(default_factory=lambda: Path(C.STATE_FILE))
    data: dict = field(default_factory=dict)

    def __post_init__(self):
        self.data = {
            "steps": {},
            "installed_services": [],
            "firewall_rules_added": [],
            "caddy_block": False,
        }
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError):
                logger.warning("state.json موجود قابل خواندن نبود؛ از نو شروع می‌شود.")

    def mark(self, step: str, status: str) -> None:
        """ثبت وضعیت یک گام."""
        self.data.setdefault("steps", {})[step] = status
        self.data["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")

    def step_status(self, step: str) -> str:
        """وضعیت ثبت‌شده یک گام."""
        return (self.data.get("steps") or {}).get(step, "")

    def save(self) -> None:
        """ذخیره state با دسترسی ۶۰۰."""
        self.data["hem_version"] = __version__
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)
        import os

        os.chmod(self.path, 0o600)

    def append_unique(self, key: str, value) -> None:
        """افزودن مقدار به یک لیست state بدون تکرار."""
        lst = self.data.setdefault(key, [])
        if value not in lst:
            lst.append(value)


class InstallFlow:
    """اجرای کل جریان نصب با ۱۷ گام."""

    def __init__(self, config_file: str | None = None, non_interactive: bool = False,
                 dry_run: bool = False, install_dir: str = C.DEFAULT_INSTALL_DIR,
                 assume_yes: bool = False):
        self.config_file = config_file
        self.non_interactive = non_interactive
        self.dry_run = dry_run
        self.install_dir = install_dir
        # تأیید صریح برنامه تغییرات (--yes) — در غیرتعاملی تنها راهِ رضایت است.
        self.assume_yes = assume_yes
        # پرچم «نبودِ رضایت صریح در گام plan» — در run() به کد EXIT_NO_CONFIRM تبدیل می‌شود.
        self.plan_consent_missing = False
        self.state = StateManager()
        self.answers: InstallAnswers | None = None
        self.resources: dict = {}
        self.existing: dict = {}
        self.mode = "fresh"  # fresh | resume | repair | adopt
        self.preflight_report = None
        # بسته‌هایی که گام‌های همین اجرا «نصب/برنامه‌ریزی نصب» کرده‌اند — در
        # dry-run منبع حقیقت شبیه‌سازی است (which() هنوز None است؛ بدون این،
        # گام فایروال نصب ufw را دوباره برنامه‌ریزی می‌کرد).
        self.sim_installed: set[str] = set()
        # نتیجهٔ بازرسی فایروال (فقط-خواندنی) برای نمایش صادقانه در گام plan.
        self._fw_decision = None

    # ├── ورودی جریان ---------------------------------------------------------

    def run(self) -> int:
        """اجرای جریان — کد خروج مطابق قرارداد hsctl."""
        try:
            self._decide_mode()
        except InstallCancelled:
            print(fmt("install_cancelled"))
            return C.EXIT_NO_CONFIRM
        except (PromptError, NonInteractiveError) as exc:
            print(f"✗ {exc}")
            return C.EXIT_NO_CONFIRM

        if self.mode == "adopt":
            return self._run_adopt()

        runner = StepRunner(title="نصب Headscale Easy Manager", total=len(STEP_ORDER))
        handlers = {
            "welcome": self._step_welcome,
            "preflight": self._step_preflight,
            "prereq": self._step_prereq,
            "resources": self._step_resources,
            "detect_services": self._step_detect_services,
            "plan": self._step_plan,
            "gather": self._step_gather,
            "validate": self._step_validate,
            "packages": self._step_packages,
            "headscale": self._step_headscale,
            "configure": self._step_configure,
            "dns_https": self._step_dns_https,
            "firewall": self._step_firewall,
            "start": self._step_start,
            "health": self._step_health,
            "report": self._step_report,
            "next_steps": self._step_next_steps,
        }

        try:
            for name in STEP_ORDER:
                if (
                    self.mode == "resume"
                    and name in RESUME_SKIP
                    and self.state.step_status(name) == "ok"
                ):
                    runner.steps.append(Step(f"[از قبل کامل] {STEP_TITLES[name]}", status="ok"))
                    continue
                risk = "safe"
                if name in ("configure", "dns_https", "firewall", "start"):
                    risk = "risky"
                elif name in ("headscale", "packages"):
                    risk = "risky"
                ok = runner.run(Step(STEP_TITLES[name], risk=risk), handlers[name])
                step_status = runner.steps[-1].status if runner.steps else "failed"
                if ok:
                    # «اقدام پس از نصب» هم ادامهٔ جریان است (نصب متوقف نمی‌شود)؛
                    # اما در state هرگز «ok» ثبت نمی‌شود — نه شکست، نه موفقیت کاذب.
                    self.state.mark(name, step_status if step_status == "pending_action" else "ok")
                    if not self.dry_run:
                        self._safe_save_state()
                    continue
                self.state.mark(name, "failed" if step_status == "failed" else "needs_action")
                if not self.dry_run:
                    self._safe_save_state()
                # مرز تأیید برنامه (plan): نبودِ رضایت صریح = لغو (کد ۵) نه خطای سیستمی.
                # پیام فارسی خودش توسط runner چاپ شده است؛ اینجا فقط کد خروج درست می‌شود.
                if name == "plan" and self.plan_consent_missing:
                    return C.EXIT_NO_CONFIRM
                break
        except InstallCancelled:
            print(fmt("install_cancelled"))
            return C.EXIT_NO_CONFIRM

        complete = runner.summary()
        # ── وضعیت نهایی صادقانه (اصلاح ۴.۴ + بازطراحی فایروال) ──────────
        # پیام «نصب کامل شد» فقط وقتی مجاز است که وضعیت واقعاً verified/full_success
        # باشد؛ در غیر این صورت سرِگروهِ وضعیت مربوط چاپ می‌شود.
        if self.dry_run:
            if complete:
                print(
                    "✓ [dry-run] شبیه‌سازی کامل نصب تا انتها انجام شد — "
                    f"{fmt('dry_run_notice')}"
                )
                # اقدامات باقی‌مانده (مثلاً فایروال نیازمند بررسی دستی) صادقانه
                # اعلام می‌شوند — این «شکست» نیست، ولی شبیه‌سازی هم پنهانش نمی‌کند.
                fw_pending = self.state.data.get("firewall") or {}
                if fw_pending.get("pending_action"):
                    for reason in fw_pending.get("pending_reasons") or []:
                        print(f"  ⏳ [dry-run] اقدام پس از نصب: {reason}")
                    for instr in fw_pending.get("manual_instructions") or []:
                        print(f"     {instr}")
                return C.EXIT_OK
            print("✗ [dry-run] شبیه‌سازی ناتمام ماند — موارد بالا را رفع و دوباره اجرا کنید.")
            return C.EXIT_ERROR

        final_state = "partial_failure" if not complete else self._final_install_state()
        self.state.data["final_status"] = final_state
        self._safe_save_state()
        print("─" * 60)
        headline = {
            "verified": "✅ " + fmt("final_verified"),
            "service_not_ready": "⚠ " + fmt("final_service_not_ready"),
            "pending_verification": "⚠ " + fmt("final_pending_verification"),
            "partial_failure": "✗ " + fmt("final_partial_failure"),
            "full_success": "✅ " + fmt("final_full_success"),
        }[final_state]
        print(headline)
        if final_state == "pending_verification":
            # یادداشت صادقانه: تا آماده‌شدن DNS/گواهی/فایروال، دسترسی بیرونی تأییدنشده است.
            print(f"  {fmt('final_pending_note')}")
            # علت دقیق هر بررسیِ شکست‌خورده، مستقل و شفاف (اصلاح تسک ۲۶ + بازطراحی
            # فایروال): DNS و فایروال ممکن است «همزمان» نیازمند اقدام باشند.
            h = self.state.data.get("health") or {}
            if h.get("use_https") and not h.get("https_ok"):
                https_url = h.get("https_url") or f"https://{self.answers.domain}/health"
                print("  " + fmt("final_pending_reason_https", url=https_url,
                                err=h.get("https_error") or "—"))
                print("  " + fmt("final_pending_fix_https", url=https_url))
            if self.state.data.get("dns_ok") is not True:
                print("  " + fmt("final_pending_reason_dns"))
                print("  " + fmt("final_pending_fix_dns"))
            fw = self.state.data.get("firewall") or {}
            if fw.get("pending_action"):
                for reason in fw.get("pending_reasons") or []:
                    print("  " + fmt("fw_final_pending_reason", reason=reason))
                for instr in fw.get("manual_instructions") or []:
                    print(f"     {instr}")
        if final_state == "service_not_ready":
            print("  وضعیت سرویس: systemctl status headscale   |   عیب‌یابی: hsctl doctor")
        print("  وضعیت کامل: hsctl status   |   عیب‌یابی: hsctl doctor")
        if final_state == "partial_failure":
            print(
                "برای ادامه بعد از رفع مشکل، همین دستور را دوباره اجرا کنید؛ "
                "گام‌های انجام‌شده تکرار نمی‌شوند:  sudo hsctl install"
            )
            return C.EXIT_ERROR
        if final_state in ("verified", "full_success"):
            return C.EXIT_OK
        # service_not_ready / pending_verification → کد ۴ (FACTS §10):
        # سرویس/زیرساخت موردنیاز هنوز آماده/تأیید نیست.
        return C.EXIT_MISSING

    # ├── تصمیم حالت ------------------------------------------------------------

    def _decide_mode(self) -> None:
        """تشخیص نصب موجود/ناتمام و انتخاب حالت (ادامه/تعمیر/مدیریت/لغو)."""
        has_state = bool(self.state.data.get("steps"))
        hs_installed = hs_installer.is_installed()

        if not has_state and not hs_installed:
            self.mode = "fresh"
            return

        if has_state:
            done = [k for k, v in (self.state.data.get("steps") or {}).items() if v == "ok"]
            print(f"⚠ نصب ناتمام/موجود شناسایی شد (state.json: {len(done)} گام ثبت‌شده).")
            if self.non_interactive:
                self.mode = "resume"
                print("  حالت خودکار: ادامه نصب از گام‌های باقی‌مانده.")
                return
            choice = select(
                "چه کاری انجام شود؟",
                [
                    ("resume", "ادامه نصب ناتمام (گام‌های کامل پرش می‌شوند)"),
                    ("repair", "تعمیر/اجرای دوباره همه گام‌ها (داده‌ها حفظ می‌شوند)"),
                    ("cancel", "لغو"),
                ],
            )
        else:
            ver = hs_installer.current_version() or "نامشخص"
            print(f"⚠ نصب headscale موجود شناسایی شد (نسخه {ver}) ولی state ابزار نیست.")
            if self.non_interactive:
                self.mode = "adopt"
                print("  حالت خودکار: «مدیریت نصب موجود» — هیچ چیز دوباره نصب/بازنویسی نمی‌شود.")
                return
            choice = select(
                "چه کاری انجام شود؟",
                [
                    ("adopt", "مدیریت نصب موجود (اعتبارسنجی پیکربندی + بررسی سلامت — بدون خرابکاری)"),
                    ("fresh", "نصب تمیز (پکیج دوباره نصب می‌شود؛ داده‌ها سرجایشان می‌مانند)"),
                    ("cancel", "لغو"),
                ],
            )
        if choice == "cancel":
            raise InstallCancelled()
        self.mode = choice

    def _run_adopt(self) -> int:
        """حالت مدیریت نصب موجود — فقط اعتبارسنجی و سلامت، بدون تغییر مخرب."""
        runner = StepRunner(title="مدیریت نصب موجود headscale", total=4)

        def _detect(step):
            self._step_detect_services(step)

        def _validate_cfg(step):
            if not Path(C.HEADSCALE_CONFIG_PATH).exists():
                raise NeedsActionError(
                    f"پیکربندی {C.HEADSCALE_CONFIG_PATH} وجود ندارد؛ نصب موجود ناقص است."
                )
            ok, message = validate_config()
            if not ok:
                raise NeedsActionError(f"configtest رد شد: {message}")
            return "پیکربندی موجود معتبر است."

        def _health(step):
            if not services.service_active(C.HEADSCALE_UNIT):
                services.systemctl("start", C.HEADSCALE_UNIT)
            if not services.wait_healthy(C.HEADSCALE_UNIT, 60):
                raise NeedsActionError("سرویس headscale بالا نیامد؛ «hsctl doctor» را ببینید.")
            return "سرویس فعال و سالم است."

        def _state(step):
            self.state.data["domain"] = self._domain_from_config()
            self.state.data.setdefault("installed_services", []).append("headscale")
            self.state.mark("adopt", "ok")
            self._safe_save_state()
            return "state ابزار ساخته شد."

        steps = [
            (Step("شناسایی سرویس‌ها"), _detect),
            (Step("اعتبارسنجی پیکربندی موجود"), _validate_cfg),
            (Step("بررسی سلامت سرویس"), _health),
            (Step("ثبت در state ابزار"), _state),
        ]
        for step, fn in steps:
            if not runner.run(step, fn):
                return C.EXIT_ERROR
        runner.summary()
        return C.EXIT_OK

    # ├── گام‌ها -----------------------------------------------------------------

    def _step_welcome(self, step: Step) -> str:
        """گام ۱: خوش‌آمد."""
        print("═" * 62)
        print(f"  {C.PRODUCT_NAME_FA} ({C.PRODUCT_NAME})")
        print(f"  نسخه ابزار: {__version__} — نسخه هدف headscale: {C.PINNED_HS_VERSION}")
        print("═" * 62)
        print("این ابزار Headscale را به‌صورت امن و مرحله‌به‌مرحله نصب می‌کند:")
        print("  • دانلود بسته رسمی با راستی‌آزمایی SHA-256")
        print("  • پیکربندی استاندارد + پروکسی Caddy (گواهی TLS خودکار)")
        print("  • فایروال با حفظ دسترسی SSH + سرویس systemd")
        if self.dry_run:
            print(f"\n⚠ {fmt('dry_run_notice')}")
        return "آماده‌ایم."

    def _step_preflight(self, step: Step) -> str:
        """گام ۲: بررسی پیش‌نیازها."""
        report = preflight.run_preflight()
        self.preflight_report = report
        print(report.render())
        if not report.ok:
            raise NeedsActionError(fmt("preflight_failed"))
        return "همه بررسی‌های ضروری پاس شد."

    def _step_prereq(self, step: Step) -> str:
        """گام ۳: دسترسی‌ها و پیش‌نیاز نرم‌افزاری."""
        import sys

        problems = []
        if not is_root():
            if self.dry_run:
                # dry-run فقط برنامه‌ریزی است؛ در نصب واقعی همچنان root الزامی است.
                print("  [dry-run] اجرا بدون root — برای نصب واقعی sudo لازم است (اینجا فقط برنامه‌ریزی است).")
            else:
                problems.append("اجرای بدون root — با sudo اجرا کنید.")
        if sys.version_info < C.MIN_PYTHON:
            problems.append(f"پایتون {sys.version.split()[0]} قدیمی است (حداقل ۳.۱۰).")
        try:
            import yaml  # noqa: F401
        except ImportError:
            problems.append("ماژول PyYAML نصب نیست (sudo apt install python3-yaml).")
        if problems:
            raise NeedsActionError("؛ ".join(problems))
        return "دسترسی‌ها و پیش‌نیازها کامل است."

    def _step_resources(self, step: Step) -> str:
        """گام ۴: منابع شبکه — IP عمومی و هشدار CGNAT."""
        v4, v6 = net_ips.server_addresses()
        public = net_ips.public_ip_from_api()
        self.resources["ips"] = v4 + ([public] if public and public not in v4 else [])
        print(f"  آدرس‌های سرور: {', '.join(v4) or '—'}")
        print(f"  IP عمومی: {public or 'نامشخص (دسترسی به api.ipify.org نبود)'}")
        if public and net_ips.is_cgnat(public):
            print("  ⚠ IP عمومی در رنج CGNAT است — برای «سرور» باید IP عمومی واقعی داشته باشید.")
        return f"IP عمومی: {public or 'نامشخص'}"

    def _step_detect_services(self, step: Step) -> str:
        """گام ۵: شناسایی سرویس‌های موجود (headscale/caddy/nginx)."""
        from hem.network import ports as net_ports

        found = {}
        for name in ("headscale", "caddy", "nginx"):
            found[name] = {
                "package": packages.dpkg_installed(name),
                "active": services.service_active(f"{name}.service"),
            }
        self.existing = found
        print("  سرویس‌های شناسایی‌شده:")
        for name, info in found.items():
            if info["package"] or info["active"]:
                print(
                    f"    • {name}: بسته={'نصب' if info['package'] else 'نه'}، "
                    f"سرویس={'فعال' if info['active'] else 'غیرفعال'}"
                )
        # تداخل پورت با nginx یا هر سرویس غیر caddy
        conflicts = []
        for port in (C.PORT_HTTP, C.PORT_HTTPS):
            owner = net_ports.port_taken_by(port, "tcp")
            if owner and "caddy" not in owner and "headscale" not in owner:
                conflicts.append(f"پورت {port} در اختیار «{owner}» است")
        if conflicts:
            raise NeedsActionError(
                "تداخل پورت: " + "؛ ".join(conflicts) +
                " — ابتدا آن سرویس را متوقف/حذف کنید یا پورت‌ها را آزاد کنید."
            )
        return "بدون تداخل پورت."

    def _step_plan(self, step: Step) -> str:
        """گام ۸: نمایش برنامه تغییرات و تأیید کاربر.

        همیشه بعد از gather اجرا می‌شود؛ پس پاسخ‌های واقعی در اختیار است
        (هک پیش‌نمایش `_load_or_gather_for_plan` حذف شد).
        """
        if self.answers is None:
            # محافظ: gather همیشه قبل از plan است؛ این شاخه نباید رخ دهد.
            raise NeedsActionError(
                "پاسخ‌های نصب قبل از نمایش برنامه باید جمع‌آوری شده باشند (گام gather)."
            )
        ans = self.answers
        lines = ["برنامه تغییرات:"]
        pkgs = ["sqlite3", "curl"]
        if ans.effective_firewall_policy == "ufw":
            pkgs.append("ufw" if not firewall.ufw_status() or firewall.ufw_status() == "not-installed" else "ufw (نصب است)")
        if ans.caddy_mode == "install" and not caddy.caddy_installed():
            pkgs.append("caddy (از مخزن رسمی)")
        lines.append("  • بسته‌ها: " + "، ".join(pkgs))
        version, sha = hs_installer.resolve_target_version(ans.headscale_version or None)
        self.resources["target_version"] = version
        self.resources["target_sha256"] = sha
        lines.append(f"  • دانلود headscale {version} + راستی‌آزمایی SHA-256 و نصب deb")
        lines.append(f"  • نوشتن {C.HEADSCALE_CONFIG_PATH} (از فایل فعلی پشتیبان گرفته می‌شود)")
        if ans.caddy_mode != "skip":
            lines.append("  • افزودن بلوک سایت به Caddyfile (بین مارکرهای اختصاصی، idempotent)")
        else:
            lines.append("  • بدون پروکسی Caddy (حالت skip)")
        # فایروال — نمایش صادقانه بر اساس سیاست انتخابی و وضعیت واقعی سرور
        # (بازرسی فقط-خواندنی؛ همین تصویر در گام ۱۳ دوباره گرفته می‌شود).
        self._fw_decision = firewall.classify_firewall(firewall.inspect_firewall())
        fw_policy = ans.effective_firewall_policy
        if fw_policy == "unmanaged":
            lines.append("  • فایروال: مدیریت کاملاً با شماست — ابزار هیچ تغییری نمی‌کند؛ نیازهای پورت در گزارش نصب اعلام می‌شود")
        elif fw_policy == "keep":
            lines.append("  • فایروال: فایروال موجود دست‌نخورده می‌ماند (سیاست keep) — پورت‌های لازم در گزارش اعلام می‌شوند")
        else:
            rules = [f"{ans.ssh_port or firewall.detect_ssh_port() or 22}/tcp (اول SSH!)", "80/tcp", "443/tcp"]
            if ans.embedded_derp:
                rules.append("3478/udp")
            if self._fw_decision.managed_by in ("firewalld", "native") and self._fw_decision.restrictive:
                lines.append(
                    "  • فایروال: فایروال خارجیِ محدودکننده "
                    f"({self._fw_decision.managed_by}) مدیریت سیستم را در دست دارد — قواعدش حفظ می‌شود؛ "
                    "پورت‌های " + "، ".join(rules) + " به‌عنوان اقدام دستی گزارش می‌شود (نصب متوقف نمی‌شود)"
                )
            else:
                lines.append("  • فایروال UFW: allow " + "، ".join(rules) + " + فعال‌سازی در صورت نیاز")
        lines.append(f"  • فعال‌سازی سرویس systemd و ساخت کاربر اول: {ans.first_user}")
        if self.existing.get("headscale", {}).get("package"):
            lines.append("  ⚠ بسته headscale از قبل نصب است — همین نسخه/دوباره نصب می‌شود و داده‌ها می‌مانند.")
        print("\n".join(lines))
        # تأیید برنامه — مرز رضایت صریح:
        if self.assume_yes:
            # رضایت صریح --yes (در هر دو حالت تعاملی/غیرتعاملی معتبر است)
            print("  ✓ برنامه با تأیید صریح (--yes) پذیرفته شد.")
        elif self.non_interactive:
            # بدون --yes صریح، اجرای برنامه در حالت غیرتعاملی مجاز نیست؛
            # وجود فایل پیکربندی رضایت ضمنی نیست.
            self.plan_consent_missing = True
            raise PlanConsentError()
        elif not confirm("\nبرنامه بالا اجرا شود؟", default=False):
            raise InstallCancelled()
        return "تأیید شد."

    def _step_gather(self, step: Step) -> str:
        """گام ۶: جمع‌آوری پاسخ‌ها (فایل پیکربندی یا تعاملی) — قبل از plan."""
        if self.config_file:
            self.answers = load_from_file(self.config_file)
            print(f"  پاسخ‌ها از فایل خوانده شد: {self.config_file}")
        elif self.non_interactive:
            raise NeedsActionError(
                "حالت غیرتعاملی بدون --config ممکن نیست؛ فایل پاسخ‌ها را بدهید "
                "(نمونه: examples/hem-install.conf.example)."
            )
        else:
            self.answers = gather_interactive(
                preflight=self.preflight_report, state=self.state.data
            )
        self.answers.install_dir = self.install_dir
        self.answers.dry_run = self.dry_run
        if not self.dry_run:
            self.answers.save()
            print(f"  پاسخ‌ها ذخیره شد: {C.ANSWERS_FILE}")
        # ذخیره خلاصه برای پیش‌نمایش plan در اجرای مجدد
        self.state.data["answers_summary"] = {
            k: v for k, v in self.answers.to_dict().items() if k != "cameras"
        }
        self.state.data["domain"] = self.answers.domain
        return f"دامنه: {self.answers.domain}"

    def _step_validate(self, step: Step) -> str:
        """گام ۷: اعتبارسنجی DNS دامنه — قبل از plan."""
        ans = self.answers
        result = dnscheck.check_domain(ans.domain, self.resources.get("ips") or net_ips.server_addresses()[0])
        print(f"  {result.advice}")
        if result.ok:
            self.state.data["dns_ok"] = True
            return "DNS درست است."
        self.state.data["dns_ok"] = False
        if self.non_interactive:
            print("  ⚠ ناهمخوانی DNS — نصب ادامه می‌یابد ولی تا درست‌شدن آن، HTTPS کار نمی‌کند.")
            return "ادامه با نیاز-اقدام (DNS بعداً درست شود)."
        choice = select(
            "  ادامه نصب با این وضعیت؟",
            [
                ("continue", "ادامه بده؛ بعداً خودم DNS را درست می‌کنم"),
                ("cancel", "لغو نصب"),
            ],
        )
        if choice == "cancel":
            raise InstallCancelled()
        return "ادامه با نیاز-اقدام (DNS بعداً درست شود)."

    def _step_packages(self, step: Step) -> str:
        """گام ۹: نصب بسته‌های پایه (sqlite3، curl، ufw فقط با سیاست ufw، caddy طبق حالت)."""
        ans = self.answers
        packages.apt_update(dry_run=self.dry_run)
        base = ["sqlite3", "curl"]
        # فقط سیاست «مدیریت با UFW» بستهٔ ufw را لازم دارد؛ keep/unmanaged هرگز.
        if ans.effective_firewall_policy == "ufw" and firewall.ufw_status() == "not-installed":
            base.append("ufw")
        packages.apt_install(base, dry_run=self.dry_run)
        for name in base:
            self.state.append_unique("installed_services", name)
            # در dry-run هم ثبت می‌شود تا شبیه‌سازی بداند «در نصب واقعی این بسته
            # موجود خواهد بود» (رفع برنامه‌ریزی تکراری در گام فایروال).
            self.sim_installed.add(name)

        if ans.caddy_mode == "install":
            if caddy.caddy_installed():
                print("  Caddy از قبل نصب است؛ نصب مجدد لازم نیست.")
            else:
                caddy.install_caddy(dry_run=self.dry_run)
                self.state.append_unique("installed_services", "caddy")
        elif ans.caddy_mode == "reuse":
            if not caddy.caddy_installed():
                raise NeedsActionError(
                    "حالت reuse انتخاب شده ولی Caddy نصب نیست؛ حالت install را انتخاب کنید."
                )
            print("  Caddy موجود استفاده می‌شود (فقط بلوک ما اضافه می‌شود).")
        else:
            print("  حالت skip: بدون پروکسی Caddy ادامه می‌دهیم.")
        return "بسته‌ها آماده‌اند."

    def _step_headscale(self, step: Step) -> str:
        """گام ۱۰: دانلود + راستی‌آزمایی «الزامی» + نصب بستهٔ headscale (اصلاح ۴.۵).

        SHA-256 در همهٔ مسیرها الزامی است (تعاملی/غیرتعاملی، نصب تازه/ارتقا،
        dry-run). اگر checksum رسمی برای نسخه+معماری دقیق به‌دست نیاید، همین‌جا
        با NeedsActionError متوقف می‌شویم — هیچ گزینهٔ «ادامه بدون چک‌سام» وجود
        ندارد (این یک الزام امنیتی است).
        """
        ans = self.answers
        version = self.resources.get("target_version")
        sha256 = self.resources.get("target_sha256")
        if not version or not sha256:
            # resolve_target_version در نبود checksum رسمی خودش متوقف می‌کند.
            version, sha256 = hs_installer.resolve_target_version(ans.headscale_version or None)
        current = hs_installer.current_version()
        if current == version:
            print(f"  headscale نسخهٔ {current} از قبل نصب است؛ دانلود لازم نیست.")
            self.state.data["version"] = current
            return f"نسخهٔ {current} موجود است."
        if sha256 is None:  # محافظ دفاعی — resolve دیگر هرگز None برنمی‌گرداند
            raise NeedsActionError(fmt("checksum_mandatory"))

        arch = hs_installer._arch()
        from hem.headscale import releases

        url = releases.deb_url(version, arch)
        dest = Path("/var/tmp") / f"hem-headscale-{version}-{arch}.deb"
        print(f"  دانلود {url}")
        if not self.dry_run:
            hs_installer.download(url, dest, expected_sha256=sha256)
            hs_installer.install_deb(dest)
            installed = hs_installer.current_version()
            if installed != version:
                raise NeedsActionError(
                    f"نسخهٔ نصب‌شده ({installed}) با نسخهٔ هدف ({version}) یکی نیست."
                )
        else:
            print(f"[dry-run] دانلود → {dest} و نصب با apt (راستی‌آزمایی SHA-256 الزامی)")
        self.state.data["version"] = version
        return f"headscale {version} نصب شد."

    def _step_configure(self, step: Step) -> str:
        """گام ۱۱: تولید پیکربندی + configtest."""
        content = render(self.answers.to_config_params())
        write_config(C.HEADSCALE_CONFIG_PATH, content, dry_run=self.dry_run)
        ok, message = validate_config(dry_run=self.dry_run)
        if not ok:
            raise NeedsActionError(
                f"configtest رد شد: {message}\n"
                "  فایل پشتیبان (.hem-backup-*) کنار config.yaml نگه داشته شده است."
            )
        return "پیکربندی نوشته شد و معتبر است."

    def _step_dns_https(self, step: Step) -> str:
        """گام ۱۲: بلوک Caddy + validate + reload (idempotent)."""
        if self.answers.caddy_mode == "skip":
            return "بدون پروکسی (skip) — رد شد."
        caddyfile = caddy.get_caddyfile_path()
        backup = caddy.backup_caddyfile(caddyfile, dry_run=self.dry_run)
        if backup:
            print(f"  پشتیبان Caddyfile: {backup}")
        changed = caddy.inject_site_block(self.answers.domain, caddyfile, dry_run=self.dry_run)
        print("  بلوک سایت " + ("به‌روزرسانی/افزوده شد." if changed else "از قبل درست است."))
        ok, message = caddy.validate_caddy(caddyfile, dry_run=self.dry_run)
        if not ok:
            if backup and not self.dry_run:
                import shutil as _shutil

                _shutil.copy2(backup, caddyfile)
                print("  ⚠ Caddyfile نامعتبر بود؛ نسخه پشتیبان بازگردانده شد.")
            raise NeedsActionError(f"caddy validate رد شد: {message}")
        if not self.dry_run:
            if not services.service_active(C.CADDY_UNIT):
                services.systemctl("enable", C.CADDY_UNIT)
                services.systemctl("start", C.CADDY_UNIT)
            else:
                caddy.reload_caddy()
        self.state.data["caddy_block"] = True
        return "پروکسی HTTPS فعال شد."

    def _step_firewall(self, step: Step) -> str:
        """گام ۱۳: فایروال طبق سیاست — «اقدام پس از نصب» نصب را متوقف نمی‌کند.

        سه سیاست (بازطراحی تسک Debian 12):
          * uwf/keep/unmanaged — جزئیات در hem.system.firewall.configure_firewall.
        تفاوت واقعی بین «شکست عملیات»، «انجام با نیاز به اقدام دستی» و «موفقیت
        کامل» حفظ می‌شود: اقدام دستی = PendingActionError (نصب ادامه می‌یابد؛
        وضعیت نهایی هرگز full_success اعلام نمی‌شود)؛ خطای واقعی همان
        NeedsActionError می‌ماند.
        """
        ans = self.answers
        policy = ans.effective_firewall_policy
        ssh_port = ans.ssh_port or firewall.detect_ssh_port()
        # پورت‌های لازم از پیکربندی واقعی (ممیزی بتا.۸): Caddy فعال → 80/443؛
        # skip → پورت Listen واقعی headscale؛ 3478/udp فقط با DERP تعبیه‌شده.
        fw_kwargs = dict(
            caddy_active=ans.use_https,
            listen_port=C.PORT_HS_LISTEN,
        )
        if policy == "unmanaged":
            # سیاست C: هیچ تغییری — اما تشخیص/گزارش صادقانه انجام می‌شود
            result = firewall.configure_firewall(
                ssh_port, ans.embedded_derp, policy="unmanaged",
                dry_run=self.dry_run, state=self.state.data,
                simulate_installed=self.sim_installed, **fw_kwargs,
            )
            detected = result.managed_by
            msg = f"مدیریت فایروال با شماست (تشخیص: {detected}); نیازها در گزارش نصب"
            if result.pending_action:
                raise PendingActionError(msg)
            return msg
        if policy == "keep":
            # سیاست B: حفظ فایروال موجود — بدون هیچ تغییری
            result = firewall.configure_firewall(
                ssh_port, ans.embedded_derp, policy="keep",
                dry_run=self.dry_run, state=self.state.data,
                simulate_installed=self.sim_installed, **fw_kwargs,
            )
            if result.pending_action:
                raise PendingActionError(
                    "فایروال موجود حفظ شد؛ پورت‌های لازم نیازمند بررسی/اقدام دستی است "
                    "(جزئیات در گزارش نصب)"
                )
            return "فایروال موجود حفظ شد؛ تحلیل: مسیر ورودی محدودکننده نیست."
        # سیاست A: مدیریت با UFW (رفتار قبلی + ادامهٔ نصب در فایروال خارجی)
        result = firewall.configure_firewall(
            ssh_port, ans.embedded_derp, policy="ufw",
            dry_run=self.dry_run, state=self.state.data,
            simulate_installed=self.sim_installed, **fw_kwargs,
        )
        if result.outcome == "managed":
            if result.rules_failed:
                # موفقیت کاذب ممنوع: بعضی قواعد شکست خوردند → اقدام پس از نصب
                raise PendingActionError(
                    result.pending_reasons[0] if result.pending_reasons else "قاعده‌ای ایجاد نشد"
                )
            return "قواعد: " + "، ".join(result.rules_added) if result.rules_added else "قواعد از قبل کامل بود."
        # preserved — فایروال خارجی/تحلیل‌نشده: نصب ادامه می‌یابد؛ اقدام دستی ثبت شد
        raise PendingActionError(result.pending_reasons[0] if result.pending_reasons else "اقدام دستی فایروال")

    def _step_start(self, step: Step) -> str:
        """گام ۱۴: فعال‌سازی سرویس systemd."""
        services.daemon_reload(dry_run=self.dry_run)
        services.systemctl("enable", C.HEADSCALE_UNIT, dry_run=self.dry_run)
        services.systemctl("start", C.HEADSCALE_UNIT, dry_run=self.dry_run)
        if not self.dry_run and not services.wait_healthy(C.HEADSCALE_UNIT, timeout=90):
            logs = services.journal_logs(C.HEADSCALE_UNIT, lines=20) or []
            tail = "\n    ".join(logs[-8:])
            raise NeedsActionError(
                "سرویس headscale بالا نیامد. آخرین لاگ‌ها:\n    " + (tail or "—")
            )
        return "سرویس فعال شد."

    def _step_health(self, step: Step) -> str:
        """گام ۱۵: تست سلامت + ساخت اولین کاربر — با ثبت نتیجهٔ هر چک (اصلاح ۴.۴).

        نتیجهٔ تک‌تک چک‌ها (سلامت محلی، HTTPS بیرونی، headscale health، فعال‌بودن
        سرویس) در state ثبت می‌شود تا جمع‌بندی نهایی و گزارش md صادقانه باشند.
        """
        from hem.headscale import ctl

        local_url = f"http://127.0.0.1:{C.PORT_HS_LISTEN}/health"
        external_url = f"https://{self.answers.domain}/health"
        local_ok = False
        https_ok = False
        hs_health_ok = False
        local_error = ""
        https_error = ""
        if self.dry_run:
            print(f"[dry-run] تست سلامت محلی: {local_url}")
            if self.answers.use_https:
                print(f"[dry-run] تست سلامت بیرونی: {external_url}")
            print(f"[dry-run] ساخت اولین کاربر (در صورت نبود): {self.answers.first_user}")
        else:
            # چک محلی — در هر دو حالت (با/بدون HTTPS) سرور باید روی پورت محلی جواب بدهد.
            # چند تلاش کوتاه: سرویس همین حالا start شده و ممکن است چند ثانیه‌ای طول بکشد.
            local_ok, local_error = _probe_http(
                local_url, LOCAL_RETRY_ATTEMPTS, LOCAL_RETRY_DELAY
            )
            if local_ok:
                print(f"  ✓ سلامت محلی ({local_url}) درست بود.")
            else:
                print(
                    f"  ⚠ پاسخ {local_url} پس از {LOCAL_RETRY_ATTEMPTS} تلاش "
                    f"دریافت نشد ({local_error})."
                )
            # چک بیرونی — فقط در حالت HTTPS معنا دارد؛ با پنجرهٔ تلاش مجدد
            # (اصلاح تسک ۲۶): گواهی Let's Encrypt روی نصب تازه معمولاً تا
            # ~۲ دقیقه پس از استارت Caddy صادر می‌شود — چک تک‌تیری، نصبِ
            # سالم را به‌اشتباه «تأییدنشده» (کد ۴) می‌کرد.
            if self.answers.use_https:
                https_ok, https_error = _probe_http(
                    external_url, HTTPS_RETRY_ATTEMPTS, HTTPS_RETRY_DELAY
                )
                if https_ok:
                    print(f"  ✓ سلامت بیرونی ({external_url}) درست بود.")
                else:
                    print(
                        f"  ⚠ پاسخ {external_url} پس از {HTTPS_RETRY_ATTEMPTS} تلاش "
                        "دریافت نشد — اگر نصب تازه است، صدور گواهی چند دقیقه "
                        "طول می‌کشد."
                    )
            try:
                print("  " + ctl.health().strip().replace("\n", "\n  ")[:500])
                hs_health_ok = True
            except Exception as exc:  # noqa: BLE001
                print(f"  ⚠ headscale health خطا داد: {exc}")
            # اولین کاربر
            try:
                users = ctl.users_list()
                if not users:
                    ctl.users_create(self.answers.first_user)
                    print(f"  ✓ اولین کاربر ساخته شد: {self.answers.first_user}")
                else:
                    names = ", ".join(str(u.get("name")) for u in users[:5])
                    print(f"  کاربران موجود: {names}")
            except Exception as exc:  # noqa: BLE001
                raise NeedsActionError(f"ساخت/خواندن کاربران ناموفق بود: {exc}")
        # ثبت نتیجهٔ هر چک در state — مبنای وضعیت نهایی صادقانه (اصلاح ۴.۴)
        self.state.data["health"] = {
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "simulated": self.dry_run,
            "local_url": local_url,
            "local_ok": local_ok,
            "local_error": "" if local_ok else (local_error or "unknown"),
            "use_https": bool(self.answers.use_https),
            "https_url": external_url if self.answers.use_https else "",
            "https_ok": https_ok,
            "https_error": ""
            if (not self.answers.use_https) or https_ok
            else (https_error or "unknown"),
            "hs_health_ok": hs_health_ok,
            "service_active": (not self.dry_run) and services.service_active(C.HEADSCALE_UNIT),
            "dns_ok": self.state.data.get("dns_ok"),
        }
        return "بررسی‌های سلامت ثبت شد (نتیجهٔ نهایی در جمع‌بندی)."

    def _final_install_state(self) -> str:
        """محاسبهٔ وضعیت نهایی صادقانه از شواهد واقعی گام‌ها (ممیزی بتا.۸).

        تعریف وضعیت‌ها (قرارداد نصب):
          * full_success      → همهٔ بررسی‌های الزامی این پیکربندی با شواهد معتبر
                                پاس شده‌اند: سرویس فعال + سلامت محلی + DNS درست +
                                (در حالت HTTPS) پروب بیرونی پاس + وضعیت فایروال
                                «کاملاً انجام‌شده» (بدون اقدام دستی باقی‌مانده و
                                همهٔ پورت‌های لازمِ این پیکربندی در فایروال محلی
                                با قاعدهٔ معتبرِ مجاز شناخته شده‌اند).
          * verified          → چک‌های محلی/سلامت سرویس طبق قرارداد تأیید شده‌اند؛
                                بدون ادعای تأیید مواردی که بررسی نشده‌اند (حالت
                                بدون HTTPS، حداکثر همین است).
          * pending_verification → نصب انجام شده اما تأیید بیرونی یا یک بررسی
                                ضروری باقی مانده (DNS/گواهی/پورت‌های فایروال).
          * service_not_ready → سرویس یا سلامت محلی آماده نیست.
          * partial_failure   → گامی واقعاً شکست خورده (در run تشخیص داده می‌شود).

        اصول ممیزی:
          * پاسخ موفق HTTPS فقط «همان مسیر و پورت» را تأیید می‌کند — ملاک
            full_success برای فایروال، «همهٔ پورت‌های لازم با وضعیت معتبر» است،
            نه یک پروبِ موفق.
          * وضعیت UFW (فایروال محلی) و فایروال بیرونی مفاهیم جدا هستند؛ مجازبودن
            محلی ≠ دسترسی واقعی از اینترنت (لایه‌های VPS/NAT/SG جداگانه‌اند).
          * مسیر بدون HTTPS هم دقیقاً از همین منطق فایروال عبور می‌کند (قبلاً
            نادیده گرفته می‌شد).
        """
        h = self.state.data.get("health") or {}
        service_ok = bool(h.get("service_active"))
        local_ok = bool(h.get("local_ok"))
        https_checked = bool(h.get("use_https"))
        https_ok = bool(h.get("https_ok"))
        dns_ok = self.state.data.get("dns_ok") is True

        # ۱) سرویس/سلامت محلی — بدون این‌ها بقیه معنا ندارد
        if not service_ok or not local_ok:
            return "service_not_ready"
        # ۲) بررسی‌های الزامیِ بیرونی این پیکربندی
        if https_checked and not https_ok:
            return "pending_verification"   # علت: DNS/گواهی/پروب HTTPS
        if not dns_ok:
            return "pending_verification"   # علت: DNS
        # ۳) فایروال — همان منطق در هر دو حالت با/بدون HTTPS:
        #    اقدام دستی باقی‌مانده، قاعدهٔ شکست‌خورده یا پورت با وضعیت نامشخص/
        #    مسدودِ محلی → «بررسی ضروری باقی‌مانده» است و full_success را رد می‌کند.
        fw = self.state.data.get("firewall") or {}
        ports = fw.get("ports") or {}
        if fw.get("pending_action") or fw.get("rules_failed"):
            return "pending_verification"   # علت: فایروال (مستقل از DNS/TLS)
        if ports:
            bad = [p for p, s in ports.items() if s not in ("allowed-by-hem", "allowed-local")]
            if bad:
                return "pending_verification"   # علت: پورت‌های مسدود/نامشخص
        # ۴) همهٔ بررسی‌های الزامی این پیکربندی پاس شد:
        #    حالت HTTPS → پروب بیرونی هم پاس بوده → full_success؛
        #    حالت بدون HTTPS → حداکثر ادعا «verified» است (بیرونی اصلاً بررسی
        #    نشده — ادعای بیش از این صادقانه نیست).
        if https_checked and https_ok:
            return "full_success"
        return "verified"

    def _step_report(self, step: Step) -> str:
        """گام ۱۶: ذخیره گزارش نصب."""
        report_dir = Path(C.LOG_DIR)
        path = report_dir / f"install-report-{time.strftime('%Y%m%d-%H%M%S')}.md"
        lines = [
            "# گزارش نصب — Headscale Easy Manager",
            f"- تاریخ: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- نسخه ابزار: {__version__}",
            f"- نسخه headscale: {self.state.data.get('version', '—')}",
            f"- دامنه: {self.answers.domain}",
            f"- URL سرور: {self.answers.server_url}",
            f"- MagicDNS: {self.answers.magic_dns_base}",
            f"- حالت Caddy: {self.answers.caddy_mode}",
            f"- DERP تعبیه‌شده: {'فعال' if self.answers.embedded_derp else 'غیرفعال'}",
            f"- قواعد فایروال: {', '.join(self.state.data.get('firewall_rules_added') or []) or '—'}",
            "",
            "## گام‌های انجام‌شده",
        ]
        for s in STEP_ORDER:
            status = self.state.step_status(s)
            if status:
                status_fa = {
                    "ok": "موفق",
                    "pending_action": "انجام شد؛ اقدام پس از نصب باقی مانده",
                    "needs_action": "نیازمند اقدام",
                    "failed": "ناموفق",
                }.get(status, status)
                lines.append(f"- {STEP_TITLES[s]}: {status_fa}")
        # وضعیت فایروال — نوع، سیاست، پورت‌ها و اقدامات باقی‌مانده (بازطراحی فایروال).
        # صادقانه: فعال‌بودن سرویس روی پورت ≠ بازبودن پورت از اینترنت.
        h = self.state.data.get("health") or {}
        fw = self.state.data.get("firewall") or {}
        if fw:
            detected = fw.get("detected") or {}
            lines.append("")
            lines.append("## فایروال")
            lines.append(f"- سیاست انتخابی: {fw.get('policy', '—')}")
            manager_map = {
                "ufw": "UFW", "firewalld": "firewalld", "native": "nftables/iptables",
                "none": "فایروال محدودکننده‌ای شناسایی نشد", "unknown": "نامشخص",
            }
            lines.append(
                "- فایروال شناسایی‌شده: "
                f"{manager_map.get(detected.get('managed_by'), detected.get('managed_by', '—'))}"
                + (
                    " (backend iptables: {})".format(detected.get("iptables_backend"))
                    if detected.get("iptables_backend") else ""
                )
            )
            if detected.get("docker_chains"):
                lines.append(
                    f"- زنجیره‌های Docker دیده شد (دست‌نخورده): {', '.join(detected['docker_chains'])}"
                )
            if detected.get("tailscale_chains"):
                lines.append(
                    f"- زنجیره‌های Tailscale دیده شد (دست‌نخورده): {', '.join(detected['tailscale_chains'])}"
                )
            lines.append(f"- زمان بررسی: {fw.get('checked_at', '—')}")
            lines.append("- پورت‌ها (وضعیت در «فایروال محلی» — دسترسی واقعی از اینترنت لایهٔ جداگانه است):")
            for port, pstatus in (fw.get("ports") or {}).items():
                pstatus_fa = {
                    "allowed-by-hem": "مجاز (قاعدهٔ تأییدشدهٔ خود ابزار)",
                    "allowed-local": "مجاز (قاعده/پیش‌فرض موجود فایروال محلی)",
                    "blocked-local": "مسدود در فایروال محلی",
                    "unknown": "نامشخص — بررسی دستی لازم",
                }.get(pstatus, pstatus)
                lines.append(f"  - {port}: {pstatus_fa}")
            # تأیید بیرونی واقعی (از گام سلامت) — جدا از وضعیت محلی
            ext = []
            if h.get("use_https") and h.get("https_ok"):
                ext = ["80/tcp و 443/tcp (پروب بیرونی HTTPS)"]
            if ext:
                lines.append("- تأیید بیرونی واقعی: " + "؛ ".join(ext))
            else:
                lines.append("- تأیید بیرونی واقعی: — (هیچ پورت از بیرون تأیید نشده است)")
            actions = fw.get("actions") or []
            if actions:
                lines.append("- اقدام‌های انجام‌شدهٔ ابزار: " + "؛ ".join(actions))
            if fw.get("pending_action"):
                lines.append("- اقدام‌های باقی‌مانده (مدیر سرور):")
                for reason in fw.get("pending_reasons") or []:
                    lines.append(f"  - {reason}")
                for instr in fw.get("manual_instructions") or []:
                    lines.append(f"  - {instr}")
            lines.append(
                "- نکتهٔ امنیتی: فعال‌بودن سرویس روی پورت به معنی بازبودن آن از اینترنت نیست؛ "
                "و مجازبودن در فایروال محلی هم به معنی دسترسی واقعی از اینترنت نیست "
                "(فایروال ارائه‌دهندهٔ VPS/NAT/Security Group جداگانه باید بررسی شود)."
            )
        # وضعیت نهایی + نتیجهٔ تک‌تک چک‌ها (اصلاح ۴.۴) — همان وضعیتی که
        # جمع‌بندی کنسول نیز اعلام می‌کند؛ هرگز «موفق» نوشته نمی‌شود مگر واقعاً باشد.
        if self.dry_run:
            lines.append("- وضعیت نهایی: (dry-run — شبیه‌سازی، بدون بررسی واقعی)")
        else:
            final_state = self._final_install_state()
            lines.append(f"- وضعیت نهایی نصب: {final_state}")
            h = self.state.data.get("health") or {}
            if h:
                lines.append("- بررسی‌های سلامت:")
                lines.append(
                    f"  - سرویس فعال: {'بله' if h.get('service_active') else 'خیر'}"
                )
                lines.append(
                    f"  - سلامت محلی ({h.get('local_url') or '—'}): "
                    f"{'۲۰۰' if h.get('local_ok') else 'ناموفق'}"
                )
                if not h.get("local_ok") and h.get("local_error"):
                    lines.append(f"    - آخرین خطا: {h['local_error']}")
                if h.get("use_https"):
                    lines.append(
                        f"  - سلامت بیرونی ({h.get('https_url') or '—'}): "
                        f"{'۲۰۰' if h.get('https_ok') else 'ناموفق/در انتظار'}"
                    )
                    if not h.get("https_ok") and h.get("https_error"):
                        lines.append(f"    - آخرین خطا: {h['https_error']}")
                else:
                    lines.append("  - سلامت بیرونی: (حالت بدون HTTPS — بررسی بیرونی انجام نمی‌شود)")
                lines.append(
                    f"  - DNS دامنه: "
                    f"{'درست' if self.state.data.get('dns_ok') else 'ناهمخوان/در انتظار'}"
                )
                if h.get("use_https") and not h.get("https_ok"):
                    lines.append(
                        "  - توجه: دسترسی از بیرون «تأییدنشده» است تا آماده‌شدن DNS/گواهی TLS؛"
                        " اگر نصب تازه است، صدور گواهی معمولاً چند دقیقه طول می‌کشد."
                    )
        if not self.dry_run:
            report_dir.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines), encoding="utf-8")
            import os

            os.chmod(path, 0o600)
            print(f"  گزارش نصب ذخیره شد: {path}")
        print("─" * 60)
        print(f"  آدرس سرور شما: {self.answers.server_url}")
        return f"گزارش: {path if not self.dry_run else '(dry-run)'}"

    def _step_next_steps(self, step: Step) -> str:
        """گام ۱۷: راهنمای گام بعدی."""
        ans = self.answers
        print("─" * 60)
        print("گام‌های بعدی شما:")
        print("  ۱) روی هر دستگاه (گوشی/لپ‌تاپ) Tailscale را نصب کنید و اجرا کنید:")
        print(f"       sudo tailscale up --login-server {ans.server_url}")
        print(f"  ۲) برای اتصال بدون مرورگر، کلید بسازید: hsctl preauth create {ans.first_user}")
        print("  ۳) برای دسترسی به شبکه دفتر: فصل ۶ (hsctl learn 6)")
        print("  ۴) وضعیت کلی: hsctl status   |   عیب‌یابی: hsctl doctor")
        print("  ۵) آموزش کامل: hsctl learn list  (۱۷ فصل فارسی)")
        return "موفق باشید!"

    # ├── ابزارهای کمکی -----------------------------------------------------------

    def _safe_save_state(self) -> None:
        """ذخیره state با تحمل خطای دسترسی (محیط‌های بدون root)."""
        try:
            self.state.save()
        except OSError as exc:
            logger.debug("ذخیره state ممکن نبود: %s", exc)

    def _domain_from_config(self) -> str:
        """خواندن دامنه از config.yaml موجود (برای adopt)."""
        try:
            import yaml

            cfg = yaml.safe_load(Path(C.HEADSCALE_CONFIG_PATH).read_text(encoding="utf-8")) or {}
            url = str(cfg.get("server_url") or "")
            for prefix in ("https://", "http://"):
                if url.startswith(prefix):
                    return url[len(prefix):].split("/")[0].split(":")[0]
        except (OSError, ValueError, yaml.YAMLError):
            pass
        return ""
