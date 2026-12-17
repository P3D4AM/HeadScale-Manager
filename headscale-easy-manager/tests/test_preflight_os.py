"""تست پشتیبانی رسمی Debian — Task 29 (قابلیت نصب روی دبیان).

پوشش:
  (الف) _check_os با os-release ساختگی:
        Debian 12/13 → ok؛ Debian 11 → warn (+ علت پایتون ۳.۹)؛
        Ubuntu 22.04/24.04 → ok (رگرسیون)؛ Ubuntu 25.10 → warn؛
        توزیع دیگر (مثلاً fedora) → fail.
  (ب) ثابت‌ها: SUPPORTED_OS دقیقاً همان چیزی است که install.sh و FACTS §9 می‌گویند.
  (ج) ادغام روی ماشین واقعی: اگر میزبانِ اجرای تست خودش Debian 12/13 یا
        Ubuntu 22.04/24.04 باشد، _check_os باید ok بدهد (بدون لاک دائمی به یک توزیع).
"""

from __future__ import annotations

from hem import constants as C
from hem.system import preflight


def _fake_os_release(monkeypatch, os_id: str, version: str, pretty: str) -> None:
    """دیکشنری os-release ساختگی را جایگزین خوانندهٔ واقعی می‌کند."""
    data = {"ID": os_id, "VERSION_ID": version, "PRETTY_NAME": pretty}
    monkeypatch.setattr(preflight, "_read_os_release", lambda: data)


# --- (الف) جدول تصمیم _check_os -------------------------------------------------

CASES = [
    # (os_id, version, expected_status, message_fragment)
    ("debian", "12", "ok", "پشتیبانی‌شده"),
    ("debian", "13", "ok", "پشتیبانی‌شده"),
    ("debian", "11", "warn", "خارج از لیست پشتیبانی"),
    ("debian", "11.7", "warn", "خارج از لیست پشتیبانی"),
    ("ubuntu", "22.04", "ok", "پشتیبانی‌شده"),
    ("ubuntu", "24.04", "ok", "پشتیبانی‌شده"),
    ("ubuntu", "25.10", "warn", "خارج از لیست پشتیبانی"),
    ("fedora", "40", "fail", "پشتیبانی نمی‌شود"),
]


def test_check_os_matrix(monkeypatch):
    """جدول تصمیم — هر ردیف همان وضعیتی را می‌گیرد که قرارداد FACTS §9 می‌گوید."""
    for os_id, version, status, fragment in CASES:
        _fake_os_release(
            monkeypatch,
            os_id,
            version,
            f"{os_id.title()} {version}",
        )
        item = preflight._check_os()
        assert item.status == status, (
            f"{os_id} {version}: انتظار {status}، شد {item.status} — {item.message}"
        )
        # متن وضعیت در ok/warn در message و در fail در problem است (قرارداد render)
        carrier = item.message if status in ("ok", "warn") else item.problem
        assert fragment in carrier, (
            f"{os_id} {version}: متن «{carrier or item.problem}» باید حاوی «{fragment}» باشد"
        )


def test_check_os_debian11_reports_python_cause(monkeypatch):
    """Debian 11 → warn با «علت» صریح پایتون ۳.۹ (حداقل ۳.۱۰ لازم است)."""
    _fake_os_release(monkeypatch, "debian", "11", "Debian GNU/Linux 11 (bullseye)")
    item = preflight._check_os()
    assert item.status == "warn"
    assert "Python 3.10" in item.cause or "۳.۹" in item.cause or "3.9" in item.cause


def test_check_os_debian_12_and_13_ok_with_pretty_name(monkeypatch):
    """PRETTY_NAME واقعی‌مانند دبیان در پیام ok ظاهر می‌شود."""
    _fake_os_release(
        monkeypatch,
        "debian",
        "13",
        "Debian GNU/Linux 13 (trixie)",
    )
    item = preflight._check_os()
    assert item.status == "ok"
    assert "Debian GNU/Linux 13 (trixie)" in item.message


def test_check_os_unknown_os_fails_with_fix(monkeypatch):
    """توزیع خارج از خانوادهٔ Ubuntu/Debian → fail با راهکار دقیق."""
    _fake_os_release(monkeypatch, "rocky", "9", "Rocky Linux 9")
    item = preflight._check_os()
    assert item.status == "fail"
    assert "Ubuntu" in item.fix and "Debian 12/13" in item.fix


def test_check_os_missing_os_release(monkeypatch):
    """نبود /etc/os-release (خروجی خالی) → fail (ناشناخته)."""
    monkeypatch.setattr(preflight, "_read_os_release", lambda: {})
    item = preflight._check_os()
    assert item.status == "fail"


# --- (ب) سازگاری ثابت‌ها با install.sh و FACTS §9 ---------------------------------


def test_constants_supported_os_matches_facts():
    """SUPPORTED_OS همان چهار ترکیب رسمی است که install.sh هم پذیرفته."""
    assert C.SUPPORTED_OS == {
        "ubuntu": ("22.04", "24.04"),
        "debian": ("12", "13"),
    }
    assert set(C.SUPPORTED_OS_IDS) == {"ubuntu", "debian"}


def test_constants_and_install_sh_agree():
    """install.sh باید دقیقاً همان چهار ترکیب os:version را بپذیرد (منبع واحد)."""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "install.sh").read_text(encoding="utf-8")
    assert 'SUPPORTED_OS_ENTRIES=("ubuntu:22.04" "ubuntu:24.04" "debian:12" "debian:13")' in text


# --- (ج) ادغام روی ماشین واقعی میزبان تست ----------------------------------------


def test_check_os_on_real_host():
    """اگر میزبانِ تست یکی از توزیع‌های رسمی است (مانند دبیان ۱۳ CI/سندباکس)، ok بدهد."""
    real = preflight._read_os_release()
    os_id = real.get("ID", "").lower()
    version = real.get("VERSION_ID", "")
    if os_id in C.SUPPORTED_OS and version in C.SUPPORTED_OS[os_id]:
        item = preflight._check_os()
        assert item.status == "ok", f"روی {os_id} {version} باید ok باشد: {item.message}"
    elif os_id in C.SUPPORTED_OS_IDS:
        item = preflight._check_os()
        assert item.status == "warn"
    else:
        item = preflight._check_os()
        assert item.status == "fail"
