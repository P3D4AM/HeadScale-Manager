"""مدیریت فایروال — تشخیص صادقانه، سه سیاست روشن، و اجرای امن UFW.

بازطراحی (تسک فایروال Debian 12):
  * «تشخیص» جدا از «اقدام» است: inspect_firewall() فقط با فرمان‌های
    فقط-خواندنی (nft list ruleset / iptables -S / ufw status /
    firewall-cmd --state) تصویر واقعی می‌سازد — وجودِ صرفِ chain دیگر
    «فایروال فعال» نیست؛ policy زنجیره‌های دارای hook ورودی و قواعد
    DROP/REJECT (شامل پرش‌های یک‌سطحی به زنجیره‌های دیگر) تحلیل می‌شود.
  * روی Debian 12، iptables-nft همان ruleset را از دو API نشان می‌دهد؛
    تحلیل روی نمای nft انجام می‌شود و دو فایروال مستقل تشخیص داده نمی‌شود.
  * سه سیاست (firewall_policy در پاسخ‌های نصب):
      - "ufw"       → مدیریت با UFW (نصب در صورت نیاز، اول SSH، بعد 80/443
                       و 3478/udp در صورت فعال‌بودن DERP تعبیه‌شده؛ idempotent).
      - "keep"      → حفظ فایروال موجود: هیچ تغییری نکن؛ پورت‌ها تا حد امکان
                       تحلیل و در نبود اطمینان، «نیازمند بررسی دستی» گزارش شود.
      - "unmanaged" → مدیریت فایروال کاملاً با مدیر سرور؛ ابزار هیچ تغییری
                       نمی‌کند و ادعایی دربارهٔ بازبودن پورت‌ها نمی‌کند.
  * وقتی فایروال خارجیِ محدودکننده مدیریت سیستم را در دست دارد (native
    nftables / firewalld / iptables) هیچ دستی به قواعدش نمی‌زنیم؛ نتیجه به‌صورت
    pending_action برمی‌گردد (نه شکست، نه موفقیت کاذب) تا نصب ادامه یابد و
    گام‌های بعدی (سرویس systemd، سلامت، گزارش) اجرا شوند.
  * در dry-run هیچ فایلی نوشته نمی‌شود — فقط اعلام می‌شود snapshot در نصب
    واقعی کجا ذخیره خواهد شد.

اصلاح ۴.۶ (حفظ شد): قبل از هر تغییری snapshot؛ سرویس شنیده‌شدهٔ ناشناس بدون
رضایت صریح قطع نمی‌شود؛ شکست فعال‌سازی → rollback قواعد خودمان؛
firewall_rollback فقط کارهای خود همین اجرا را برمی‌گرداند.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from hem import constants as C
from hem.core import hemlog
from hem.core.exec import HemExecError, run, which
from hem.core.prompts import NonInteractiveError, PromptError, is_non_interactive, select
from hem.i18n import fmt
from hem.system import packages

logger = hemlog.get("firewall")

_SSHD_CONFIG = Path("/etc/ssh/sshd_config")
_SSHD_CONFIG_D = Path("/etc/ssh/sshd_config.d")

# پورت‌های شناخته‌شدهٔ خودِ ابزار/سرور — این‌ها هشدار/رضایت نمی‌گیرند
# (پورت SSH جداگانه از پارامتر بررسی می‌شود).
_ALLOWED_PORTS = {80, 443, 3478, 8080, 9090, 50443}

# سیاست‌های فایروال (گام gather/فایل پیکربندی)
FIREWALL_POLICIES = ("ufw", "keep", "unmanaged")


# ═══════════════════════════ تشخیص پورت SSH ═══════════════════════════


def detect_ssh_port() -> int | None:
    """تشخیص پورت SSH فعلی — به‌ترتیب: SSH_CONNECTION ← ss ← sshd_config (پیش‌فرض ۲۲)."""
    # ۱) نشست جاری
    parts = os.environ.get("SSH_CONNECTION", "").split()
    if len(parts) >= 4 and parts[3].isdigit():
        return int(parts[3])

    # ۲) سوکت‌های شنیده‌شدهٔ sshd
    try:
        res = run(["ss", "-tlnp"], check=False, timeout=15)
        ports = set()
        for line in res.stdout.splitlines():
            if "sshd" not in line:
                continue
            fields = line.split()
            if len(fields) < 5:
                continue
            match = re.search(r":(\d+)$", fields[3])
            if match:
                ports.add(int(match.group(1)))
        if len(ports) == 1:
            return ports.pop()
        if len(ports) > 1:
            logger.warning("چند پورت sshd دیده شد: %s — از sshd_config استفاده می‌شود", sorted(ports))
    except HemExecError:
        pass

    # ۳) پیکربندی sshd (فایل اصلی + پوشه drop-in)
    config_files = [_SSHD_CONFIG]
    if _SSHD_CONFIG_D.is_dir():
        config_files.extend(sorted(_SSHD_CONFIG_D.glob("*.conf")))
    last_port: str | None = None
    for cfg in config_files:
        try:
            for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                match = re.match(r"^\s*Port\s+(\d+)\s*$", line)
                if match:
                    last_port = match.group(1)
        except OSError:
            continue
    if last_port:
        return int(last_port)

    # ۴) پیش‌فرض OpenSSH
    return 22


# ═══════════════════════════ عوارض جانبی UFW ═══════════════════════════


def ufw_status() -> str:
    """وضعیت ufw: 'active' | 'inactive' | 'not-installed'."""
    if which("ufw") is None:
        return "not-installed"
    try:
        res = run(["ufw", "status"], check=False, timeout=30)
    except HemExecError:
        return "not-installed"
    return "active" if "Status: active" in res.stdout else "inactive"


def ufw_status_verbose() -> str:
    """متن کامل وضعیت ufw (برای گزارش)."""
    if which("ufw") is None:
        return fmt("not_installed")
    try:
        return run(["ufw", "status", "verbose"], check=False, timeout=30).stdout.strip()
    except HemExecError as exc:
        return str(exc)


def ufw_allow(port: int, proto: str = "tcp", comment: str = "hem", dry_run: bool = False) -> bool:
    """افزودن قاعده مجاز به ufw (idempotent — تکرارش قاعدهٔ تکراری نمی‌سازد)."""
    cmd = ["ufw", "allow", f"{port}/{proto}"]
    if comment:
        cmd += ["comment", comment]
    try:
        run(cmd, dry_run=dry_run, timeout=60)
        return True
    except HemExecError as exc:
        print(fmt("ufw_allow_failed", port=f"{port}/{proto}", error=exc))
        return False


def ufw_delete(spec: str, dry_run: bool = False) -> bool:
    """حذف قاعده ufw (مثلاً spec=«22/tcp») — برای uninstall."""
    try:
        res = run(["ufw", "delete", "allow", spec], check=False, dry_run=dry_run, timeout=60)
        return res.returncode == 0
    except HemExecError:
        return False


def ufw_enable(dry_run: bool = False) -> bool:
    """فعال‌سازی ufw (--force برای بدون پرسش)."""
    try:
        run(["ufw", "--force", "enable"], dry_run=dry_run, timeout=120)
        return True
    except HemExecError as exc:
        logger.error("فعال‌سازی ufw ناموفق بود: %s", exc)
        return False


def ufw_disable(dry_run: bool = False) -> bool:
    """غیرفعال‌سازی ufw (--force) — فقط برای rollback کارهای خودمان."""
    try:
        run(["ufw", "--force", "disable"], dry_run=dry_run, timeout=120)
        return True
    except HemExecError as exc:
        logger.error("غیرفعال‌سازی ufw ناموفق بود: %s", exc)
        return False


# ═════════════════════ تحلیل قواعد واقعی UFW (اصلاح ممیزی بتا.۸) ═════════════════════


@dataclass
class UfwRule:
    """یک قاعدهٔ کاربر UFW (خط از «ufw status»).

    ترتیب مهم است: ارزیابی UFW نخستین تطابق برنده است؛ قواعد به همان
    ترتیبِ خروجی نگه داشته می‌شوند.
    """

    spec: str        # «22/tcp»، «80»، «80,443/tcp»، «Anywhere»…
    action: str      # ALLOW | DENY | REJECT | LIMIT (بزرگ‌نویسی نرمال‌شده)
    direction: str   # IN | OUT | FWD
    v6: bool = False


@dataclass
class UfwRuleset:
    """تصویر پارس‌شدهٔ «ufw status verbose» — policy پیش‌فرض + قواعد به ترتیب."""

    default_incoming: str = "unknown"   # allow | deny | reject | unknown
    default_outgoing: str = "unknown"
    rules: list = field(default_factory=list)  # list[UfwRule] — به ترتیب ارزیابی
    parsed: bool = False                 # آیا خروجی اصلاً قابل پارس بود؟
    unparsed_rules: bool = False         # خط قاعدهٔ مبهم دیده شد → همهٔ تحلیل‌ها unknown

    def find_port_status(self, port: int, proto: str, v6: bool) -> str:
        """وضعیت این پورت در «این» خانواده (v4/v6) بر اساس قواعد واقعی.

        قواعد کاربر به ترتیب ارزیابی می‌شوند (نخستین تطبيق برنده):
          * قاعدهٔ DENY/REJECT تطبیق‌یافته → «blocked»
          * قاعدهٔ ALLOW/LIMIT تطبیق‌یافته → «allowed» (LIMIT = مجاز با محدودیت نرخ)
          * قاعدهٔ OUT/FWD فقط در جهت خودش معنا دارد — در ارزیابی IN نادیده
        بدون قاعدهٔ تطبیقی → policy پیش‌فرض ورودی ملاک است.
        خروجی: allowed | blocked | unknown (policy ناشناخته/قاعدهٔ مبهم).
        """
        if self.unparsed_rules:
            return "unknown"  # خطِ قاعدهٔ مبهم دیده شده — تحلیلِ ترتیب معتبر نیست
        for rule in self.rules:
            if rule.direction != "IN":
                continue
            if rule.v6 != v6:
                continue
            if not _ufw_spec_matches(rule.spec, port, proto):
                continue
            if rule.action in ("DENY", "REJECT"):
                return "blocked"
            if rule.action in ("ALLOW", "LIMIT"):
                return "allowed"
            return "unknown"  # action ناشناخته — محافظه‌کارانه
        if self.default_incoming == "allow":
            return "allowed"
        if self.default_incoming in ("deny", "reject"):
            return "blocked"
        return "unknown"

    def combined_port_status(self, port: int, proto: str) -> str:
        """وضعیت پورت با درنظرگرفتن هر دو خانوادهٔ IPv4 و IPv6.

        هر دو مجاز → allowed؛ هر دو مسدود → blocked؛ اختلاف/نامشخصی → unknown
        (ادعای «مجاز» وقتی یکی از دو خانواده نامشخص است صادقانه نیست).
        """
        v4 = self.find_port_status(port, proto, v6=False)
        v6 = self.find_port_status(port, proto, v6=True)
        if v4 == "blocked" or v6 == "blocked":
            return "blocked"
        if v4 == "allowed" and v6 == "allowed":
            return "allowed"
        return "unknown"

    def explicit_block_on(self, port: int, proto: str) -> bool:
        """آیا قاعدهٔ DENY/REJECT صریحی روی این پورت هست؟

        برای مسیر «مدیریت با UFW»: حتی بعد از allow ما، قاعدهٔ DENY قبلی ممکن
        است (بسته به ترتیب) جلو بزند — چنین پورتی را «مجاز» اعلام نمی‌کنیم.
        """
        for rule in self.rules:
            if rule.direction == "IN" and rule.action in ("DENY", "REJECT"):
                if _ufw_spec_matches(rule.spec, port, proto):
                    return True
        return False


def _ufw_spec_matches(spec: str, port: int, proto: str) -> bool:
    """آیا این spec قاعدهٔ UFW با پورت/پروتکل داده‌شده تطبیق می‌کند؟

    شکل‌های رایج: «22/tcp»، «80»، «80,443/tcp»، «Anywhere»، «8080:8090/tcp»،
    «v6» در spec نیست (در UfwRule.v6 است). تطبیقِ سخت‌گیرانه: spec مبهم
    (مثل نام پروفایل یا بازهٔ پیچیده) → False؛ محافظه‌کارانه چون فقط برای
    «تشخیص مجاز/مسدود» است، نه تولید تغییر.
    """
    spec = (spec or "").strip()
    if not spec or spec.lower() in ("anywhere", "all"):
        return True  # قاعدهٔ همهٔ پورت‌ها
    parts = spec.split("/")
    if len(parts) == 2:
        ports_part, rule_proto = parts[0], parts[1].strip().lower()
        if rule_proto not in ("tcp", "udp", "any", "tcp/udp"):
            return False
        if rule_proto not in ("any", "tcp/udp") and rule_proto != proto:
            return False
    else:
        ports_part = parts[0]
    for tok in ports_part.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if tok.isdigit():
            if int(tok) == int(port):
                return True
        elif ":" in tok:  # بازهٔ پورت
            lo, _, hi = tok.partition(":")
            if lo.isdigit() and hi.isdigit() and int(lo) <= int(port) <= int(hi):
                return True
        else:
            return False  # spec غیرعددی (پروفایل و…)) — تطبیق نمی‌کنیم
    return False


def parse_ufw_status_verbose(text: str) -> UfwRuleset:
    """پارس خروجی «ufw status verbose» به policy پیش‌فرض + قواعد به ترتیب.

    خروجی نمونه (فرمت پایدار در نسخه‌های ۰.۳۴ تا ۲.x+):
        Status: active
        Logging: on (low)
        Default: deny (incoming), allow (outgoing), disabled (routed)
        New profiles: skip

        To                         Action      From
        --                         ------      ----
        22/tcp                     ALLOW IN    Anywhere
        80,443/tcp                 ALLOW IN    Anywhere
        3478/udp                   DENY IN     Anywhere
        22/tcp (v6)                ALLOW IN    Anywhere (v6)
    """
    ruleset = UfwRuleset()
    if not text or "Status: active" not in text:
        return ruleset  # غیرفعال/ناموفق → parsed=False (فراخواننده unknown می‌گیرد)
    in_rules = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Default:"):
            m = re.search(r"(allow|deny|reject)\s*\(\s*incoming", line, re.IGNORECASE)
            if m:
                ruleset.default_incoming = m.group(1).lower()
            m = re.search(r"(allow|deny|reject|disabled)\s*\(\s*outgoing", line, re.IGNORECASE)
            if m:
                ruleset.default_outgoing = m.group(1).lower()
            continue
        if line.startswith("To") and "Action" in line and "From" in line:
            in_rules = True
            continue
        if line.startswith("--") or not line:
            continue
        if not in_rules:
            continue
        # «22/tcp (v6)    ALLOW IN    Anywhere (v6)» — یا با FROM دلخواه
        m = re.match(r"^(\S+)(\s*\(v6\))?\s+(ALLOW|DENY|REJECT|LIMIT)\s+(IN|OUT|FWD)\b", line)
        if not m:
            # قاعدهٔ غیرقابل‌پارس (پروفایل اپلیکیشن و…) → کل تحلیل ترتیب مبهم
            # می‌شود؛ find_port_status برای همهٔ پورت‌ها unknown برمی‌گرداند.
            ruleset.unparsed_rules = True
            continue
        spec = m.group(1)
        v6 = bool(m.group(2)) or "(v6)" in line
        rules = m.group(3).upper()
        direction = m.group(4).upper()
        ruleset.rules.append(UfwRule(spec=spec, action=rules, direction=direction, v6=v6))
    ruleset.parsed = True
    return ruleset


# ═══════════════════════════ بازرسی فایروال (فقط-خواندنی) ═══════════════════════════


@dataclass
class NftChain:
    """یک زنجیرهٔ پارس‌شده از «nft list ruleset» (یا fallback iptables)."""

    table: str          # «ip filter» و مانند آن
    name: str
    hook: str = ""      # input | forward | output | "" (زنجیرهٔ معمولی)
    policy: str = ""    # accept | drop | ""
    rules: list = field(default_factory=list)


@dataclass
class FirewallFacts:
    """تصویر واقعی فایروال — فقط از فرمان‌های فقط-خواندنی.

    همهٔ «فرمان‌های جهش‌دهنده» از این تحلیل خارج‌اند؛ این کلاس هیچ چیزی را
    تغییر نمی‌دهد و در dry-run هم (بی‌عارضه) قابل اجراست.
    """

    ufw: str = "not-installed"          # active | inactive | not-installed
    firewalld: str = "inactive"         # active | inactive | not-available
    iptables_backend: str = ""          # "nf_tables" | "legacy" | ""
    input_policy_v4: str = "unknown"    # accept | drop | unknown
    input_policy_v6: str = "unknown"
    input_drop_rules: int = 0           # DROP/REJECT در مسیر ورودی (شامل زنجیره‌های مقصد پرش)
    input_jump_targets: list = field(default_factory=list)
    docker_chains: list = field(default_factory=list)   # نام زنجیره‌های DOCKER*
    tailscale_chains: list = field(default_factory=list)  # نام زنجیره‌های ts-*
    nft_seen: bool = False              # آیا اصلاً ruleset غیرخالی دیده شد؟
    inspect_errors: list = field(default_factory=list)   # خطاهای بازرسی (شفافیت)
    checked_at: str = ""
    # قواعد واقعی UFW (فقط وقتی UFW فعال است معنا دارد) — policy پیش‌فرض و
    # قواعد کاربر به ترتیب ارزیابی؛ مبنای تحلیل پورت‌به‌پورت (اصلاح ممیزی بتا.۸:
    # «UFW فعال» به‌تنهایی یعنی «همه‌چیز باز» نیست!).
    ufw_ruleset: "UfwRuleset | None" = None


@dataclass
class FirewallDecision:
    """نتیجهٔ طبقه‌بندی — «چه کسی فایروال را مدیریت می‌کند» و «آیا محدودکننده است»."""

    managed_by: str        # ufw | firewalld | native | none | unknown
    restrictive: bool      # آیا مسیر ورودی واقعاً محدود است (policy drop یا قاعدهٔ DROP/REJECT)؟
    confidence: str       # high = policy accept بدون DROP/REJECT | low = ساختار پیچیده/تحلیل‌نشده
    reasons: list = field(default_factory=list)   # علل فارسی برای گزارش
    facts: FirewallFacts = field(default_factory=lambda: FirewallFacts())


def _parse_nft_ruleset(text: str) -> list[NftChain]:
    """پارس «nft list ruleset» به زنجیره‌ها (hook/policy/قواعد).

    فقط چیزهایی که برای تصمیم لازم است استخراج می‌شود؛ هیچ تفسیری از
    قواعد اینجا انجام نمی‌شود.
    """
    chains: list[NftChain] = []
    table = ""
    chain: NftChain | None = None
    for raw in text.splitlines():
        line = raw.strip()
        tmatch = re.match(r"^table\s+(\S+)\s+(\S+)\s*\{", line)
        if tmatch:
            table = f"{tmatch.group(1)} {tmatch.group(2)}"
            chain = None
            continue
        if chain is None:
            cmatch = re.match(r"^chain\s+(\S+)\s*\{", line)
            if cmatch:
                chain = NftChain(table=table, name=cmatch.group(1))
                chains.append(chain)
            continue
        if line == "}":
            chain = None
            continue
        hmatch = re.match(r"^type\s+\S+\s+hook\s+(\S+)\s+priority", line)
        if hmatch:
            chain.hook = hmatch.group(1)
            pmatch = re.search(r"policy\s+(accept|drop)", line)
            if pmatch:
                chain.policy = pmatch.group(1)
            continue
        chain.rules.append(line)
    return chains


def _nft_rule_has_verdict_drop(rule: str) -> bool:
    """آیا قاعده حاوی verdict مسدودکننده (DROP/REJECT) است؟

    «policy drop» خط جداگانه است و اینجا نمی‌آید. برای ردِ مطمئنِ حالت‌های
    مثل «reject with icmpx admin-prohibited»، کلمهٔ مستقل drop/reject در کل
    قاعده جست‌وجو می‌شود — محافظه‌کارانه: مثبت کاذب فقط به «بدون مدیریت/
    نیاز به بررسی دستی» می‌رسد، نه به ادعای بازبودن پورت.
    """
    if rule.startswith("type "):
        return False
    return bool(re.search(r"\b(drop|reject)\b", rule))


def _nft_rule_jump_target(rule: str) -> str | None:
    """هدف پرش یک قاعده — هم قالب nft (jump/goto X) هم iptables (-j X)."""
    m = re.search(r"\b(?:jump|goto)\s+(\S+)$", rule.strip())
    if m:
        return m.group(1)
    m = re.search(r"(?:^|\s)-j\s+(\S+)$", rule.strip())
    return m.group(1) if m else None


def _parse_iptables_dump(text: str) -> list[NftChain]:
    """پارس «iptables -S» به همان مدل زنجیره (fallback وقتی nft در دسترس نیست)."""
    chains: list[NftChain] = []
    by_name: dict[str, NftChain] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("-P "):
            _, name, policy = line.split()
            chain = by_name.get(name) or NftChain(table="ip filter", name=name)
            chain.policy = policy.lower()
            chain.hook = "input" if name == "INPUT" else ""
            by_name[name] = chain
            if chain not in chains:
                chains.append(chain)
            continue
        if line.startswith("-A "):
            parts = line.split()
            name = parts[1]
            chain = by_name.get(name) or NftChain(table="ip filter", name=name)
            by_name[name] = chain
            if chain not in chains:
                chains.append(chain)
            rule = " ".join(parts[2:])
            chain.rules.append(rule)
            m = re.search(r"-j\s+(\S+)\s*$", rule)
            if m and m.group(1).upper() in ("ACCEPT", "DROP", "REJECT"):
                # نرمال‌سازی به همان قرارداد nft: قاعده با verdict ختم می‌شود
                chain.rules[-1] = re.sub(r"-j\s+(ACCEPT|DROP|REJECT)\s*$", r"\1", rule).lower()
    return chains


def _follow_input_jumps(chains: list[NftChain]) -> tuple[int, list[str]]:
    """پرش‌های زنجیره‌های ورودی را (حداکثر ۳ سطح، با مجموعهٔ بازدید) دنبال می‌کند.

    اگر مسیر ورودی به زنجیره‌ای برسد که DROP/REJECT دارد، محافظه‌کارانه
    «محدودکننده + اطمینان پایین» گزارش می‌شود — هرگز ادعای بازبودن پورت
    با تفسیرِ ناقصِ قواعد پیچیده نمی‌کنیم.

    توجه: زنجیره‌های هم‌نام در خانواده‌های مختلف (ip/ip6) ادغام می‌شوند —
    برای شمارشِ محافظه‌کارانهٔ DROP/REJECT کافی است.

    Returns:
        (تعداد DROP/REJECT کل مسیر ورودی، اهداف پرش دیده‌شده)
    """
    by_name: dict[str, list[NftChain]] = {}
    for c in chains:
        by_name.setdefault(c.name, []).append(c)
    targets_seen: list[str] = []

    def walk(chain: NftChain, depth: int, visited: frozenset) -> int:
        if chain.name in visited or depth > 3:
            return 0
        count = 0
        for rule in chain.rules:
            if _nft_rule_has_verdict_drop(rule):
                count += 1
            target = _nft_rule_jump_target(rule)
            if target and target not in targets_seen:
                targets_seen.append(target)
            if target and target in by_name and target not in visited:
                for sub in by_name[target]:
                    count += walk(sub, depth + 1, visited | {chain.name})
        return count

    count = 0
    for chain in chains:
        if chain.hook != "input":
            continue
        if chain.policy == "drop":
            count += 1  # policy drop خودش محدودکننده است
        count += walk(chain, 0, frozenset())
    return count, targets_seen


def inspect_firewall() -> FirewallFacts:
    """بازرسی کامل فایروال — فقط فرمان‌های فقط-خواندنی؛ در dry-run هم امن.

    روی Debian 12 ترتیب مهم است:
      * نمای nft (nft list ruleset) شامل قواعد iptables-nft هم هست — تحلیل
        فقط روی همین یک نما انجام می‌شود تا «دو فایروال مستقل» تشخیص داده نشود.
      * اگر nft در دسترس نبود، از iptables/ip6tables به‌عنوان fallback استفاده
        می‌شود (backend از «iptables -V» گزارش می‌شود).
    """
    facts = FirewallFacts(checked_at=time.strftime("%Y-%m-%d %H:%M:%S"))

    facts.ufw = ufw_status()
    # قواعد واقعی UFW — فقط وقتی فعال است معنا دارد (برای تحلیل پورت‌به‌پورت)
    if facts.ufw == "active":
        facts.ufw_ruleset = parse_ufw_status_verbose(ufw_status_verbose())

    # firewalld — اگر فعال باشد، فایروال خارجی مدیریت‌کننده است
    if which("firewall-cmd") is not None:
        try:
            res = run(["firewall-cmd", "--state"], check=False, timeout=15)
            facts.firewalld = "active" if res.returncode == 0 and "running" in res.stdout else "inactive"
        except HemExecError as exc:
            facts.firewalld = "inactive"
            facts.inspect_errors.append(f"firewall-cmd: {exc}")
    else:
        facts.firewalld = "not-available"

    # backend iptables (فقط گزارش — برای تفکیک iptables-nft از legacy)
    if which("iptables") is not None:
        try:
            res = run(["iptables", "-V"], check=False, timeout=15)
            m = re.search(r"\((nf_tables|legacy)\)", res.stdout)
            facts.iptables_backend = m.group(1) if m else ""
        except HemExecError as exc:
            facts.inspect_errors.append(f"iptables -V: {exc}")

    chains: list[NftChain] = []
    nft_ok = False
    if which("nft") is not None:
        try:
            res = run(["nft", "list", "ruleset"], check=False, timeout=30)
            if res.returncode == 0:
                nft_ok = True
                chains = _parse_nft_ruleset(res.stdout)
            else:
                facts.inspect_errors.append("nft list ruleset: کد خروج غیرصفر")
        except HemExecError as exc:
            facts.inspect_errors.append(f"nft: {exc}")

    if not nft_ok and which("iptables") is not None:
        # fallback: نمای iptables (خودش ممکن است همان nft باشد؛ اشکالی ندارد)
        try:
            res4 = run(["iptables", "-S"], check=False, timeout=15)
            if res4.returncode == 0:
                chains = _parse_iptables_dump(res4.stdout)
        except HemExecError as exc:
            facts.inspect_errors.append(f"iptables -S: {exc}")

    # برچسب زنجیره‌های شناخته‌شدهٔ سرویس‌های دیگر (فقط برای گزارش — قواعدشان دست‌نخورده)
    for chain in chains:
        low = chain.name.lower()
        if low.startswith("docker") or low.endswith("-docker"):
            if chain.name not in facts.docker_chains:
                facts.docker_chains.append(chain.name)
        if low.startswith("ts-") or "tailscale" in low:
            if chain.name not in facts.tailscale_chains:
                facts.tailscale_chains.append(chain.name)

    facts.nft_seen = bool([c for c in chains if c.rules or c.hook])
    if chains:
        drops, jumps = _follow_input_jumps(chains)
        facts.input_drop_rules = drops
        facts.input_jump_targets = jumps
        input_chains = [c for c in chains if c.hook == "input"]
        policies = {c.policy for c in input_chains if c.policy}
        facts.input_policy_v4 = policies.pop() if len(policies) == 1 else ("unknown" if not policies else "mixed")
    else:
        facts.input_policy_v4 = "unknown"

    # نمای IPv6 (ip6tables) — در fallback و به‌صورت جداگانه برای گزارش
    if not nft_ok and which("ip6tables") is not None:
        try:
            res6 = run(["ip6tables", "-S", "INPUT"], check=False, timeout=15)
            if res6.returncode == 0:
                m = re.search(r"-P INPUT (ACCEPT|DROP)", res6.stdout)
                if m:
                    facts.input_policy_v6 = m.group(1).lower()
        except HemExecError as exc:
            facts.inspect_errors.append(f"ip6tables: {exc}")
    elif nft_ok:
        facts.input_policy_v6 = facts.input_policy_v4  # نمای nft هر دو خانواده را دارد

    return facts


def classify_firewall(facts: FirewallFacts) -> FirewallDecision:
    """تصمیم: چه کسی فایروال را مدیریت می‌کند و آیا واقعاً محدودکننده است.

    قواعد صادقانه:
      * UFW فعال → مدیریت‌گر «خودمان» است (سیاست ufw قواعد را فقط «افزوده»
        می‌کند)؛ اما «فعال بودن» به‌تنهایی «باز بودن» نیست: restrictive بودنش
        از policy پیش‌فرض ورودی و قواعد واقعی DENY/REJECT محاسبه می‌شود
        (Default deny → محدودکننده؛ صرفِ فعال‌بودن → هیچ ادعایی نمی‌کنیم).
      * firewalld فعال → مدیر خارجی؛ حتی اگر قواعدش باز باشد، ساختار zone-based
        را با اطمینان تحلیل نمی‌کنیم → محافظه‌کارانه «خارجی + نیازمند بررسی».
      * nft/iptables محدودکننده (policy drop یا DROP/REJECT در مسیر ورودی) →
        فایروال خارجیِ محدودکننده → حفظ و گزارش اقدام دستی.
      * قواعد غیرورودی (Docker در FORWARD و...) محدودکننده نیستند — وجودشان
        گزارش می‌شود ولی مانع مدیریت با UFW نمی‌شود.
      * ساختار پیچیده (پرش به زنجیره‌های ناشناخته با DROP/REJECT) →
        «خارجی + اطمینان پایین»؛ ادعای بازبودن پورت‌ها نمی‌کنیم.
      * خطای بازرسی → unknown؛ بدون تحلیل قطعی، هیچ تغییری انجام نمی‌شود.
    """
    reasons: list[str] = []
    if facts.ufw == "active":
        ruleset = facts.ufw_ruleset or UfwRuleset()
        if ruleset.parsed and not ruleset.unparsed_rules and ruleset.default_incoming != "unknown":
            why = []
            if ruleset.default_incoming in ("deny", "reject"):
                why.append(f"policy پیش‌فرض ورودی UFW {ruleset.default_incoming} است")
            deny_rules = [r for r in ruleset.rules
                          if r.direction == "IN" and r.action in ("DENY", "REJECT")]
            if deny_rules:
                why.append(f"{len(deny_rules)} قاعدهٔ DENY/REJECT ورودی")
            restrictive = bool(why)
            note = ("قواعد واقعی UFW تحلیل شد — وضعیت هر پورت جداگانه از policy "
                    "پیش‌فرض و قواعد کاربر محاسبه می‌شود."
                    if not restrictive else
                    "UFW فعال و محدودکننده: " + "، ".join(why) + ".")
            return FirewallDecision("ufw", restrictive, "high", [note], facts)
        # خروجی ufw قابل پارس قطعی نبود (یا policy پیش‌فرض نامشخص) → محافظه‌کارانه:
        # بدون تحلیل قطعی، «باز» اعلام نمی‌شود.
        return FirewallDecision(
            "ufw", True, "low",
            ["UFW فعال است اما قواعد/پیش‌فرضش قابل تحلیل قطعی نبود — بدون ادعای بازبودن پورت‌ها."],
            facts,
        )

    if facts.firewalld == "active":
        reasons.append("firewalld فعال است و فایروال را مدیریت می‌کند (zone-based).")
        return FirewallDecision("firewalld", True, "low", reasons, facts)

    if facts.inspect_errors and not facts.nft_seen and facts.input_policy_v4 == "unknown":
        reasons.append("وضعیت فایروال قابل بازرسی قطعی نبود: " + "؛ ".join(facts.inspect_errors[:2]))
        return FirewallDecision("unknown", False, "low", reasons, facts)

    restrictive = (
        facts.input_policy_v4 in ("drop", "mixed")
        or facts.input_policy_v6 == "drop"
        or facts.input_drop_rules > 0
    )
    if restrictive:
        why = []
        if facts.input_policy_v4 in ("drop", "mixed"):
            why.append(f"policy زنجیرهٔ ورودی {facts.input_policy_v4} است")
        if facts.input_policy_v6 == "drop":
            why.append("policy ورودی IPv6 drop است")
        if facts.input_drop_rules:
            why.append(f"{facts.input_drop_rules} قاعدهٔ DROP/REJECT در مسیر ورودی")
        reasons.append("فایروال nftables/iptables محدودکننده: " + "، ".join(why) + ".")
        confidence = "low" if facts.input_jump_targets else "high"
        return FirewallDecision("native", True, confidence, reasons, facts)

    # محدودکننده نیست — اما آیا واقعاً فایروالی وجود دارد؟
    reasons.append(
        "هیچ قاعدهٔ محدودکنندهٔ ورودی یافت نشد "
        "(policy ورودی: {})".format(facts.input_policy_v4 or "unknown")
    )
    return FirewallDecision("none", False, "high", reasons, facts)


# ═══════════════════════════ snapshot (اصلاح ۴.۶) ═══════════════════════════


@dataclass
class Listener:
    """یک سوکت در حال شنیدن با فرایند مالک."""

    proto: str  # tcp | udp
    port: int
    bind: str  # آدرس اتصال (قبل از آخرین «:») — خالی/«*» یعنی همهٔ رابط‌ها
    process: str  # نام فرایند مالک (اگر قابل تشخیص نبود، خالی)


def _snapshot_text() -> tuple[str, str]:
    """گرفتن متن «ufw status verbose» و «ss -tulpn» — فرمان‌های خواندنِ خالص."""
    ufw_text = ufw_status_verbose()
    try:
        ss_text = run(["ss", "-tulpn"], check=False, timeout=30).stdout.strip()
    except HemExecError as exc:
        ss_text = f"(ss در دسترس نبود: {exc})"
    return ufw_text, ss_text


def _save_snapshot_file(ufw_text: str, ss_text: str) -> Path | None:
    """ذخیرهٔ تصویر وضعیت در فایل زمان‌دار ۰۶۰۰.

    ترتیب تلاش: BACKUP_DIR/firewall → LOG_DIR/firewall → tmp — برای محیط‌های
    بدون root (تست) مسیر قابل‌نوشتن پیدا می‌شود؛ در شکست کامل، None.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    content = (
        f"# HEM firewall snapshot — {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        "# تصویر وضعیت «قبل از» هر تغییر فایروال (اصلاح ۴.۶)\n"
        "\n## ufw status verbose\n" + (ufw_text or "") + "\n"
        "\n## ss -tulpn\n" + (ss_text or "") + "\n"
    )
    bases = [
        Path(C.BACKUP_DIR) / "firewall",
        Path(C.LOG_DIR) / "firewall",
        Path(tempfile.gettempdir()) / "hem-firewall",
    ]
    for base in bases:
        try:
            base.mkdir(parents=True, exist_ok=True)
            path = base / f"firewall-snapshot-{stamp}.txt"
            counter = 2
            while path.exists():  # چند snapshot در یک ثانیه
                path = base / f"firewall-snapshot-{stamp}-{counter}.txt"
                counter += 1
            path.write_text(content, encoding="utf-8")
            os.chmod(path, 0o600)
            return path
        except OSError:
            continue
    return None


def parse_ss_listeners(ss_text: str) -> list[Listener]:
    """پارس خروجی «ss -tulpn» به اتصال‌های در حال شنیدن با فرایند مالک."""
    listeners: list[Listener] = []
    for line in (ss_text or "").splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        proto = fields[0].lower()
        state = fields[1].upper() if len(fields) > 1 else ""
        # tcp: فقط LISTEN — udp: سوکت‌های UNCONN (نسخه‌های ss وضعیت خالی هم می‌دهند)
        if proto.startswith("tcp") and state != "LISTEN":
            continue
        if proto.startswith("udp") and state not in ("UNCONN", ""):
            continue
        local = fields[4]
        match = re.search(r":(\d+)$", local)
        if not match:
            continue
        bind = local[: match.start()].strip("[]")
        proc = re.search(r'users:\(\("([^"]+)"', line)
        listeners.append(
            Listener(proto.split(":")[0], int(match.group(1)), bind,
                     proc.group(1) if proc else "")
        )
    return listeners


def _is_loopback_bind(bind: str) -> bool:
    """آیا سوکت فقط روی loopback است؟ (از بیرون قابل دسترسی نیست)"""
    b = bind.strip().strip("[]")
    if b in ("::1", "localhost") or b.startswith("127."):
        return True
    return False


def risky_listeners(listeners: list[Listener], ssh_port: int | None) -> list[Listener]:
    """شنونده‌های غیرمجازِ غیر-loopback — با فعال‌شدن UFW از بیرون قطع می‌شوند.

    مستثنا: پورت SSH، پورت‌های شناخته‌شدهٔ ابزار (80/443/3478/8080/9090/50443)
    و هر سرویسی که فقط روی loopback گوش می‌دهد.
    """
    allowed = set(_ALLOWED_PORTS)
    if ssh_port:
        allowed.add(int(ssh_port))
    out = []
    for ln in listeners:
        if ln.port in allowed:
            continue
        if _is_loopback_bind(ln.bind):
            continue
        out.append(ln)
    return out


def _state_append(state: dict, key: str, value) -> None:
    """افزودن به لیستِ داخل state بدون تکرار (هم‌ارز append_unique در flow)."""
    lst = state.setdefault(key, [])
    if value not in lst:
        lst.append(value)


# ═══════════════════════════ نتیجهٔ گام فایروال ═══════════════════════════


@dataclass
class FirewallStepResult:
    """خروجی configure_firewall — مبنای ثبت state و گزارش صادقانه.

    واژگان وضعیت پورت (سه مفهوم کاملاً جدا — ممیزی بتا.۸):
      * "allowed-by-hem"  — قاعدهٔ مجازِ «تأییدشدهٔ» خود ابزار در فایروال محلی
                            (ادعای محلی؛ دسترسی واقعی از اینترنت ≠ این)
      * "allowed-local"   — قاعده/پیش‌فرض موجودِ فایروال محلی اجازه می‌دهد
      * "blocked-local"   — فایروال محلی صریحاً مسدود می‌کند
      * "unknown"         — قابل تعیین نیست (هیچ ادعایی نمی‌کنیم)
    «تأیید بیرونی واقعی» (verified-external) فقط از پروب‌های بیرونی گام سلامت
    می‌آید و جداگانه در گزارش ثبت می‌شود — هرگز از تحلیل محلی استنتاج نمی‌شود.
    """

    policy: str = "ufw"                  # ufw | keep | unmanaged
    outcome: str = "unmanaged"           # managed | preserved | unmanaged
    managed_by: str = "none"             # ufw | firewalld | native | none | unknown
    restrictive: bool = False
    ports_open: bool = False   # منسوخ در معنا؛ = همهٔ پورت‌های لازمِ محلی مجاز (ports_allowed)
    ports_all_allowed: bool = False  # همهٔ پورت‌های لازم وضعیت مجازِ محلیِ معتبر دارند
    rules_added: list = field(default_factory=list)
    rules_failed: list = field(default_factory=list)   # قواعدی که ایجادشان شکست خورد
    pending_action: bool = False         # نیاز به اقدام دستی (نه شکست)
    pending_reasons: list = field(default_factory=list)
    port_status: dict = field(default_factory=dict)      # "22/tcp" → وضعیت
    manual_instructions: list = field(default_factory=list)
    snapshot_file: str | None = None
    facts: FirewallFacts = field(default_factory=lambda: FirewallFacts())

    def needed_ports(self, ssh_port: int | None, derper_enabled: bool,
                     caddy_active: bool = True,
                     listen_port: int | None = None) -> list[str]:
        """پورت‌های لازم این پیکربندی — از تنظیمات واقعی، نه همیشهٔ 80/443.

        * Caddy فعال (install/reuse) → 80/tcp + 443/tcp (معماری پروکسی).
        * Caddy خاموش (skip) → پورت Listen واقعی headscale (پیش‌فرض 8080).
        * UDP 3478 فقط وقتی DERP تعبیه‌شده فعال است.
        * پورت SSH جداگانه و به‌عنوان پورت «مدیریتی» (جلوگیری از قطع دسترسی)
          در ابتدای فهرست — نه به‌عنوان پورت سرویس.
        «نصبِ سرویس روی پورت» ≠ «دسترسی از اینترنت».
        """
        ports: list[str] = []
        if ssh_port:
            ports.append(f"{int(ssh_port)}/tcp")
        if caddy_active:
            ports += ["80/tcp", "443/tcp"]
        elif listen_port:
            ports.append(f"{int(listen_port)}/tcp")
        if derper_enabled:
            ports.append("3478/udp")
        return ports


def _split_port_spec(spec: str) -> tuple[int, str] | None:
    """«22/tcp» → (22, "tcp")؛ خروجی None یعنی spec نامعتبر."""
    m = re.match(r"^(\d+)/(tcp|udp)$", spec or "")
    return (int(m.group(1)), m.group(2)) if m else None


def _manual_instructions(decision: FirewallDecision, needed: list[str],
                         ssh_port: int | None, caddy_active: bool = True) -> list[str]:
    """دستورالعمل متناسب با وضعیت قابل‌تشخیص سرور — بدون تولید دستور تغییرِ
    ساختارهای نامشخص (سیاست B). پورت‌ها همان پورت‌های «واقعیِ» این پیکربندی."""
    lines = [fmt("fw_manual_ports_needed", ports="، ".join(needed))]
    if decision.managed_by == "ufw" and decision.facts.ufw_ruleset is not None:
        lines.append(fmt("fw_manual_ufw_keep"))
    elif decision.managed_by == "firewalld":
        lines.append(fmt("fw_manual_firewalld"))
    elif decision.managed_by == "native":
        if decision.facts.iptables_backend == "legacy":
            lines.append(fmt("fw_manual_native_iptables"))
        else:
            lines.append(fmt("fw_manual_native_nft"))
    elif decision.managed_by == "unknown":
        lines.append(fmt("fw_manual_unknown"))
    if decision.facts.docker_chains:
        lines.append(fmt("fw_manual_docker_note", chains="، ".join(decision.facts.docker_chains)))
    if decision.facts.tailscale_chains:
        lines.append(fmt("fw_manual_tailscale_note", chains="، ".join(decision.facts.tailscale_chains)))
    lines.append(fmt("fw_manual_verify_hint"))
    return lines


# ═══════════════════════════ پیکربندی اصلی (گام ۱۳) ═══════════════════════════


def configure_firewall(
    ssh_port: int | None,
    derper_enabled: bool,
    policy: str = "ufw",
    dry_run: bool = False,
    state: dict | None = None,
    simulate_installed: set | None = None,
    caddy_active: bool = True,
    listen_port: int | None = None,
) -> FirewallStepResult:
    """اجرای گام فایروال طبق سیاست انتخابی — بدون متوقف‌کردن نصب.

    سیاست‌ها:
      * "ufw" — مدیریت با UFW. اگر فایروال خارجی محدودکننده‌ای (native
        nftables/firewalld/iptables) مدیریت سیستم را در دست داشته باشد، به
        «حفظ فایروال موجود» تغییر مسیر می‌دهیم (pending_action؛ بدون دست‌زدن).
      * "keep" — فایروال موجود حفظ می‌شود؛ هیچ تغییری انجام نمی‌شود؛ وضعیت
        هر پورت از قواعد واقعی (UFW ruleset / policy زنجیره‌ها) و در نبود
        اطمینان، «unknown» گزارش می‌شود.
      * "unmanaged" — مدیریت فایروال کاملاً با مدیر سرور؛ فقط نیازها اعلام
        می‌شود؛ هیچ ادعایی دربارهٔ پورت‌ها نمی‌کنیم.

    خروجیِ pending_action=True یعنی «نصب ادامه می‌یابد؛ این اقدام باقی مانده» —
    این هرگز شکست گام نیست و گام‌های بعدی (سرویس/سلامت/گزارش) اجرا می‌شوند.

    Args:
        ssh_port: پورت SSH (برای قاعدهٔ اول UFW و گزارش نیازها).
        derper_enabled: افزودن 3478/udp برای embedded-DERP.
        policy: یکی از FIREWALL_POLICIES.
        dry_run: فقط برنامه‌ریزی — هیچ فایل/بسته/قاعده‌ای واقعاً تغییر نمی‌کند.
        state: دیکشنری state ابزار (ثبت firewall_snapshot و قواعد افزوده).
        simulate_installed: بسته‌هایی که گام‌های قبلیِ همین اجرای شبیه‌سازی‌شده
            «برنامه‌ریزی نصب» کرده‌اند (در dry-run، which() هنوز None است؛ بدون
            این، گام فایروال نصب ufw را دوباره برنامه‌ریزی می‌کرد).
        caddy_active: Caddy فعال است (install/reuse) → 80/443 لازم است؛ False
            (skip) → فقط پورت Listen واقعی headscale لازم است.
        listen_port: پورت Listen واقعی headscale (وقتی Caddy خاموش است).
    """
    state = state if state is not None else {}
    simulate_installed = simulate_installed or set()
    policy = policy if policy in FIREWALL_POLICIES else "ufw"

    # ۱) بازرسی (فقط-خواندنی — در dry-run هم امن و واقعی)
    facts = inspect_firewall()
    decision = classify_firewall(facts)
    # اعلام شفافِ وضعیت تشخیص‌شده — همان تحلیلی که در state/گزارش ثبت می‌شود
    for reason in decision.reasons:
        print("  " + reason)
    result = FirewallStepResult(
        policy=policy, managed_by=decision.managed_by,
        restrictive=decision.restrictive, facts=facts,
    )
    needed = result.needed_ports(ssh_port, derper_enabled,
                                 caddy_active=caddy_active, listen_port=listen_port)
    service_ports = [p for p in needed if not (ssh_port and p == f"{int(ssh_port)}/tcp")]

    def _record(pending: bool, reasons: list, ports: dict, outcome: str,
                instructions: list | None = None,
                actions_list: list | None = None,
                rules_failed: list | None = None) -> FirewallStepResult:
        result.pending_action = pending
        result.pending_reasons = reasons
        result.port_status = ports
        result.outcome = outcome
        result.manual_instructions = instructions or []
        result.rules_failed = rules_failed or []
        # ports_all_allowed فقط با شواهد: همهٔ پورت‌های لازم وضعیت مجازِ محلیِ
        # معتبر (allowed-by-hem / allowed-local) دارند و هیچ قاعده‌ای شکست نخورده.
        result.ports_all_allowed = (
            not pending
            and not result.rules_failed
            and bool(ports)
            and all(s in ("allowed-by-hem", "allowed-local") for s in ports.values())
        )
        result.ports_open = result.ports_all_allowed  # سازگاری با نام قبلی state
        state["firewall"] = {
            "policy": policy,
            "detected": {
                "managed_by": decision.managed_by,
                "restrictive": decision.restrictive,
                "confidence": decision.confidence,
                "ufw": facts.ufw,
                "firewalld": facts.firewalld,
                "iptables_backend": facts.iptables_backend,
                "input_policy_v4": facts.input_policy_v4,
                "input_policy_v6": facts.input_policy_v6,
                "input_drop_rules": facts.input_drop_rules,
                "docker_chains": facts.docker_chains,
                "tailscale_chains": facts.tailscale_chains,
                "reasons": decision.reasons,
                "checked_at": facts.checked_at,
            },
            "checked_at": facts.checked_at,
            "actions": actions_list or [],
            "ports_all_allowed": result.ports_all_allowed,
            "ports_open": result.ports_all_allowed,  # سازگاری با کلید قبلی
            "ports": result.port_status,
            "rules_failed": result.rules_failed,
            "pending_action": result.pending_action,
            "pending_reasons": result.pending_reasons,
            "manual_instructions": result.manual_instructions,
        }
        return result

    # ─── سیاست C: مدیریت کامل با مدیر سرور — هیچ تغییری، هیچ ادعایی ───
    if policy == "unmanaged":
        reasons = [fmt("fw_unmanaged_note")]
        ports = {p: "unknown" for p in needed}
        if decision.restrictive or decision.managed_by in ("firewalld", "native"):
            reasons.append(decision.reasons[0] if decision.reasons else "")
        instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
        return _record(True, [r for r in reasons if r], ports, "unmanaged", instructions)

    # ─── سیاست B (صریح): حفظ فایروال موجود — تحلیل، بدون تغییر ───
    if policy == "keep":
        if decision.managed_by == "ufw" and facts.ufw_ruleset is not None:
            # قواعد واقعی UFW تحلیل می‌شود — policy پیش‌فرض + قواعد به ترتیب؛
            # هیچ تغییری در قواعد موجود ایجاد نمی‌شود.
            ruleset = facts.ufw_ruleset
            ports: dict = {}
            for p in needed:
                spec = _split_port_spec(p)
                if spec is None:
                    ports[p] = "unknown"
                    continue
                st = ruleset.combined_port_status(spec[0], spec[1])
                ports[p] = {"allowed": "allowed-local", "blocked": "blocked-local"}.get(st, "unknown")
            unallowed = [p for p, s in ports.items() if s != "allowed-local"]
            if unallowed:
                reasons = [
                    fmt("fw_keep_ufw_not_allowed", ports="، ".join(unallowed)),
                    *(decision.reasons or []),
                ]
                instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
                return _record(True, reasons, ports, "preserved", instructions)
            return _record(False, [], ports, "preserved")
        if decision.managed_by in ("firewalld", "native") or decision.restrictive:
            ports = {p: "unknown" for p in needed}
            reasons = [
                fmt("fw_keep_foreign", manager=decision.managed_by),
                *(decision.reasons or []),
            ]
            instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
            return _record(True, reasons, ports, "preserved", instructions)
        if decision.managed_by == "unknown":
            ports = {p: "unknown" for p in needed}
            reasons = [fmt("fw_keep_unknown")]
            instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
            return _record(True, reasons, ports, "preserved", instructions)
        # فایروال محدودکننده‌ای وجود ندارد → پورت‌ها در «فایروال محلی» مجازند.
        # این «مجازبودن محلی» است — دسترسی واقعی از اینترنت چیز دیگری است
        # (فایروال ارائه‌دهنده/NAT/SG) و جداگانه گزارش می‌شود.
        ports = {p: "allowed-local" for p in needed}
        return _record(False, [], ports, "preserved")

    # ─── سیاست A: مدیریت با UFW ───
    # A-1) فایروال خارجی محدودکننده → حفظ + اقدام دستی (نصب ادامه می‌یابد)
    if decision.managed_by in ("firewalld", "native") and decision.restrictive:
        ports = {p: "unknown" for p in needed}
        reasons = [fmt("fw_foreign_preserved", manager=decision.managed_by),
                   *(decision.reasons or [])]
        instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
        return _record(True, reasons, ports, "preserved", instructions)

    # A-2) وضعیت قابل‌تشخیص نیست → بدون تحلیل قطعی دست نمی‌زنیم
    if decision.managed_by == "unknown":
        ports = {p: "unknown" for p in needed}
        reasons = [fmt("fw_unknown_state")]
        instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
        return _record(True, reasons, ports, "preserved", instructions)

    # A-3) بدون پورت SSH مطمئن، فعال‌سازی ufw خطر قفل‌شدن سرور دارد
    if ssh_port is None or not (1 <= int(ssh_port) <= 65535):
        ports = {p: "unknown" for p in needed}
        reasons = [fmt("ssh_port_unknown")]
        instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
        return _record(True, reasons, ports, "preserved", instructions)

    # A-4) snapshot قبل از تغییر — در dry-run فقط مسیر آینده اعلام می‌شود
    ufw_text, ss_text = _snapshot_text()
    actions: list[str] = []
    if dry_run:
        future = Path(C.BACKUP_DIR) / "firewall" / (
            "firewall-snapshot-" + time.strftime("%Y%m%d-%H%M%S") + ".txt"
        )
        snapshot = {
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ufw_status_verbose": ufw_text,
            "ss_tulpn": ss_text,
            "planned_file": str(future),
        }
        print("  " + fmt("firewall_snapshot_planned", path=future))
    else:
        snapshot_path = _save_snapshot_file(ufw_text, ss_text)
        snapshot = {
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ufw_status_verbose": ufw_text,
            "ss_tulpn": ss_text,
        }
        if snapshot_path is not None:
            snapshot["file"] = str(snapshot_path)
            result.snapshot_file = str(snapshot_path)
            print("  " + fmt("firewall_snapshot_saved", path=snapshot_path))
        else:
            print(f"  ⚠ {fmt('firewall_snapshot_state_only')}")
    state["firewall_snapshot"] = snapshot

    # A-5) نصب ufw در صورت نیاز — با احترام به بسته‌های برنامه‌ریزی‌شدهٔ
    #      گام‌های قبلی همین شبیه‌سازی (رفع برنامه‌ریزی تکراری در dry-run)
    ufw_present = which("ufw") is not None or "ufw" in simulate_installed
    status = facts.ufw
    if not ufw_present:
        if dry_run:
            print("  [dry-run] " + fmt("fw_ufw_install_planned"))
            actions.append(fmt("fw_action_install_ufw"))
        else:
            print("ufw نصب نیست؛ در حال نصب از apt …")
            packages.apt_install(["ufw"], dry_run=dry_run)
            actions.append(fmt("fw_action_install_ufw"))
            if which("ufw") is None:
                reasons = [fmt("ufw_install_failed")]
                instructions = _manual_instructions(decision, needed, ssh_port, caddy_active)
                return _record(True, reasons, {p: "unknown" for p in needed},
                               "preserved", instructions)
    if status == "not-installed":
        status = "inactive"  # در اجرای واقعی، همین حالا/گام بسته‌ها نصب شده است

    # A-6) شمارش سرویس‌های شنیده‌شده و رضایت صریح (اصلاح ۴.۶) — فعال‌کردن
    #      UFW نباید بی‌صدا سرویسی را از بیرون قطع کند. در حالت غیرتعاملی به‌جای
    #      توقفِ کل نصب، فعال‌سازی انجام نمی‌شود و به اقدام دستی سپرده می‌شود.
    risky = risky_listeners(parse_ss_listeners(ss_text), ssh_port)
    for ln in risky:
        print(
            "  ⚠ " + fmt(
                "firewall_risky_listener",
                process=ln.process or "فرایند نامشخص",
                port=f"{ln.port}/{ln.proto}",
                bind=ln.bind or "*",
            )
        )
    enable_planned = status == "inactive"
    if risky and enable_planned:
        listing = "\n".join(
            f"    • {ln.process or 'فرایند نامشخص'} — پورت {ln.port}/{ln.proto} "
            f"(اتصال {ln.bind or '*'})"
            for ln in risky
        )
        if is_non_interactive() or dry_run:
            # فعال‌سازی انجام نمی‌شود؛ نصب ادامه می‌یابد (اقدام دستی)
            reasons = [fmt("firewall_consent_deferred")]
            instructions = [fmt("fw_manual_consent_note")] + _manual_instructions(
                decision, needed, ssh_port, caddy_active
            )
            # در dry-run قواعد را «برنامه‌ریزی‌شده» گزارش می‌کنیم؛ در اجرای واقعی
            # اینجا دست نمی‌زنیم و برمی‌گردیم (قاعدهٔ بدون فعال‌سازی نیمه‌کاره نمی‌سازیم)
            return _record(True, reasons, {p: "unknown" for p in needed},
                           "preserved", instructions)
        print(fmt("firewall_consent_title"))
        print(listing)
        try:
            choice = select(
                "ادامه دهیم؟",
                [
                    ("cancel", "لغو — فایروال فعال نشود (پیش‌فرض)"),
                    ("continue", "ادامه — می‌دانم این سرویس‌ها از بیرون قطع می‌شوند"),
                ],
            )
        except (PromptError, NonInteractiveError):
            choice = "cancel"
        if choice != "continue":
            reasons = [fmt("firewall_consent_cancelled")]
            instructions = [fmt("fw_manual_consent_note")] + _manual_instructions(
                decision, needed, ssh_port, caddy_active
            )
            return _record(True, reasons, {p: "unknown" for p in needed},
                           "preserved", instructions)

    # A-7) قواعد — اولِ اول: SSH (idempotent؛ قواعد موجود پاک نمی‌شوند).
    #      موفقیت/شکست «هر قاعده» جداگانه ثبت می‌شود؛ قاعدهٔ شکست‌خورده هرگز
    #      «مجاز» گزارش نمی‌شود (ممیزی بتا.۸: شکست یک ufw allow نادیده گرفته
    #      نمی‌شود) و rollback فقط قواعدِ واقعاً ایجادشدهٔ همین اجرا را برمی‌گرداند.
    rules: list[tuple[int, str, str]] = [(int(ssh_port), "tcp", "SSH (hem)")]
    if caddy_active:
        rules += [(80, "tcp", "HTTP caddy (hem)"), (443, "tcp", "HTTPS caddy (hem)")]
    elif listen_port:
        rules.append((int(listen_port), "tcp", "headscale listen (hem)"))
    if derper_enabled:
        rules.append((3478, "udp", "STUN embedded-DERP (hem)"))

    # قواعد DENY/REJECT موجود روی همین پورت‌ها: حتی بعد از allow ما ممکن است
    # (بسته به ترتیب) جلو بزنند — چنین پورتی را «مجاز» اعلام نمی‌کنیم.
    preexisting_ruleset = facts.ufw_ruleset
    blocked_preexisting: list[str] = []
    if preexisting_ruleset is not None and preexisting_ruleset.parsed:
        for port, proto, _comment in rules:
            if preexisting_ruleset.explicit_block_on(port, proto):
                blocked_preexisting.append(f"{port}/{proto}")

    added: list[str] = []
    failed: list[str] = []
    for port, proto, comment in rules:
        if ufw_allow(port, proto, comment, dry_run=dry_run):
            added.append(f"{port}/{proto}")
            actions.append(f"ufw allow {port}/{proto}")
            _state_append(state, "firewall_rules_added", f"{port}/{proto}")
        else:
            failed.append(f"{port}/{proto}")
            print(f"  ⚠ {fmt('fw_rule_failed', port=f'{port}/{proto}')}")
    result.rules_added = added
    result.rules_failed = failed

    # A-8) فعال‌سازی با بررسی نتیجه — شکستِ فعال‌سازی شکستِ «عملیات فایروال»
    #      است نه شکستِ کل نصب: قواعدِ واقعاً ایجادشدهٔ همین اجرا rollback
    #      می‌شوند (قاعدهٔ شکست‌خورده هرگز در firewall_rules_added نیست) و اقدام
    #      دستی ثبت می‌شود؛ نصب ادامه می‌یابد.
    if enable_planned:
        if not ufw_enable(dry_run=dry_run):
            rollback_rules(state, dry_run=dry_run)
            reasons = [fmt("ufw_enable_failed")]
            instructions = [fmt("fw_manual_enable_note")] + _manual_instructions(
                decision, needed, ssh_port, caddy_active
            )
            return _record(True, reasons, {p: "unknown" for p in needed},
                           "preserved", instructions, actions_list=actions)
        actions.append("ufw --force enable")
        state["firewall_enabled_by_hem"] = True
        state["firewall_was_inactive_before"] = True

    # نتیجهٔ نهایی — فقط قواعدِ «واقعاً ایجادشده» مجاز محسوب می‌شوند؛
    # قاعدهٔ شکست‌خورده یا با DENY قبلیِ متناقض → unknown (ادعای مجاز نمی‌کنیم).
    ports: dict = {}
    for p in needed:
        ports[p] = "allowed-by-hem"
    for p in failed:
        ports[p] = "unknown"
    for p in blocked_preexisting:
        ports[p] = "unknown"  # ترتیب قواعد متناقض قابل تضمین نیست
    pending = bool(failed or blocked_preexisting)
    reasons: list[str] = []
    if failed:
        reasons.append(fmt("fw_pending_failed_rules", ports="، ".join(failed)))
    if blocked_preexisting:
        reasons.append(fmt("fw_pending_conflict_rules", ports="، ".join(blocked_preexisting)))
    result.outcome = "managed"
    _record(pending, reasons, ports, "managed", actions_list=actions,
            rules_failed=failed)
    state["firewall"]["snapshot_file"] = result.snapshot_file
    return result


def rollback_rules(state: dict | None, dry_run: bool = False) -> int:
    """حذف قواعدی که خودمان در همین اجرا افزوده‌ایم (برای شکست فعال‌سازی)."""
    state = state or {}
    removed = 0
    for rule in state.get("firewall_rules_added") or []:
        if ufw_delete(rule, dry_run=dry_run):
            removed += 1
        else:
            logger.warning("حذف قاعده %s ناموفق بود", rule)
    return removed


def firewall_rollback(state: dict | None, dry_run: bool = False) -> tuple[int, bool]:
    """بازگرداندن «فقط» کارهای فایروالِ خودِ ابزار (اصلاح ۴.۶).

    * قواعدی که خودمان افزوده‌ایم (firewall_rules_added در state) حذف می‌شوند.
    * اگر خودمان ufw را در همین اجرا فعال کرده باشیم (firewall_enabled_by_hem)،
      دوباره غیرفعال می‌شود.

    Returns:
        (تعداد قواعد حذف‌شده، آیا ufw غیرفعال شد)
    """
    state = state or {}
    rules = state.get("firewall_rules_added") or []
    removed = 0
    for rule in rules:
        if ufw_delete(rule, dry_run=dry_run):
            removed += 1
        else:
            logger.warning("حذف قاعده %s ناموفق بود", rule)
    disabled = False
    if state.get("firewall_enabled_by_hem"):
        disabled = ufw_disable(dry_run=dry_run)
    return removed, disabled


# سازگاری با تست‌ها/فراخوان‌های قدیمی: «قواعد فایروال دیگری هست؟» حالا یعنی
# «مسیر ورودی واقعاً محدود است؟» (نه صرفِ وجود chain — ریشهٔ باگ Debian 12).
def other_firewall_rules_present() -> bool:
    """آیا فایروال خارجیِ محدودکننده‌ای در مسیر ورودی فعال است؟ (منسوخ اما صادقانه)"""
    return classify_firewall(inspect_firewall()).restrictive


def firewall_setup(ssh_port: int | None, derper_enabled: bool, dry_run: bool = False,
                   state: dict | None = None):
    """جریان قدیمی (سازگاری) — configure_firewall با سیاست پیش‌فرض ufw.

    تفاوت مهم با قبل: «فایروال خارجی محدودکننده» دیگر NeedsActionError
    نمی‌دهد؛ نتیجه به‌صورت pending_action برمی‌گردد تا نصب ادامه یابد.
    """
    result = configure_firewall(
        ssh_port, derper_enabled, policy="ufw", dry_run=dry_run, state=state
    )
    return result.rules_added, None
