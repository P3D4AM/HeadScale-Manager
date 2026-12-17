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


def test_ufw_active_without_ruleset_is_conservative():
    """UFW فعال اما ruleset قابل تحلیل نیست (فقط ufw status بدون verbose معتبر)
    → محافظه‌کارانه: محدودکننده فرض + اطمینان پایین — هرگز «باز» اعلام نمی‌شود."""
    d = fw.classify_firewall(_facts(ufw="active"))
    assert d.managed_by == "ufw"
    assert d.restrictive is True   # بدون تحلیل قواعد، ادعای «باز» نمی‌کنیم
    assert d.confidence == "low"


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


# ═══════════════ تحلیل قواعد واقعی UFW (ممیزی بتا.۸) ═══════════════

# UFW فعال با Default deny + قواعد Allow مشخص (فرمت واقعی «ufw status verbose»)
UFW_DEFAULT_DENY_WITH_ALLOWS = """\
Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), disabled (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
80,443/tcp                 ALLOW IN    Anywhere
3478/udp                   ALLOW IN    Anywhere
22/tcp (v6)                ALLOW IN    Anywhere (v6)
80,443/tcp (v6)            ALLOW IN    Anywhere (v6)
3478/udp (v6)              ALLOW IN    Anywhere (v6)
"""

# UFW فعال با Default allow و بدون قاعدهٔ محدودکننده (غیرمحدودکننده)
UFW_DEFAULT_ALLOW = """\
Status: active
Logging: on (low)
Default: allow (incoming), allow (outgoing), disabled (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
"""

# قواعد متعارض: DENY قبل از ALLOW روی همان پورت + نبودِ v6 برای 443
UFW_CONFLICTING = """\
Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), disabled (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
443/tcp                    DENY IN     Anywhere
443/tcp                    ALLOW IN    Anywhere
80/tcp                     ALLOW IN    Anywhere
80/tcp (v6)                ALLOW IN    Anywhere (v6)
"""


def _ufw_facts(text):
    return fw.FirewallFacts(ufw="active",
                            ufw_ruleset=fw.parse_ufw_status_verbose(text))


def test_ufw_parse_default_and_rules():
    rs = fw.parse_ufw_status_verbose(UFW_DEFAULT_DENY_WITH_ALLOWS)
    assert rs.parsed and not rs.unparsed_rules
    assert rs.default_incoming == "deny"
    assert len(rs.rules) == 6
    v6_rules = [r for r in rs.rules if r.v6]
    assert len(v6_rules) == 3


def test_ufw_active_default_deny_is_restrictive():
    """«UFW فعال» به‌تنهایی «باز» نیست — Default deny یعنی محدودکننده."""
    d = fw.classify_firewall(_ufw_facts(UFW_DEFAULT_DENY_WITH_ALLOWS))
    assert d.managed_by == "ufw"
    assert d.restrictive is True
    assert d.confidence == "high"


def test_ufw_active_default_allow_not_restrictive_but_tracked():
    d = fw.classify_firewall(_ufw_facts(UFW_DEFAULT_ALLOW))
    assert d.managed_by == "ufw" and d.restrictive is False


def test_ufw_active_unparsable_is_conservative():
    text = "Status: active\nDefault: garbled ???\n\nTo   Action  From\n--   ------  ----\n"
    d = fw.classify_firewall(_ufw_facts(text))
    assert d.restrictive is True and d.confidence == "low"


def test_ufw_port_status_allow_rule_and_default():
    """پورت با قاعدهٔ Allow → مجاز؛ بدون قاعده → policy پیش‌فرض (deny)."""
    rs = fw.parse_ufw_status_verbose(UFW_DEFAULT_DENY_WITH_ALLOWS)
    assert rs.combined_port_status(22, "tcp") == "allowed"
    assert rs.combined_port_status(8080, "tcp") == "blocked"  # policy deny + بدون قاعده
    assert rs.combined_port_status(3478, "udp") == "allowed"


def test_ufw_port_status_first_match_wins():
    """نخستین تطبیق برنده است: DENY قبل از ALLOW → مسدود."""
    rs = fw.parse_ufw_status_verbose(UFW_CONFLICTING)
    assert rs.combined_port_status(443, "tcp") == "blocked"
    assert rs.combined_port_status(80, "tcp") == "allowed"


def test_ufw_port_status_v6_missing_blocks_the_port():
    """تفاوت v4/v6: قاعدهٔ v4 هست ولی v6 نه (و پیش‌فرض deny) → آن خانواده مسدود
    است؛ ادعای «مجاز» برای کل پورت نمی‌کنیم → blocked."""
    rs2 = fw.parse_ufw_status_verbose(UFW_DEFAULT_DENY_WITH_ALLOWS.replace(
        "22/tcp (v6)                ALLOW IN    Anywhere (v6)\n", ""))
    assert rs2.combined_port_status(22, "tcp") == "blocked"


def test_ufw_port_status_v6_unknown_default_is_unknown():
    """پیش‌فرض نامشخص + نبود قاعده → unknown (نه مجاز، نه مسدود)."""
    text = "Status: active\nDefault: deny (incoming), allow (outgoing)\n\nTo  Action  From\n--  ------  ----\n"
    text = text.replace("Default: deny (incoming)", "Default: strange (incoming)")
    rs = fw.parse_ufw_status_verbose(text)
    assert rs.default_incoming == "unknown"
    assert rs.combined_port_status(8080, "tcp") == "unknown"


def test_ufw_port_status_limit_counts_as_allowed():
    text = UFW_DEFAULT_DENY_WITH_ALLOWS.replace(
        "22/tcp                     ALLOW IN    Anywhere",
        "22/tcp                     LIMIT IN    Anywhere")
    rs = fw.parse_ufw_status_verbose(text)
    assert rs.combined_port_status(22, "tcp") == "allowed"


def test_ufw_port_status_unparsed_rule_makes_all_unknown():
    text = UFW_DEFAULT_DENY_WITH_ALLOWS + "Apache Full                ALLOW IN    Anywhere\n"
    rs = fw.parse_ufw_status_verbose(text)
    assert rs.unparsed_rules is True
    assert rs.combined_port_status(22, "tcp") == "unknown"
    assert rs.combined_port_status(8080, "tcp") == "unknown"


def test_ufw_explicit_block_detection():
    rs = fw.parse_ufw_status_verbose(UFW_CONFLICTING)
    assert rs.explicit_block_on(443, "tcp") is True
    assert rs.explicit_block_on(80, "tcp") is False


def test_ufw_spec_matches_shapes():
    assert fw._ufw_spec_matches("22/tcp", 22, "tcp")
    assert fw._ufw_spec_matches("22", 22, "tcp")            # بدون proto = هر دو
    assert fw._ufw_spec_matches("22", 22, "udp")
    assert not fw._ufw_spec_matches("22/tcp", 22, "udp")
    assert fw._ufw_spec_matches("80,443/tcp", 443, "tcp")   # چندپورتی
    assert fw._ufw_spec_matches("3000:3010/tcp", 3005, "tcp")  # بازه
    assert not fw._ufw_spec_matches("8000:8010/tcp", 8080, "tcp")
    assert fw._ufw_spec_matches("Anywhere", 9999, "tcp")    # همهٔ پورت‌ها
    assert not fw._ufw_spec_matches("3000:3010/tcp", 22, "tcp")
