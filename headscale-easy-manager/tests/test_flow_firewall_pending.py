"""تست‌های سطح جریان — توقف‌نشدن نصب در گام ۱۳ و وضعیت نهایی صادقانه.

سناریوها (تسک Debian 12):
  * (۱۰) فایروال خارجی محدودکننده → گام ۱۳ pending_action؛ گام‌های ۱۴–۱۷
    اجرا می‌شوند؛ وضعیت نهایی pending_verification (نه partial_failure)؛
    کد خروج ۴ (نه ۱).
  * (۱۱) پورت‌های تأییدنشده → هرگز full_success؛ استثنای دقیق: پروب بیرونی
    HTTPS همهٔ پورت‌های لازم (بدون DERP) را واقعاً تأیید کرده → full_success.
  * (۱۲) DNS نامعتبر + فایروال نیازمند اقدام → هر دو علت مستقل و شفاف.
  * رگرسیون مسیر سالم: مدیریت با UFW موفق + HTTPS تأییدشده → full_success.

این تست‌ها جریان «واقعی» (غیر dry-run) را با همهٔ عوارض جانبی ماک‌شده اجرا
می‌کنند تا منطق وضعیت نهایی و ادامهٔ گام‌ها واقعاً از همان کد نصب عبور کند.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hem import constants as C  # noqa: E402
from hem.installer import flow as flowmod  # noqa: E402
from hem.installer.answers import load_from_file  # noqa: E402
from hem.system import firewall as fw  # noqa: E402

_GOOD_CONF = """\
domain: flow.example.com
magic_dns_base: ts.flow.example.com
headscale_version: "0.29.5"
caddy_mode: {caddy_mode}
embedded_derp: {derp}
firewall_policy: {policy}
ssh_port: "22"
first_user: admin
acme_email: ""
"""


# ═══════════ harness: جریان کامل با همهٔ عوارض ماک‌شده ═══════════


def _facts_restrictive():
    return fw.FirewallFacts(
        ufw="inactive", firewalld="inactive", iptables_backend="",
        input_policy_v4="accept", input_policy_v6="accept",
        input_drop_rules=3, nft_seen=True,
    )


def _facts_clean():
    return fw.FirewallFacts(
        ufw="inactive", firewalld="inactive", iptables_backend="",
        input_policy_v4="accept", input_policy_v6="accept",
        input_drop_rules=0, nft_seen=False,
    )


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    """محیط نصبِ کاملاً ماک‌شده — هیچ دستور سیستمی واقعی اجرا نمی‌شود.

    خروجی: تابع build(dry_run, policy, **over) که یک InstallFlow آماده برمی‌گرداند.
    """
    # مسیرهای حساس → tmp
    monkeypatch.setattr(C, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(C, "ANSWERS_FILE", str(tmp_path / "answers.yaml"))
    monkeypatch.setattr(C, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(C, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(C, "HEADSCALE_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(C, "CADDYFILE_PATH", str(tmp_path / "Caddyfile"))

    # پیش‌نیازها/شبکه
    from hem.network import dnscheck
    from hem.network import ips as net_ips
    from hem.system import preflight, services

    # جریانِ «واقعی» بدون root اجرا نمی‌شود — در تست، root بودن شبیه‌سازی
    # می‌شود (همهٔ عوارض جانبی ماک‌شده‌اند؛ هیچ دستور سیستمی واقعی اجرا نمی‌شود)
    monkeypatch.setattr(flowmod, "is_root", lambda: True)
    monkeypatch.setattr(
        preflight, "run_preflight",
        lambda: SimpleNamespace(ok=True, render=lambda: "پیش‌نیازها OK"),
    )
    monkeypatch.setattr(net_ips, "server_addresses", lambda: (["203.0.113.10"], []))
    monkeypatch.setattr(net_ips, "public_ip_from_api", lambda: "203.0.113.10")

    # بسته‌ها
    from hem.system import packages as pkgs
    monkeypatch.setattr(pkgs, "apt_update", lambda **kw: None)
    monkeypatch.setattr(pkgs, "apt_install", lambda names, **kw: None)

    # headscale
    from hem.headscale import installer as hs_installer
    monkeypatch.setattr(hs_installer, "is_installed", lambda: False)
    monkeypatch.setattr(hs_installer, "current_version", lambda: "0.29.5")
    monkeypatch.setattr(hs_installer, "_arch", lambda: "amd64")
    monkeypatch.setattr(hs_installer, "resolve_target_version",
                        lambda v=None: ("0.29.5", "f" * 64))
    monkeypatch.setattr(hs_installer, "download", lambda url, dest, expected_sha256=None: None)
    monkeypatch.setattr(hs_installer, "install_deb", lambda p: None)

    # پیکربندی headscale — flow این‌ها را «از» ماژول ایمپورت کرده؛ باید در
    # فضای‌نام خود flow پچ شوند تا واقعاً اعمال شوند
    monkeypatch.setattr(flowmod, "write_config", lambda path, content, dry_run=False: None)
    monkeypatch.setattr(flowmod, "validate_config", lambda dry_run=False: (True, "ok"))

    # caddy (reuse)
    from hem.proxy import caddy
    monkeypatch.setattr(caddy, "caddy_installed", lambda: True)
    monkeypatch.setattr(caddy, "get_caddyfile_path", lambda: C.CADDYFILE_PATH)
    monkeypatch.setattr(caddy, "backup_caddyfile",
                        lambda path, dry_run=False: str(tmp_path / "caddy.bak"))
    monkeypatch.setattr(caddy, "inject_site_block",
                        lambda domain, path, dry_run=False: True)
    monkeypatch.setattr(caddy, "validate_caddy", lambda path, dry_run=False: (True, "ok"))
    monkeypatch.setattr(caddy, "reload_caddy", lambda: None)

    # سرویس‌ها
    monkeypatch.setattr(services, "daemon_reload", lambda dry_run=False: None)
    monkeypatch.setattr(services, "systemctl", lambda action, unit, dry_run=False: None)
    monkeypatch.setattr(services, "service_active", lambda unit: True)
    monkeypatch.setattr(services, "wait_healthy", lambda unit, timeout=60: True)
    monkeypatch.setattr(services, "journal_logs", lambda unit, lines=20: [])

    # سلامت headscale
    from hem.headscale import ctl
    monkeypatch.setattr(ctl, "health", lambda: "healthy")
    monkeypatch.setattr(ctl, "users_list", lambda: [])
    monkeypatch.setattr(ctl, "users_create", lambda name: None)

    # فایروال — بازرسی ماک‌شده؛ فرمان‌های ufw ثبت و موفق
    executed: list[list] = []

    def fake_run(cmd, check=True, timeout=None, dry_run=False, env=None, **kw):
        executed.append(list(cmd))
        from hem.core.exec import ExecResult
        out = {"status": "Status: active\n"}.get(" ".join(cmd[:2]), "Rule added\n")
        return ExecResult(0, out, "", list(cmd))

    monkeypatch.setattr(fw, "run", fake_run)
    monkeypatch.setattr(fw, "which", lambda name: "/usr/sbin/ufw" if name == "ufw" else None)
    monkeypatch.setattr(fw, "ufw_status", lambda: "inactive")
    monkeypatch.setattr(fw, "_snapshot_text", lambda: ("Status: inactive", ""))

    build_counter = {"n": 0}  # هر build یک شناسهٔ یکتا می‌گیرد (حتی با پارامترهای مشابه)

    def build(policy="ufw", derp=True, facts=None, https_ok=True, dns_ok=True,
              dry_run=False, risky_ss="", local_ok=True, caddy_mode="reuse",
              service_ok=True):
        build_counter["n"] += 1
        tag = f"{policy}-{derp}-{dns_ok}-{https_ok}-{local_ok}-{caddy_mode}-{build_counter['n']}"
        # state مستقل برای هر build — اجرای دوم نباید حالت resumeی اجرای اول را ببیند
        monkeypatch.setattr(C, "STATE_FILE", str(tmp_path / f"state-{tag}.json"))
        monkeypatch.setattr(C, "ANSWERS_FILE", str(tmp_path / f"answers-{tag}.yaml"))
        conf = tmp_path / f"conf-{tag}.yaml"
        conf.write_text(
            _GOOD_CONF.format(derp="true" if derp else "false", policy=policy,
                               caddy_mode=caddy_mode),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            fw, "inspect_firewall", lambda: facts if facts is not None else _facts_clean()
        )
        if risky_ss:
            monkeypatch.setattr(fw, "_snapshot_text", lambda: ("Status: inactive", risky_ss))
        from hem.network import dnscheck as dns
        monkeypatch.setattr(
            dns, "check_domain",
            lambda domain, ips: SimpleNamespace(
                ok=dns_ok,
                advice="DNS درست است." if dns_ok else "رکورد A هم‌خوان نیست.",
            ),
        )

        def fake_probe(url, attempts, delay):
            # پروب محلی (127.0.0.1) و بیرونی (https://دامنه) مستقل کنترل می‌شوند
            if url.startswith("http://127.0.0.1"):
                return (local_ok, "" if local_ok else "local timeout")
            return (https_ok, "" if https_ok else "timeout")

        if not service_ok:
            monkeypatch.setattr(services, "service_active", lambda unit: False)
            monkeypatch.setattr(services, "wait_healthy", lambda unit, timeout=90: False)

        monkeypatch.setattr(flowmod, "_probe_http", fake_probe)
        f = flowmod.InstallFlow(
            config_file=str(conf), non_interactive=True, dry_run=dry_run, assume_yes=True
        )
        f._executed = executed
        return f

    return build


# ═══════════ سناریو ۱۰: ادامهٔ نصب پس از اقدام دستی فایروال ═══════════


def test_foreign_firewall_pending_continues_steps_14_to_17(flow_env, capsys):
    """هستهٔ اصلاح: فایروال خارجی → گام ۱۳ pending؛ گام‌های ۱۴–۱۷ اجرا؛
    وضعیت نهایی pending_verification (نه partial_failure)؛ کد ۴ (نه ۱)."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_restrictive(), https_ok=True)
    rc = f.run()
    out = capsys.readouterr().out

    assert rc == C.EXIT_MISSING, f"کد {rc}؛ خروجی:\n{out}"
    # گام‌های بعدی واقعاً اجرا شدند
    for title in ("فعال‌سازی سرویس", "بررسی سلامت", "گزارش نصب", "گام‌های بعدی"):
        assert title in out, f"گام «{title}» اجرا نشد"
    # گام فایروال pending است — نه موفق، نه شکست
    assert "گام 13/17 — تنظیم فایروال (اول SSH) — فایروال خارجی" in out
    assert f.state.step_status("firewall") == "pending_action"
    assert f.state.data["final_status"] == "pending_verification"
    # هیچ فرمان تغییر فایروال اجرا نشد (فقط بازرسی که ماک است)
    assert not any(c[:2] in (["ufw", "allow"], ["apt-get", "install"]) for c in f._executed)
    # «اقدام پس از نصب» در جمع‌بندی اعلام شد
    assert "نیازمند اقدام شما پس از نصب" in out


def test_dry_run_full_simulation_with_pending_firewall(flow_env, capsys):
    """dry-run با اقدام دستی: هر ۱۷ گام شبیه‌سازی می‌شوند؛ خطا نیست؛ کد ۰."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_restrictive(), https_ok=True,
              dry_run=True)
    rc = f.run()
    out = capsys.readouterr().out
    assert rc == C.EXIT_OK, f"خروجی:\n{out}"
    assert "شبیه‌سازی کامل نصب تا انتها انجام شد" in out
    assert "اقدام پس از نصب" in out  # جمع‌بندی، اقدام موردنیاز را اعلام می‌کند
    # هر ۱۷ گام اجرا شدند (پسوند عنوان — pending هم اجراست)
    import re
    step_lines = re.findall(r"گام (\d+)/17", out)
    assert len(set(step_lines)) == 17


# ═══════════ سناریو ۱۱: هرگز full_success با پورت تأییدنشده ═══════════


def test_no_full_success_with_unverified_derp_port(flow_env, capsys):
    """3478/udp تأییدنشده (فایروال خارجی) → حتی با HTTPS سالم، حداکثر
    pending_verification — نه full_success."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_restrictive(), https_ok=True)
    f.run()
    assert f.state.data["final_status"] == "pending_verification"


def test_https_ok_with_foreign_firewall_is_never_full_success(flow_env, capsys):
    """ممیزی بتا.۸ (رفع full_success کاذب): پروب موفق HTTPS فقط همان مسیر و
    پورت را تأیید می‌کند — وقتی فایروال خارجی است و وضعیت پورت‌های لازم
    نامشخص است، حتی بدون DERP هم full_success اعلام نمی‌شود."""
    build = flow_env
    f = build(policy="ufw", derp=False, facts=_facts_restrictive(), https_ok=True)
    f.run()
    assert f.state.data["final_status"] == "pending_verification"


def test_ufw_managed_success_is_full_success(flow_env, capsys):
    """رگرسیون مسیر سالم: مدیریت موفق با UFW + HTTPS تأییدشده → full_success."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_clean(), https_ok=True)
    f.run()
    out = capsys.readouterr().out
    assert f.state.data["final_status"] == "full_success", out
    assert f.state.step_status("firewall") == "ok"
    # قواعد افزوده در state ثبت شدند (برای rollback/uninstall)
    assert "22/tcp" in f.state.data.get("firewall_rules_added", [])


def test_unmanaged_policy_not_full_success(flow_env, capsys):
    """سیاست unmanaged: هیچ بررسی فایروالی انجام نشده → وضعیت همهٔ پورت‌ها
    unknown → هرگز full_success؛ با و بدون DERP."""
    build = flow_env
    f = build(policy="unmanaged", derp=True, facts=_facts_clean(), https_ok=True)
    f.run()
    assert f.state.data["final_status"] == "pending_verification"
    f2 = build(policy="unmanaged", derp=False, facts=_facts_clean(), https_ok=True)
    f2.run()
    assert f2.state.data["final_status"] == "pending_verification"
    # هیچ فرمان فایروالی اجرا نشد
    assert not any(c[0] == "ufw" for c in f._executed)


# ═══════════ سناریو ۱۲: DNS و فایروال مستقل ═══════════


def test_dns_and_firewall_pending_reported_independently(flow_env, capsys):
    """هر دو مشکل همزمان: هر دو علت مستقل و شفاف — یکی جایگزین دیگری نمی‌شود."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_restrictive(),
              https_ok=False, dns_ok=False)
    rc = f.run()
    out = capsys.readouterr().out
    assert rc == C.EXIT_MISSING
    assert f.state.data["final_status"] == "pending_verification"
    # علت DNS
    assert "رکورد DNS دامنه" in out
    # علت فایروال (مستقل از DNS)
    assert "فایروال" in out and "3478" in out


def test_report_md_contains_firewall_section(flow_env, capsys, tmp_path):
    """گزارش نصب (md) وضعیت کامل فایروال را دارد: نوع، سیاست، پورت‌ها،
    اقدامات باقی‌مانده و نکتهٔ امنیتی سرویس≠پورت."""
    build = flow_env
    f = build(policy="ufw", derp=True, facts=_facts_restrictive(), https_ok=True)
    f.run()
    reports = list(Path(C.LOG_DIR).glob("install-report-*.md"))
    assert reports, "گزارش نصب باید نوشته شود"
    text = reports[0].read_text(encoding="utf-8")
    assert "## فایروال" in text
    assert "سیاست انتخابی: ufw" in text
    assert "nftables/iptables" in text  # نوع فایروال شناسایی‌شده
    assert "22/tcp: نامشخص — بررسی دستی لازم" in text
    assert "اقدام‌های باقی‌مانده (مدیر سرور)" in text
    assert "فعال‌بودن سرویس روی پورت به معنی بازبودن آن از اینترنت نیست" in text
    # گام ۱۳ در گزارش «اقدام پس از نصب» است نه ok/شکست
    assert "انجام شد؛ اقدام پس از نصب باقی مانده" in text


# ═══════════ ماتریس کامل وضعیت نهایی (مرحله ۶ ممیزی بتا.۸) ═══════════

_UFW_VERBOSE_ONLY_SSH = """\
Status: active
Default: deny (incoming), allow (outgoing), disabled (routed)

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
22/tcp (v6)                ALLOW IN    Anywhere (v6)
"""

_UFW_VERBOSE_ALL_ALLOWED = _UFW_VERBOSE_ONLY_SSH + (
    "80,443/tcp                 ALLOW IN    Anywhere\n"
    "80,443/tcp (v6)            ALLOW IN    Anywhere (v6)\n"
)


def _ufw_facts(text):
    return fw.FirewallFacts(ufw="active", ufw_ruleset=fw.parse_ufw_status_verbose(text))


def test_final_state_matrix(flow_env, capsys):
    """هر ترکیب Caddy × سیاست فایروال × DERP × DNS/سلامت — نتیجهٔ دقیق و صادقانه.

    full_success فقط وقتی همهٔ بررسی‌های الزامیِ همین پیکربندی پاس شده و وضعیت
    فایروال کاملاً انجام‌شده است (managed یا keep با همهٔ پورت‌های مجازِ شناخته‌شده).
    اقدام دستی/پورت نامشخص → هرگز full_success؛ مسیر بدون HTTPS هم از همان
    منطق فایروال عبور می‌کند (باگ قدیمی: skip حالت بدون توجه به فایروال بود).
    """
    cases = [
        # (اسم، پارامترها، وضعیت انتظاری)
        # ── Caddy فعال (HTTPS) ──
        ("https+unmanaged+derp",   dict(policy="unmanaged", derp=True,  facts=None,                  https_ok=True),  "pending_verification"),
        ("https+unmanaged+nod",    dict(policy="unmanaged", derp=False, facts=None,                  https_ok=True),  "pending_verification"),
        ("https+keep-restr",       dict(policy="keep",      derp=False, facts=_facts_restrictive(),   https_ok=True),  "pending_verification"),
        ("https+keep-clean",       dict(policy="keep",      derp=False, facts=_facts_clean(),         https_ok=True),  "full_success"),
        ("https+keep-ufw-ok",      dict(policy="keep",      derp=False, facts=_ufw_facts(_UFW_VERBOSE_ALL_ALLOWED), https_ok=True), "full_success"),
        ("https+keep-ufw-deny443", dict(policy="keep",      derp=False, facts=_ufw_facts(_UFW_VERBOSE_ONLY_SSH),  https_ok=True), "pending_verification"),
        ("https+managed",          dict(policy="ufw",       derp=True,  facts=_facts_clean(),         https_ok=True),  "full_success"),
        ("https+managed+dns-bad",  dict(policy="ufw",       derp=True,  facts=_facts_clean(),         https_ok=True, dns_ok=False), "pending_verification"),
        ("https+managed+https-bad", dict(policy="ufw",     derp=True,  facts=_facts_clean(),         https_ok=False), "pending_verification"),
        ("https+managed+local-bad", dict(policy="ufw",      derp=True,  facts=_facts_clean(),         https_ok=True, local_ok=False), "service_not_ready"),
        # ── Caddy خاموش (بدون HTTPS) — همان منطق فایروال (رفع باگ skip) ──
        ("skip+unmanaged",        dict(policy="unmanaged", derp=False, facts=None,                caddy_mode="skip"), "pending_verification"),
        ("skip+keep-restr",        dict(policy="keep",      derp=False, facts=_facts_restrictive(), caddy_mode="skip"), "pending_verification"),
        ("skip+keep-clean",        dict(policy="keep",      derp=False, facts=_facts_clean(),       caddy_mode="skip"), "verified"),
        ("skip+managed",           dict(policy="ufw",       derp=False, facts=_facts_clean(),       caddy_mode="skip"), "verified"),
        ("skip+local-health-bad",  dict(policy="ufw",       derp=False, facts=_facts_clean(),       caddy_mode="skip", local_ok=False), "service_not_ready"),
    ]
    for name, params, expected in cases:
        f = flow_env(**params)
        f.run()
        got = f.state.data.get("final_status")
        assert got == expected, (
            f"سناریو «{name}»: انتظار {expected}، دریافت {got}\n"
            f"fw-ports: {f.state.data.get('firewall', {}).get('ports')}\n"
            f"health: {f.state.data.get('health')}"
        )


def test_dns_and_firewall_reasons_independent_in_skip_mode(flow_env, capsys):
    """بدون HTTPS هم علت‌های DNS و فایروال مستقل و هم‌زمان گزارش می‌شوند."""
    build = flow_env
    f = build(policy="unmanaged", derp=False, facts=None, dns_ok=False,
              caddy_mode="skip")
    f.run()
    out = capsys.readouterr().out
    assert f.state.data["final_status"] == "pending_verification"
    assert "رکورد DNS دامنه" in out            # علت DNS
    assert "مدیریت فایروال به مدیر سرور واگذار" in out  # علت فایروال (مستقل)
