"""تست Dry-run بدون عارضهٔ جانبی در «لاگ» (ممیزی بتا.۸، مرحله چهارم).

hemlog.setup() قبلاً حتی در Dry-run پوشهٔ /var/log/hem و فایل hem.log را
می‌ساخت (و بدون root به /tmp/hem.log برمی‌گشت) — یعنی شبیه‌سازیِ «بدون تغییر
سیستم» در واقع فایل می‌ساخت. حالا:
  * setup(no_file=True) هیچ فایل/پوشه‌ای نمی‌سازد.
  * get() در زمان import هم فایل نمی‌سازد (قبل از main صدا زده می‌شود).
  * «install --dry-run» به‌عنوان زیرپروسهٔ واقعی: هیچ فایل لاگی ساخته نمی‌شود.
"""

import subprocess
import sys
from pathlib import Path

from hem import constants as C
from hem.core import hemlog

REPO = Path(__file__).resolve().parents[1]

_GOOD_CONF = """\
domain: logtest.example.com
magic_dns_base: ts.logtest.example.com
headscale_version: "0.29.5"
caddy_mode: install
embedded_derp: true
firewall_policy: ufw
ssh_port: "22"
first_user: admin
acme_email: ""
"""


def test_setup_no_file_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "LOG_DIR", str(tmp_path / "varlog" / "hem"))
    monkeypatch.setattr(C, "LOG_FILE", str(tmp_path / "varlog" / "hem" / "hem.log"))
    monkeypatch.setattr(C, "FALLBACK_LOG_FILE", str(tmp_path / "hem-fallback.log"))
    monkeypatch.setattr(hemlog, "_logger", None)

    hemlog.setup(no_file=True)
    logger = hemlog.get("firewall")
    logger.warning("پیام آزمایشی")

    assert not (tmp_path / "varlog").exists(), "پوشهٔ لاگ نباید ساخته شود"
    assert not (tmp_path / "hem-fallback.log").exists(), "لاگ جایگزین هم نباید ساخته شود"


def test_setup_with_file_still_works(tmp_path, monkeypatch):
    """حالت عادی (نصب واقعی): فایل لاگ طبق قبل ساخته می‌شود — رگرسیون.

    نکته: لاگر «hem» یک singleton است و تست‌های قبلیِ همین فرایند ممکن است
    FileHandler (مثلاً جایگزین /tmp) رویش گذاشته باشند — برای ایزوله‌بودنِ
    تست، هندلرهای موجود جدا می‌شوند (روی سیستم تست؛ بی‌اثر بر رفتار برنامه).
    """
    import logging

    monkeypatch.setattr(C, "LOG_DIR", str(tmp_path / "varlog" / "hem"))
    monkeypatch.setattr(C, "LOG_FILE", str(tmp_path / "varlog" / "hem" / "hem.log"))
    monkeypatch.setattr(C, "FALLBACK_LOG_FILE", str(tmp_path / "hem-fallback.log"))
    monkeypatch.setattr(hemlog, "_logger", None)
    root = logging.getLogger("hem")
    for handler in list(root.handlers):
        root.removeHandler(handler)

    hemlog.setup(no_file=False)
    hemlog.get("x").warning("پیام آزمایشی")

    assert (tmp_path / "varlog" / "hem" / "hem.log").exists()


def test_cli_dry_run_subprocess_writes_no_log(tmp_path):
    """«hsctl install --dry-run» به‌عنوان زیرپروسهٔ واقعی: هیچ فایل لاگی
    (نه /var/log/hem و نه /tmp/hem.log) ساخته نمی‌شود؛ کاربر معمولی این
    تست را اجرا می‌کند پس مسیرهای سیستمی از قبل هم احتمالاً موجود نیستند —
    فقط «ایجادِ جدید» بررسی می‌شود."""
    conf = tmp_path / "conf.yaml"
    conf.write_text(_GOOD_CONF, encoding="utf-8")

    candidates = [
        Path("/var/log/hem/hem.log"),
        Path("/tmp/hem.log"),
    ]
    before = {p: p.exists() for p in candidates}

    result = subprocess.run(
        [sys.executable, "hsctl", "install", "--dry-run", "--non-interactive",
         "--yes", "--config", str(conf)],
        cwd=REPO, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    for p, existed in before.items():
        if not existed:
            assert not p.exists(), f"Dry-run فایل لاگ ساخت: {p}"
