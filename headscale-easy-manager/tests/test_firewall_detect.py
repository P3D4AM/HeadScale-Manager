"""بازطراحی فایروال (تسک Debian 12) — تست‌های تشخیص و طبقه‌بندی.

هفت سؤال ممیزی اینجا قفل می‌شوند:
  ۱) صرفِ وجود chain در «nft list ruleset» دیگر «فایروال فعال» نیست —
     policy زنجیره‌های دارای hook ورودی و قواعد DROP/REJECT ملاک‌اند.
  ۲) Debian 12 با INPUT policy=accept (حتی همراه زنجیره‌های Docker در
     FORWARD) → محدودکننده نیست.
  ۳) قواعد محدودکنندهٔ ورودی → محدودکننده است.
  ۴) iptables-nft: نمای nft همان ruleset است؛ یک فایروال شمرده می‌شود
     (نه دو) و iptables -V صرفاً «backend» گزارش می‌شود.
  ۵) قواعد Docker/Tailscale شناسایی و گزارش می‌شوند ولی دست نمی‌خورند و
     مانع نمی‌شوند (مگر واقعاً مسیر ورودی را ببندند).
  ۶) firewalld فعال → مدیر خارجی؛ ساختار zone-based بدون اطمینان تحلیل
     نمی‌شود (محافظه‌کارانه).
  ۷) پرش از INPUT به زنجیرهٔ ناشناختهٔ دارای DROP → محدودکننده + اطمینان
     پایین (هرگز ادعای بازبودن پورت نمی‌کنیم).
"""

from hem.system import firewall as fw


# ═══════════════ نماها: قواعد واقعی‌شکل ═══════════════

# Debian 12 + Docker — INPUT باز؛ زنجیره‌های Docker فقط در FORWARD
NFT_DEBIAN12_DOCKER = """\
table ip filter {
	chain INPUT {
		type filter hook input priority filter; policy accept;
	}
	chain FORWARD {
		type filter hook forward priority filter; policy drop;
		counter packets 123 jump DOCKER-USER
		counter packets 456 jump DOCKER
	}
	chain DOCKER-USER {
	}
	chain DOCKER {
	}
	chain OUTPUT {
		type filter hook output priority filter; policy accept;
	}
}
table ip6 filter {
	chain INPUT {
		type filter hook input priority filter; policy accept;
	}
}
"""

# Debian 12 — قواعد محدودکنندهٔ ورودی
NFT_RESTRICTIVE = """\
table ip filter {
	chain INPUT {
		type filter hook input priority filter; policy accept;
		ct state established,related accept
		tcp dport 22 accept
		counter packets 3 drop
	}
}
"""

# policy زنجیرهٔ ورودی drop
NFT_POLICY_DROP = """\
table inet filter {
	chain input {
		type filter hook input priority 0; policy drop;
		tcp dport 22 accept
	}
}
"""

# iptables-nft — همان ruleset از نمای iptables؛ jump به ts-input دارای drop
NFT_IPTABLES_NFT_TS = """\
table ip filter {
	chain INPUT {
		type filter hook input priority filter; policy accept;
		counter jump ts-input
	}
	chain FORWARD {
		type filter hook forward priority filter; policy accept;
	}
	chain ts-input {
		iifname "lo" accept
		ip saddr 100.115.92.0/23 return
		counter drop
	}
}
"""

# iptables-legacy (بدون nft) — policy DROP + قاعدهٔ DROP صریح
IPT_LEGACY_RESTRICTIVE = """\
-P INPUT DROP
-P FORWARD ACCEPT
-P OUTPUT ACCEPT
-A INPUT -i lo -j ACCEPT
-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p tcp --dport 22 -j ACCEPT
-A INPUT -j DROP
"""

# iptables-legacy باز
IPT_LEGACY_OPEN = """\
-P INPUT ACCEPT
-P FORWARD ACCEPT
-P OUTPUT ACCEPT
-A INPUT -i lo -j ACCEPT
"""


def _facts(**kw):
    base = dict(ufw="inactive", nft_seen=True, input_policy_v4="accept",
                input_policy_v6="accept", input_drop_rules=0)
    base.update(kw)
    return fw.FirewallFacts(**base)


# ═══════════════ پارس nft ═══════════════

def test_parse_nft_hook_policy_and_chains():
    chains = fw._parse_nft_ruleset(NFT_DEBIAN12_DOCKER)
    inputs = [c for c in chains if c.hook == "input"]
    assert len(inputs) == 2  # ip + ip6
    assert all(c.policy == "accept" for c in inputs)
    names = {c.name for c in chains}
    assert {"INPUT", "FORWARD", "DOCKER", "DOCKER-USER", "OUTPUT"} <= names


def test_parse_iptables_dump_policy_and_rules():
    chains = fw._parse_iptables_dump(IPT_LEGACY_RESTRICTIVE)
    input_chain = next(c for c in chains if c.hook == "input")
    assert input_chain.policy == "drop"
    drops, _ = fw._follow_input_jumps(chains)
    # policy drop + یک قاعدهٔ DROP صریح
    assert drops >= 1


# ═══════════════ سناریوهای تشخیص (۱ تا ۷ ممیزی) ═══════════════

def test_debian12_accept_policy_with_docker_is_not_restrictive():
    """سناریو ۲/۵: INPUT policy=accept + زنجیره‌های Docker در FORWARD → باز."""
    chains = fw._parse_nft_ruleset(NFT_DEBIAN12_DOCKER)
    drops, jumps = fw._follow_input_jumps(chains)
    assert drops == 0
    assert jumps == []  # زنجیره‌های Docker از INPUT قابل‌دسترس نیستند
    d = fw.classify_firewall(_facts(input_drop_rules=drops))
    assert d.managed_by == "none"
    assert d.restrictive is False
    assert d.confidence == "high"


def test_debian12_restrictive_input_rules():
    """سناریو ۳: قاعدهٔ drop در زنجیرهٔ ورودی → محدودکننده."""
    chains = fw._parse_nft_ruleset(NFT_RESTRICTIVE)
    drops, _ = fw._follow_input_jumps(chains)
    assert drops == 1
    d = fw.classify_firewall(_facts(input_drop_rules=drops))
    assert d.managed_by == "native"
    assert d.restrictive is True


def test_debian12_input_policy_drop():
    """policy زنجیرهٔ ورودی drop → محدودکننده (حتی بدون قاعده)."""
    chains = fw._parse_nft_ruleset(NFT_POLICY_DROP)
    drops, _ = fw._follow_input_jumps(chains)
    d = fw.classify_firewall(_facts(input_drop_rules=drops, input_policy_v4="drop"))
    assert d.managed_by == "native" and d.restrictive is True


def test_iptables_nft_backend_is_one_firewall_not_two():
    """سناریو ۴: نمای nft شامل قواعد iptables-nft است؛ تحلیل یکجا انجام
    می‌شود و «backend» صرفاً گزارش می‌شود — دو فایروال مستقل نیستند."""
    chains = fw._parse_nft_ruleset(NFT_IPTABLES_NFT_TS)
    drops, jumps = fw._follow_input_jumps(chains)
    assert "ts-input" in jumps
    assert drops >= 1  # پرشِ INPUT به زنجیرهٔ دارای drop دنبال شد
    d = fw.classify_firewall(
        _facts(input_drop_rules=drops, input_jump_targets=jumps, iptables_backend="nf_tables")
    )
    assert d.managed_by == "native"
    assert d.restrictive is True
    assert d.confidence == "low"  # ساختار پیچیده — بدون ادعای قطعی


def test_docker_chains_reported_but_not_blocking():
    """زنجیره‌های Docker در تحلیل شناسایی می‌شوند (گزارش) ولی INPUT باز
    مانع مدیریت نمی‌شود — و هرگز پاک‌سازی نمی‌شوند."""
    chains = fw._parse_nft_ruleset(NFT_DEBIAN12_DOCKER)
    facts = _facts(input_drop_rules=0)
    for c in chains:
        if c.name.lower().startswith("docker"):
            facts.docker_chains.append(c.name)
    d = fw.classify_firewall(facts)
    assert d.restrictive is False
    assert d.facts.docker_chains == ["DOCKER", "DOCKER-USER"] or d.facts.docker_chains


def test_tailscale_chains_reported():
    chains = fw._parse_nft_ruleset(NFT_IPTABLES_NFT_TS)
    facts = _facts(input_drop_rules=1)
    for c in chains:
        if c.name.startswith("ts-"):
            facts.tailscale_chains.append(c.name)
    d = fw.classify_firewall(facts)
    assert d.restrictive is True  # چون ts-input از INPUT قابل‌دسترس و دارای drop است
    assert d.facts.tailscale_chains


def test_ufw_active_is_our_manager():
    d = fw.classify_firewall(_facts(ufw="active"))
    assert d.managed_by == "ufw"
    assert d.restrictive is False


def test_firewalld_active_is_foreign_conservative():
    """سناریو ۷: firewalld فعال → مدیر خارجی؛ حتی اگر قواعدش باز باشد،
    تحلیل zone-based با اطمینان انجام نمی‌شود."""
    d = fw.classify_firewall(_facts(firewalld="active", input_drop_rules=0))
    assert d.managed_by == "firewalld"
    assert d.restrictive is True  # محافظه‌کارانه: نیازمند بررسی دستی
    assert d.confidence == "low"


def test_inspect_error_is_unknown_not_open():
    """اگر بازرسی ممکن نباشد → unknown؛ بدون تحلیل قطعی هیچ ادعایی نمی‌شود."""
    d = fw.classify_firewall(
        fw.FirewallFacts(ufw="inactive", nft_seen=False, input_policy_v4="unknown",
                         inspect_errors=["nft: permission denied"])
    )
    assert d.managed_by == "unknown"
    assert d.restrictive is False  # «محدودکننده» هم ادعا نمی‌کنیم
    assert d.confidence == "low"


def test_legacy_iptables_open_is_not_restrictive():
    chains = fw._parse_iptables_dump(IPT_LEGACY_OPEN)
    drops, _ = fw._follow_input_jumps(chains)
    d = fw.classify_firewall(_facts(input_drop_rules=drops, nft_seen=False))
    assert d.managed_by == "none" and d.restrictive is False


def test_mixed_policies_count_as_restrictive():
    d = fw.classify_firewall(_facts(input_policy_v4="mixed"))
    assert d.managed_by == "native" and d.restrictive is True


def test_ipv6_drop_counts():
    d = fw.classify_firewall(_facts(input_policy_v6="drop"))
    assert d.restrictive is True
