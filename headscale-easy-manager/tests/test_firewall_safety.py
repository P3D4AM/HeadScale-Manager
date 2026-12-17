"""تست‌های ایمنی و سیاست‌های فایروال (بازطراحی تسک Debian 12).

پوشش:
  * سیاست A (ufw): نصب/قواعد اول-SSH/idempotent/فعال‌سازی با بررسی نتیجه.
  * سیاست B (keep) و فایروال خارجی محدودکننده در سیاست ufw: حفظ کامل،
    بدون حتی یک فرمان تغییر؛ pending_action (نه شکست، نه موفقیت کاذب).
  * سیاست C (unmanaged): هیچ فرمانی؛ هیچ ادعایی دربارهٔ پورت‌ها.
  * dry-run: snapshot نوشته نمی‌شود (فقط اعلام مسیر آینده)؛ نصب ufw
    دوباره برنامه‌ریزی نمی‌شود (simulate_installed)؛ فرمان جهش‌دهنده هرگز
    بدون dry_run اجرا نمی‌شود.
  * رضایت صریح (اصلاح ۴.۶): غیرتعاملی/dry-run → تعویق، نه توقفِ نصب.
  * rollback فقط کارهای خودمان.
"""

import pytest

from hem import constants as C
from hem.core import prompts
from hem.core.exec import ExecResult, HemExecError
from hem.system import firewall


_SS_CLEAN = """\
Netid  State  Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
tcp    LISTEN 0      128        0.0.0.0:22         0.0.0.0:*     users:(("sshd",pid=800,fd=3))
tcp    LISTEN 0      5          127.0.0.1:5432     0.0.0.0:*     users:(("postgres",pid=900,fd=5))
udp    UNCONN 0      0          0.0.0.0:3478       0.0.0.0:*     users:(("derper",pid=910,fd=6))
"""

_SS_RISKY = _SS_CLEAN + (
    'tcp    LISTEN 0      128        0.0.0.0:8443       0.0.0.0:*     '
    'users:(("custom-svc",pid=950,fd=4))\n'
)

# nft ruleset باز (Debian 12 با Docker) و بسته (policy drop)
_NFT_OPEN = """\
table ip filter {
\tchain INPUT {
\t\ttype filter hook input priority filter; policy accept;
\t}
\tchain FORWARD {
\t\ttype filter hook forward priority filter; policy drop;
\t\tjump DOCKER-USER
\t}
\tchain DOCKER-USER {
\t}
}
"""

_NFT_RESTRICTIVE = """\
table ip filter {
\tchain INPUT {
\t\ttype filter hook input priority filter; policy accept;
\t\ttcp dport 22 accept
\t\tcounter drop
\t}
}
"""


def _fake_run_factory(ss_text: str, *, nft_text: str = "", ipt_text: str = "",
                      enable_fails=False, ufw_status_text="Status: inactive\n",
                      commands=None):
    """run شبیه‌سازی‌شده: پاسخ به ufw/ss/nft/iptables — بقیه خطا می‌دهد."""

    def fake_run(cmd, check=True, timeout=None, dry_run=False, env=None, **kw):
        commands.append((list(cmd), dry_run))
        if cmd[:2] == ["ufw", "status"] and len(cmd) == 2:
            return ExecResult(0, ufw_status_text, "", cmd)
        if cmd[:3] == ["ufw", "status", "verbose"]:
            return ExecResult(0, ufw_status_text + "Default: deny (incoming)\n", "", cmd)
        if cmd[:2] == ["ss", "-tulpn"]:
            return ExecResult(0, ss_text, "", cmd)
        if cmd[:3] == ["nft", "list", "ruleset"]:
            if nft_text:
                return ExecResult(0, nft_text, "", cmd)
            return ExecResult(1, "", "permission denied", cmd)
        if cmd[:2] == ["iptables", "-S"]:
            if ipt_text:
                return ExecResult(0, ipt_text, "", cmd)
            return ExecResult(1, "", "permission denied", cmd)
        if cmd == ["iptables", "-V"]:
            return ExecResult(0, "iptables v1.8.9 (nf_tables)\n", "", cmd)
        if cmd[:3] == ["ufw", "--force", "enable"]:
            if enable_fails:
                raise HemExecError(ExecResult(1, "", "enable failed", cmd))
            return ExecResult(0, "Firewall is active and enabled on system startup\n", "", cmd)
        if cmd[:3] == ["ufw", "--force", "disable"]:
            return ExecResult(0, "Firewall stopped and disabled on system startup\n", "", cmd)
        if cmd[:2] == ["ufw", "allow"]:
            return ExecResult(0, "Rule added", "", cmd)
        if cmd[:2] == ["ufw", "delete"]:
            return ExecResult(0, "Rule deleted", "", cmd)
        raise AssertionError(f"فرمان غیرمنتظره: {cmd}")

    return fake_run


def _setup(monkeypatch, tmp_path, ss_text=_SS_CLEAN, *, nft_text="", ipt_text="",
           ufw_installed=True, enable_fails=False, ufw_status_text="Status: inactive\n"):
    """mock کامل run/which + مسیرهای C به tmp — هیچ فایل واقعی نوشته نمی‌شود."""
    monkeypatch.setattr(C, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(C, "LOG_DIR", str(tmp_path / "logs"))
    commands: list[tuple[list, bool]] = []
    now_installed: set[str] = set()  # بسته‌هایی که «نصب» شبیه‌سازی شده‌اند

    def fake_which(name):
        if name == "ufw":
            if "ufw" in now_installed or ufw_installed:
                return "/usr/sbin/ufw"
            return None
        if name in ("nft", "iptables"):
            return None  # بدون nft/iptables → تحلیل از متن شبیه‌سازی‌شده
        return None

    monkeypatch.setattr(firewall, "run", _fake_run_factory(
        ss_text, nft_text=nft_text, ipt_text=ipt_text,
        enable_fails=enable_fails, ufw_status_text=ufw_status_text, commands=commands,
    ))
    monkeypatch.setattr(firewall, "which", fake_which)
    # نصب بستهٔ ufw — شبیه‌سازی: نصب واقعی نمی‌شود ولی مثل واقعیت، «ufw»
    # بعدش موجود می‌شود (which دیگر None نمی‌دهد).
    def fake_apt_install(names, dry_run=False, timeout=1800, **kw):
        commands.append((["apt-get", "install", "-y", *names], dry_run))
        if not dry_run:
            now_installed.update(str(n) for n in names)
        class _R:  # noqa: D401 — شبیه‌سازی ExecResult
            returncode, stdout, stderr, cmd = 0, "", "", names
        return _R()

    monkeypatch.setattr(firewall.packages, "apt_install", fake_apt_install)

    # فرمان‌های فقط-خواندنیِ مجاز — بازرسی وضعیت، نه تغییر (حتی در dry-run
    # این‌ها واقعاً اجرا می‌شوند چون عارضه‌ای ندارند و مبنای تحلیل‌اند).
    _READONLY = (
        ("nft", "list"), ("iptables", "-S"), ("iptables", "-V"), ("ip6tables",),
        ("ufw", "status"), ("ss",), ("dpkg-query",), ("firewall-cmd",),
    )

    def _is_readonly(cmd):
        return any(tuple(cmd[:len(p)]) == p for p in _READONLY)

    def _mutating():
        """فرمان‌های جهش‌دهندهٔ اجراشده (بدون dry_run و فقط-خواندنی نبودن)."""
        return [c for c, dr in commands if not dr and not _is_readonly(c)]

    return commands, _mutating


def _set_facts(monkeypatch, **kw):
    """تصویر فایروال را مستقیم جای‌گذاری می‌کند (جای inspect_firewall)."""
    base = dict(ufw="inactive", nft_seen=True, input_policy_v4="accept",
                input_policy_v6="accept", input_drop_rules=0)
    base.update(kw)
    facts = firewall.FirewallFacts(**base)
    monkeypatch.setattr(firewall, "inspect_firewall", lambda: facts)
    return facts


# ═══════════ سیاست A: مدیریت با UFW ═══════════

def test_policy_ufw_cleanserver_installs_rules_enables(tmp_path, monkeypatch, capsys):
    """سناریو ۱/۸: بدون فایروال محدودکننده → نصب ufw (اگر نباشد)، اول SSH،
    قواعد، فعال‌سازی؛ ports_open=True."""
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=False)
    _set_facts(monkeypatch, ufw="not-installed", nft_seen=False,
               input_policy_v4="unknown")
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=True, policy="ufw",
                                    dry_run=False, state=state,
                                    simulate_installed=set())
    assert r.outcome == "managed" and r.pending_action is False
    assert r.rules_added == ["22/tcp", "80/tcp", "443/tcp", "3478/udp"]
    assert r.ports_open is True
    assert state["firewall"]["ports"]["443/tcp"] == "allowed-by-hem"
    # اولِ اول SSH — ترتیب قواعد
    allows = [c for c, dr in commands if c[:2] == ["ufw", "allow"] and not dr]
    assert allows[0] == ["ufw", "allow", "22/tcp", "comment", "SSH (hem)"]
    assert ["ufw", "--force", "enable"] in [c for c, dr in commands if not dr]


def test_policy_ufw_idempotent_rerun_ufw_active(tmp_path, monkeypatch):
    """سناریو ۱۶: اجرای مجدد با ufw فعال → قواعد مجدد (idempotent)؛ فعال‌سازی
    مجدد نمی‌شود؛ هیچ حذفی نیست؛ قواعد موجود کاربر پاک نمی‌شوند."""
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=True,
                      ufw_status_text="Status: active\n")
    _set_facts(monkeypatch, ufw="active")
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert r.outcome == "managed" and r.ports_open is True
    assert ["ufw", "--force", "enable"] not in [c for c, dr in commands if not dr]
    assert not any(c[:2] == ["ufw", "delete"] for c, dr in commands)
    # ufw نصب است → هیچ apt نصبی برنامه‌ریزی نمی‌شود
    assert not any(c[:2] == ["apt-get", "install"] for c, dr in commands)


def test_enable_failure_rolls_back_rules_and_defers(tmp_path, monkeypatch):
    """شکست فعال‌سازی: قواعد خودمان rollback؛ pending_action — «عملیات فایروال»
    شکست می‌خورد ولی نتیجه «اقدام پس از نصب» است نه توقف نصب."""
    commands, mutating = _setup(monkeypatch, tmp_path, enable_fails=True)
    _set_facts(monkeypatch)
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state=state)
    assert r.outcome == "preserved" and r.pending_action is True
    assert r.ports_open is False
    # قواعد افزوده‌شدهٔ همین اجرا حذف شدند (rollback)
    deletes = [c for c, dr in commands if c[:2] == ["ufw", "delete"] and not dr]
    assert deletes == [["ufw", "delete", "allow", "22/tcp"],
                       ["ufw", "delete", "allow", "80/tcp"],
                       ["ufw", "delete", "allow", "443/tcp"]]


def test_risky_service_noninteractive_defers_not_blocks(tmp_path, monkeypatch, capsys):
    """اصلاح ۴.۶ در پوستهٔ جدید: سرویس ناشناس + غیرتعاملی → فعال‌سازی انجام
    نمی‌شود (بدون قطع بی‌صدای سرویس) و به اقدام دستی سپرده می‌شود؛ نصب
    ادامه می‌یابد — نه NeedsActionError، نه هیچ قاعدهٔ نیمه‌کاره."""
    commands, mutating = _setup(monkeypatch, tmp_path, ss_text=_SS_RISKY)
    _set_facts(monkeypatch)
    monkeypatch.setattr(prompts, "_NON_INTERACTIVE", True)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert r.pending_action is True and r.outcome == "preserved"
    assert not any(c[:2] == ["ufw", "allow"] for c, dr in commands if not dr)
    assert ["ufw", "--force", "enable"] not in [c for c, dr in commands if not dr]
    out = capsys.readouterr().out
    assert "custom-svc" in out and "8443" in out
    # پیام تعویق صریح است
    assert r.pending_reasons and "فعال‌سازی UFW انجام نشد" in r.pending_reasons[0]


def test_risky_service_interactive_continue_proceeds(tmp_path, monkeypatch):
    commands, mutating = _setup(monkeypatch, tmp_path, ss_text=_SS_RISKY)
    _set_facts(monkeypatch)
    monkeypatch.setattr(prompts, "_NON_INTERACTIVE", False)
    monkeypatch.setattr(firewall, "select", lambda prompt, opts: "continue")
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=True, policy="ufw",
                                    dry_run=False, state=state)
    assert r.outcome == "managed" and r.pending_action is False
    assert r.rules_added == ["22/tcp", "80/tcp", "443/tcp", "3478/udp"]
    assert ["ufw", "--force", "enable"] in [c for c, dr in commands if not dr]
    assert state["firewall_enabled_by_hem"] is True


def test_risky_service_interactive_cancel_preserves(tmp_path, monkeypatch):
    """لغوی کاربر = حفظ وضع موجود — بدون هیچ تغییری، با اقدام دستی."""
    commands, mutating = _setup(monkeypatch, tmp_path, ss_text=_SS_RISKY)
    _set_facts(monkeypatch)
    monkeypatch.setattr(prompts, "_NON_INTERACTIVE", False)
    monkeypatch.setattr(firewall, "select", lambda prompt, opts: "cancel")
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert r.pending_action is True
    assert not any(c[:2] == ["ufw", "allow"] for c, dr in commands if not dr)


def test_loopback_and_allowed_ports_do_not_block(tmp_path, monkeypatch, capsys):
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    monkeypatch.setattr(prompts, "_NON_INTERACTIVE", True)
    r = firewall.configure_firewall(22, derper_enabled=True, policy="ufw",
                                    dry_run=False, state={})
    assert r.outcome == "managed" and "3478/udp" in r.rules_added
    out = capsys.readouterr().out
    assert "postgres" not in out and "5432" not in out


# ═══════════ سیاست A: فایروال خارجی محدودکننده ═══════════

def test_foreign_restrictive_firewall_preserved_not_blocked(tmp_path, monkeypatch, capsys):
    """هستهٔ گزارش کاربر: Debian 12 + فایروال خارجی محدودکننده → حفظ کامل؛
    هیچ فرمان تغییر (ufw/نصب/enable) اجرا نمی‌شود؛ pending_action؛ دستورالعمل
    متناسب؛ NOT NeedsActionError."""
    commands, mutating = _setup(monkeypatch, tmp_path, nft_text=_NFT_RESTRICTIVE)
    # بازرسی واقعی روی متن شبیه‌سازی‌شدهٔ nft — مسیر کامل inspect را می‌سنجد
    monkeypatch.setattr(firewall, "which", lambda name: {
        "ufw": "/usr/sbin/ufw", "nft": "/usr/sbin/nft"}.get(name))
    monkeypatch.setattr(firewall, "ufw_status", lambda: "inactive")
    r = firewall.configure_firewall(22, derper_enabled=True, policy="ufw",
                                    dry_run=False, state={})
    assert r.outcome == "preserved" and r.pending_action is True
    assert r.ports_open is False
    # هیچ فرمان جهش‌دهنده‌ای اجرا نشد
    assert not any(c[:2] == ["ufw", "allow"] for c, dr in commands)
    assert not any(c[:2] == ["ufw", "--force"] for c, dr in commands)
    assert not any(c[:2] == ["apt-get"] for c, dr in commands)
    # دستورالعمل: پورت‌های لازم + راهنمای nftables (نه حذف قواعد)
    joined = "\n".join(r.manual_instructions)
    assert "22/tcp" in joined and "80/tcp" in joined and "443/tcp" in joined and "3478/udp" in joined
    assert "nftables" in joined
    out = capsys.readouterr().out
    assert "drop" in out or "محدودکننده" in out


def test_foreign_open_nftables_allows_ufw_management(tmp_path, monkeypatch):
    """سناریو ۲: Debian 12 + nftables با INPUT accept (و Docker در FORWARD) →
    اشتباهِ قدیم (تشخیص فایروال فعال) دیگر رخ نمی‌دهد؛ مسیر UFW می‌رود."""
    commands, mutating = _setup(monkeypatch, tmp_path, nft_text=_NFT_OPEN)
    monkeypatch.setattr(firewall, "which", lambda name: {
        "ufw": "/usr/sbin/ufw", "nft": "/usr/sbin/nft"}.get(name))
    monkeypatch.setattr(firewall, "ufw_status", lambda: "inactive")
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert r.outcome == "managed"
    assert ["ufw", "--force", "enable"] in [c for c, dr in commands if not dr]


# ═══════════ سیاست B: keep ═══════════

def test_policy_keep_restrictive_reports_without_touching(tmp_path, monkeypatch):
    """سناریو ۹: انتخاب حفظ فایروال موجود → صفر فرمانِ تغییر؛ pending با تحلیل.
    (فرمان‌های فقط-خواندنیِ بازرسی مجازند — «تغییر» ممنوع است.)"""
    commands, mutating = _setup(monkeypatch, tmp_path, nft_text=_NFT_RESTRICTIVE)
    monkeypatch.setattr(firewall, "which", lambda name: {
        "ufw": "/usr/sbin/ufw", "nft": "/usr/sbin/nft"}.get(name))
    monkeypatch.setattr(firewall, "ufw_status", lambda: "inactive")
    r = firewall.configure_firewall(22, derper_enabled=True, policy="keep",
                                    dry_run=False, state={})
    assert r.outcome == "preserved" and r.pending_action is True
    assert mutating() == []  # هیچ فرمان جهش‌دهنده‌ای اجرا نشد
    assert not any(c[:2] in (["ufw", "allow"], ["apt-get", "install"]) for c, dr in commands)
    assert r.port_status["3478/udp"] == "unknown"


def test_policy_keep_open_reports_allowed_local_not_open(tmp_path, monkeypatch):
    """سیاست keep بدون فایروال محدودکننده → «allowed-local» (ادعای محلی) —
    هرگز واژهٔ open/verified برای چیزی که از بیرون بررسی نشده استفاده نمی‌شود."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="keep",
                                    dry_run=False, state={})
    assert r.pending_action is False and r.ports_all_allowed is True
    assert r.port_status["443/tcp"] == "allowed-local"
    assert commands == []  # تحلیل با فرمان فقط-خواندنیِ ماک‌شده انجام شد؛ تغییری نه


# ═══════════ سیاست C: unmanaged ═══════════

def test_policy_unmanaged_never_touches_never_claims(tmp_path, monkeypatch):
    """سیاست C: بدون فایروال محدودکننده هم → هیچ ادعای بازبودن؛ با فایروال
    محدودکننده → همان؛ همیشه صفر فرمان."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    r = firewall.configure_firewall(22, derper_enabled=True, policy="unmanaged",
                                    dry_run=False, state={})
    assert r.outcome == "unmanaged" and r.pending_action is True
    assert r.ports_all_allowed is False
    assert commands == []
    # بدون بررسی، هیچ ادعایی — همهٔ پورت‌ها «نامشخص»
    assert r.port_status == {"22/tcp": "unknown", "80/tcp": "unknown",
                              "443/tcp": "unknown", "3478/udp": "unknown"}


# ═══════════ dry-run: بدون هیچ عارضه‌ای ═══════════

def test_dry_run_no_snapshot_file_only_planned_path(tmp_path, monkeypatch, capsys):
    """سناریو ۱۳: در dry-run هیچ فایلی نوشته نمی‌شود؛ فقط مسیر آینده اعلام
    می‌شود؛ پوشهٔ BACKUP_DIR هم ساخته نمی‌شود."""
    _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=True, state=state)
    out = capsys.readouterr().out
    backups = tmp_path / "backups"
    assert not backups.exists(), "در dry-run پوشهٔ backups نباید ساخته شود"
    assert "[dry-run]" in out and "firewall-snapshot" in out
    assert "planned_file" in state["firewall_snapshot"]
    assert "file" not in state["firewall_snapshot"]
    assert r.outcome == "managed"


def test_dry_run_no_duplicate_ufw_install_with_simulate_installed(tmp_path, monkeypatch, capsys):
    """سناریو ۱۴: گام بسته‌ها قبلاً ufw را برنامه‌ریزی کرده (simulate_installed)
    → گام فایروال دوباره apt install ufw برنامه‌ریزی نمی‌کند."""
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=False)
    _set_facts(monkeypatch, ufw="not-installed", nft_seen=False,
               input_policy_v4="unknown")
    firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                dry_run=True, state={},
                                simulate_installed={"ufw"})
    apt_plans = [c for c, dr in commands if c[:2] == ["apt-get", "install"]]
    assert apt_plans == [], "ufw قبلاً برنامه‌ریزی شده بود — نباید دوباره برنامه‌ریزی شود"
    # قواعد و فعال‌سازی برنامه‌ریزی می‌شوند (dry_run=True)
    assert all(dr for c, dr in commands if c[:2] == ["ufw", "allow"])
    assert any(c[:3] == ["ufw", "--force", "enable"] and dr for c, dr in commands)


def test_dry_run_without_simulate_plans_ufw_once(tmp_path, monkeypatch, capsys):
    """اگر گام بسته‌ها ufw را برنامه‌ریزی نکرده باشد (مثلاً resume)، گام
    فایروال همان یک‌بار آن را «اعلام» می‌کند — نه اجرای apt و نه تکرار."""
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=False)
    _set_facts(monkeypatch, ufw="not-installed", nft_seen=False,
               input_policy_v4="unknown")
    state = {}
    firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                dry_run=True, state=state, simulate_installed=set())
    out = capsys.readouterr().out
    # هیچ apt واقعی/شبیهازی اجرا نشد؛ فقط اعلام برنامه (گام ۹ صادرکنندهٔ
    # فرمان dry-run مربوط به نصب ufw است — نه اینجا)
    assert not any(c[:2] == ["apt-get", "install"] for c, dr in commands)
    assert mutating() == []
    assert "ufw" in out  # برنامهٔ نصب ufw اعلام شد
    # نصب ufw فقط یک‌بار در اقدامات ثبت شد (نه دوبار)
    assert state["firewall"]["actions"].count("نصب بستهٔ ufw (apt)") == 1


def test_real_run_snapshot_file_written_with_rules_and_ports(tmp_path, monkeypatch):
    """اصلاح ۴.۶ در نصب واقعی حفظ شد: فایل snapshot با ۰۶۰۰ + ثبت در state."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    state = {}
    firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                dry_run=False, state=state)
    snap_dir = tmp_path / "backups" / "firewall"
    files = list(snap_dir.glob("firewall-snapshot-*.txt"))
    assert files, "فایل snapshot باید در BACKUP_DIR/firewall نوشته شود"
    content = files[0].read_text(encoding="utf-8")
    assert "Status: inactive" in content
    assert "0.0.0.0:22" in content and "sshd" in content
    assert (files[0].stat().st_mode & 0o777) == 0o600
    snap = state["firewall_snapshot"]
    assert snap["file"] == str(files[0])


# ═══════════ rollback (اصلاح ۴.۶) ═══════════

def test_firewall_rollback_removes_rules_and_disables(tmp_path, monkeypatch):
    commands, mutating = _setup(monkeypatch, tmp_path)
    state = {
        "firewall_rules_added": ["22/tcp", "80/tcp", "443/tcp"],
        "firewall_enabled_by_hem": True,
    }
    removed, disabled = firewall.firewall_rollback(state)
    assert removed == 3 and disabled is True
    deletes = [c for c, dr in commands if c[:2] == ["ufw", "delete"]]
    assert deletes == [
        ["ufw", "delete", "allow", "22/tcp"],
        ["ufw", "delete", "allow", "80/tcp"],
        ["ufw", "delete", "allow", "443/tcp"],
    ]
    assert ["ufw", "--force", "disable"] in [c for c, dr in commands]


def test_firewall_rollback_without_enable_keeps_ufw(tmp_path, monkeypatch):
    commands, mutating = _setup(monkeypatch, tmp_path)
    state = {"firewall_rules_added": ["22/tcp"]}
    removed, disabled = firewall.firewall_rollback(state)
    assert removed == 1 and disabled is False
    assert ["ufw", "--force", "disable"] not in [c for c, dr in commands]


def test_parse_ss_listeners_shapes():
    listeners = firewall.parse_ss_listeners(_SS_RISKY)
    by_port = {ln.port: ln for ln in listeners}
    assert by_port[22].process == "sshd"
    assert by_port[5432].bind == "127.0.0.1"
    assert by_port[8443].process == "custom-svc"
    assert by_port[3478].proto == "udp"

    ipv6 = 'tcp   LISTEN 0 128 [::]:9090 [::]:* users:(("headscale",pid=1,fd=7))'
    parsed = firewall.parse_ss_listeners(ipv6)
    assert parsed[0].bind == "::" and parsed[0].port == 9090


def test_ssh_port_unknown_defers_with_instructions(tmp_path, monkeypatch):
    """بدون پورت SSH مطمئن → فعال‌سازی انجام نمی‌شود (خطر قفل‌شدن) اما
    pending_action است، نه شکست نصب."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    r = firewall.configure_firewall(None, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert r.pending_action is True and r.ports_open is False
    assert not any(c[:2] == ["ufw", "allow"] for c, dr in commands if not dr)


# ═══════════ ممیزی بتا.۸: شکست قاعده، تعارض، keep با UFW فعال، پورت‌های واقعی ═══════════

_UFW_DENY_DEFAULT = """\
Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), disabled (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
22/tcp (v6)                ALLOW IN    Anywhere (v6)
"""


def _ufw_active_facts(text):
    facts = firewall.FirewallFacts(
        ufw="active", nft_seen=False, input_policy_v4="unknown",
        ufw_ruleset=firewall.parse_ufw_status_verbose(text),
    )
    return facts


def test_rule_failure_is_tracked_per_port(tmp_path, monkeypatch, capsys):
    """شکست یک «ufw allow» نادیده گرفته نمی‌شود: همان پورت unknown می‌ماند،
    عملیات «managed با اقدام باقی‌مانده» است و هرگز موفقیت کامل گزارش نمی‌شود."""
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=True,
                                ufw_status_text="Status: active\n")

    def fake_run(cmd, check=True, timeout=None, dry_run=False, env=None, **kw):
        commands.append((list(cmd), dry_run))
        from hem.core.exec import ExecResult
        if cmd[:2] == ["ufw", "allow"] and "443/tcp" in cmd:
            raise firewall.HemExecError(ExecResult(1, "", "rule failed", list(cmd)))
        if cmd[:3] == ["ufw", "status", "verbose"]:
            return ExecResult(0, "Status: active\nDefault: deny (incoming)\n", "", list(cmd))
        if cmd[:2] == ["ss", "-tulpn"]:
            return ExecResult(0, _SS_CLEAN, "", list(cmd))
        return ExecResult(0, "Rule added\n", "", list(cmd))

    monkeypatch.setattr(firewall, "run", fake_run)
    facts = _ufw_active_facts(_UFW_DENY_DEFAULT)
    monkeypatch.setattr(firewall, "inspect_firewall", lambda: facts)
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state=state)
    assert r.outcome == "managed"
    assert r.pending_action is True          # قاعدهٔ شکست‌خورده → اقدام باقی‌مانده
    assert r.rules_failed == ["443/tcp"]
    assert r.rules_added == ["22/tcp", "80/tcp"]
    assert r.port_status == {"22/tcp": "allowed-by-hem", "80/tcp": "allowed-by-hem",
                              "443/tcp": "unknown"}
    assert r.ports_all_allowed is False
    # rollback فقط قواعدِ واقعاً ایجادشده را برمی‌گرداند (443 در آن نیست)
    removed = firewall.rollback_rules(state, dry_run=False)
    assert removed == 2
    assert state.get("firewall_rules_added") == ["22/tcp", "80/tcp"]


def test_conflicting_preexisting_deny_is_not_claimed_allowed(tmp_path, monkeypatch, capsys):
    """قاعدهٔ DENY موجودِ مدیر سرور + allow ما → ترتیب ارزیابی تضمینی نیست؛
    آن پورت «مجاز» اعلام نمی‌شود و قاعدهٔ موجود حذف نمی‌شود."""
    text = _UFW_DENY_DEFAULT + "443/tcp                    DENY IN     Anywhere\n"
    commands, mutating = _setup(monkeypatch, tmp_path, ufw_installed=True,
                                ufw_status_text="Status: active\n")

    def fake_run(cmd, check=True, timeout=None, dry_run=False, env=None, **kw):
        commands.append((list(cmd), dry_run))
        from hem.core.exec import ExecResult
        if cmd[:3] == ["ufw", "status", "verbose"]:
            return ExecResult(0, "Status: active\nDefault: deny (incoming)\n", "", list(cmd))
        if cmd[:2] == ["ss", "-tulpn"]:
            return ExecResult(0, _SS_CLEAN, "", list(cmd))
        return ExecResult(0, "Rule added\n", "", list(cmd))

    monkeypatch.setattr(firewall, "run", fake_run)
    facts = _ufw_active_facts(text)
    monkeypatch.setattr(firewall, "inspect_firewall", lambda: facts)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=False, state={})
    assert "443/tcp" in r.rules_added          # قاعدهٔ allow ساخته شد…
    assert r.port_status["443/tcp"] == "unknown"  # …اما ادعای مجاز نمی‌کنیم
    assert r.pending_action is True
    assert any("443" in reason for reason in r.pending_reasons)
    # هیچ قاعدهٔ موجود حذف نشد
    assert not any(c[:2] == ["ufw", "delete"] for c, dr in commands)


def test_keep_with_ufw_active_analyzes_real_rules(tmp_path, monkeypatch):
    """سیاست keep با UFW فعال: قواعد واقعی تحلیل می‌شود؛ بدون قاعده برای پورت
    لازم (policy deny) → unknown/blocked؛ «UFW فعال» یعنی «همه‌چیز باز» نیست."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    facts = _ufw_active_facts(_UFW_DENY_DEFAULT)  # فقط SSH مجاز است
    monkeypatch.setattr(firewall, "inspect_firewall", lambda: facts)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="keep",
                                    dry_run=False, state={})
    assert r.outcome == "preserved" and r.pending_action is True
    assert mutating() == []  # سیاست keep: هیچ تغییری
    assert r.port_status["22/tcp"] == "allowed-local"
    assert r.port_status["80/tcp"] == "blocked-local"   # policy deny بدون قاعده
    assert r.port_status["443/tcp"] == "blocked-local"
    assert r.ports_all_allowed is False


def test_keep_with_ufw_active_all_allowed(tmp_path, monkeypatch):
    text = _UFW_DENY_DEFAULT + (
        "80,443/tcp                 ALLOW IN    Anywhere\n"
        "80,443/tcp (v6)            ALLOW IN    Anywhere (v6)\n"
    )
    commands, mutating = _setup(monkeypatch, tmp_path)
    facts = _ufw_active_facts(text)
    monkeypatch.setattr(firewall, "inspect_firewall", lambda: facts)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="keep",
                                    dry_run=False, state={})
    assert r.pending_action is False
    assert all(s == "allowed-local" for s in r.port_status.values())
    assert r.ports_all_allowed is True
    assert mutating() == []


def test_needed_ports_follow_caddy_skip(tmp_path, monkeypatch, capsys):
    """caddy_active=False → به‌جای 80/443، پورت Listen واقعی headscale لازم است؛
    پورت غیرضروری در قواعد باز نمی‌شود."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    state = {}
    r = firewall.configure_firewall(22, derper_enabled=False, policy="ufw",
                                    dry_run=True, state=state,
                                    simulate_installed={"ufw"},
                                    caddy_active=False, listen_port=8080)
    allows = [c for c, dr in commands if c[:2] == ["ufw", "allow"]]
    specs = [a[2] for a in allows]
    assert "8080/tcp" in specs
    assert "80/tcp" not in specs and "443/tcp" not in specs
    assert r.needed_ports(22, False, caddy_active=False, listen_port=8080) == \
        ["22/tcp", "8080/tcp"]


def test_needed_ports_with_derp_and_https(tmp_path, monkeypatch):
    """Caddy فعال + DERP فعال → SSH، 80، 443 و 3478/udp (پیکربندی کامل)."""
    res = firewall.FirewallStepResult()
    assert res.needed_ports(22, True, caddy_active=True) == \
        ["22/tcp", "80/tcp", "443/tcp", "3478/udp"]
    assert res.needed_ports(None, False, caddy_active=True) == ["80/tcp", "443/tcp"]


def test_unmanaged_with_no_firewall_still_pending(tmp_path, monkeypatch):
    """سیاست unmanaged حتی بدون هیچ فایروال: پورت‌ها unknown و اقدام ثبت
    می‌شود (هیچ بررسی‌ای انجام نشده — ادعایی نمی‌کنیم)."""
    commands, mutating = _setup(monkeypatch, tmp_path)
    _set_facts(monkeypatch)
    r = firewall.configure_firewall(22, derper_enabled=False, policy="unmanaged",
                                    dry_run=False, state={})
    assert r.pending_action is True
    assert set(r.port_status.values()) == {"unknown"}
    assert mutating() == []
